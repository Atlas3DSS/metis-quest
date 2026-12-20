"""Double-blind Walker A != Walker B state machine with anti-gaming guards.

Implements monotonic seam promotion backed by ``VerifiedLedger``, blind
redaction of unfinalized labels/hashes, repeated-pair collusion quarantine,
per-walker epoch rate caps, and TTL staleness tracking.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any

from metis_quest.cartridges import (
    Cartridge,
    build_work_order_digest,
    export_csv,
    export_geojson,
    load_all_cartridges,
)
from metis_quest.ledger import (
    BLIND_SEALED_VALUE,
    GENESIS_HASH,
    MAX_RECEIPT_BYTES,
    LedgerEntry,
    VerifiedLedger,
)

STATE_UNCHECKED = "UNCHECKED"
STATE_IN_AUDIT = "IN_AUDIT"
STATE_VERIFIED_SEAM = "VERIFIED_SEAM"
STATE_VERIFIED_COMPLIANT = "VERIFIED_COMPLIANT"
STATE_BRINE_CONTESTED = "BRINE_CONTESTED"
STATE_COLLUSION_FLAGGED = "COLLUSION_FLAGGED"

TERMINAL_STATES = frozenset({STATE_VERIFIED_SEAM, STATE_VERIFIED_COMPLIANT})
SEALED_STATES = frozenset(
    {STATE_IN_AUDIT, STATE_BRINE_CONTESTED, STATE_COLLUSION_FLAGGED}
)


class EngineError(ValueError):
    """Base error for game-state or anti-gaming rejections.

    Attributes:
        status_code: HTTP status code associated with this rejection.
        error_code: Machine-readable error code returned by the API.
    """

    status_code: int = 400
    error_code: str = "ENGINE_ERROR"


class SelfVerificationError(EngineError):
    """Raised when a walker attempts to submit a second observation on a tile.

    Attributes:
        status_code: HTTP 409 Conflict.
        error_code: ``SELF_VERIFICATION_FORBIDDEN``.
    """

    status_code = 409
    error_code = "SELF_VERIFICATION_FORBIDDEN"


class TileAlreadyVerifiedError(EngineError):
    """Raised when an observation targets an already finalized tile.

    Attributes:
        status_code: HTTP 409 Conflict.
        error_code: ``TILE_ALREADY_VERIFIED``.
    """

    status_code = 409
    error_code = "TILE_ALREADY_VERIFIED"


class TileEscalatedError(EngineError):
    """Raised when an observation targets a rubric-escalated tile.

    Attributes:
        status_code: HTTP 409 Conflict.
        error_code: ``TILE_ESCALATED_RUBRIC_REVIEW``.
    """

    status_code = 409
    error_code = "TILE_ESCALATED_RUBRIC_REVIEW"


class RateCapExceededError(EngineError):
    """Raised when a walker exceeds the per-epoch observation cap.

    Attributes:
        status_code: HTTP 429 Too Many Requests.
        error_code: ``EPOCH_RATE_CAP_EXCEEDED``.
    """

    status_code = 429
    error_code = "EPOCH_RATE_CAP_EXCEEDED"


@dataclass(frozen=True)
class EngineConfig:
    """Configuration parameters controlling engine anti-gaming and scoring.

    Attributes:
        max_obs_per_walker_per_epoch: Per-walker observation limit per epoch.
        collusion_pair_threshold: Consecutive co-verifications ``k`` that
            trigger pair-collusion quarantine.
        collusion_guard_enabled: Toggle for repeated-pair quarantine checks.
        staleness_ttl_epochs: Epoch age threshold after which verified seams
            are flagged for blind re-audit.
        points_verified_seam: Points awarded per agreeing walker on a seam.
        points_verified_compliant: Points awarded per walker on compliant
            consensus.
    """

    max_obs_per_walker_per_epoch: int = 8
    collusion_pair_threshold: int = 3
    collusion_guard_enabled: bool = True
    staleness_ttl_epochs: int = 3
    points_verified_seam: int = 10
    points_verified_compliant: int = 4


@dataclass(frozen=True)
class ObservationRecord:
    """In-memory record of a committed walker observation on a tile.

    Attributes:
        walker_hash: Salted non-biometric walker hash.
        label: Submitted rubric label.
        receipt_hash: SHA-256 entry hash committed in ``VerifiedLedger``.
        epoch: Integer epoch when the observation occurred.
    """

    walker_hash: str
    label: str
    receipt_hash: str
    epoch: int


@dataclass
class _TileRuntime:
    """Mutable per-tile runtime state derived from committed ledger entries.

    Attributes:
        state: Current tile state code.
        observations: Ordered observations recorded on this tile.
        verified_label: Final consensus label once terminal, else ``None``.
        verified_epoch: Epoch of consensus once terminal, else ``None``.
        promoted_receipt_hash: Receipt hash if promoted to verified seam.
        ambiguity_hits: Count of rubric disagreements observed on this tile.
        escalated_rubric_ambiguity: True if escalated for manual review.
        collusion_flagged: True if a repeated-pair quarantine occurred.
    """

    state: str = STATE_UNCHECKED
    observations: list[ObservationRecord] = field(default_factory=list)
    verified_label: str | None = None
    verified_epoch: int | None = None
    promoted_receipt_hash: str | None = None
    ambiguity_hits: int = 0
    escalated_rubric_ambiguity: bool = False
    collusion_flagged: bool = False


class MetisEngine:
    """Thread-safe double-blind state machine backed by ``VerifiedLedger``.

    Attributes:
        ledger: Backing append-only ``VerifiedLedger`` instance.
        config: Active ``EngineConfig`` settings.
        cartridges: Loaded mapping from ``cartridge_id`` to ``Cartridge``.
    """

    def __init__(
        self,
        ledger: VerifiedLedger,
        *,
        config: EngineConfig | None = None,
        cartridges: dict[str, Cartridge] | None = None,
    ) -> None:
        """Initialize the audit engine and replay any persisted ledger state.

        Args:
            ledger: Backing append-only ``VerifiedLedger``.
            config: Optional ``EngineConfig`` (defaults used when omitted).
            cartridges: Optional mapping of cartridge IDs to ``Cartridge``
                instances (loads all built-in cartridges when omitted).
        """
        self._lock = threading.RLock()
        self.ledger = ledger
        self.config = config or EngineConfig()
        self.cartridges = (
            cartridges if cartridges is not None else load_all_cartridges()
        )

        self._tiles: dict[tuple[str, str], _TileRuntime] = {}
        self._current_epoch: dict[str, int] = {}
        self._walker_points: dict[str, dict[str, int]] = {}
        self._epoch_obs_counts: dict[tuple[str, int, str], int] = {}
        self._ambiguity_counter: dict[str, int] = {}
        self._collusion_flags: dict[str, int] = {}
        self._pair_streaks: dict[str, dict[tuple[str, str], int]] = {}
        self._pair_outside_overlap: dict[
            str, dict[tuple[str, str], set[str]]
        ] = {}

        for cid, cart in self.cartridges.items():
            self._current_epoch[cid] = 1
            self._walker_points[cid] = {}
            self._ambiguity_counter[cid] = 0
            self._collusion_flags[cid] = 0
            self._pair_streaks[cid] = {}
            self._pair_outside_overlap[cid] = {}
            for tile in cart.tiles:
                self._tiles[(cid, tile.tile_id)] = _TileRuntime()

        self._replay_from_ledger()

    def _get_cartridge(self, cartridge_id: str) -> Cartridge:
        """Look up a loaded cartridge by ID or raise ``EngineError``.

        Args:
            cartridge_id: Cartridge identifier to resolve.

        Returns:
            Matching ``Cartridge`` instance.

        Raises:
            EngineError: If ``cartridge_id`` is not loaded.
        """
        if cartridge_id not in self.cartridges:
            raise EngineError(f"Unknown cartridge_id: {cartridge_id!r}.")
        return self.cartridges[cartridge_id]

    def _record_pair_coverification(
        self, cartridge_id: str, w1: str, w2: str
    ) -> int:
        """Update repeated-pair streak and outside-overlap tracking.

        Args:
            cartridge_id: Cartridge scoping the walker pair streak.
            w1: First agreeing walker hash.
            w2: Second agreeing walker hash.

        Returns:
            Updated consecutive co-verification streak count for ``(w1, w2)``.
        """
        pair = (w1, w2) if w1 < w2 else (w2, w1)
        streaks = self._pair_streaks[cartridge_id]
        overlap = self._pair_outside_overlap[cartridge_id]

        for existing_pair in list(streaks.keys()):
            if existing_pair == pair:
                continue
            u, v = existing_pair
            if w1 == u or w2 == u:
                overlap.setdefault(existing_pair, set()).add(u)
            if w1 == v or w2 == v:
                overlap.setdefault(existing_pair, set()).add(v)
            if overlap.get(existing_pair, set()) >= {u, v}:
                streaks[existing_pair] = 0
                overlap[existing_pair] = set()

        new_streak = streaks.get(pair, 0) + 1
        streaks[pair] = new_streak
        overlap[pair] = set()
        return new_streak

    def _apply_live_transition(
        self,
        *,
        cart: Cartridge,
        rt: _TileRuntime,
        walker_hash: str,
        label: str,
        epoch: int,
    ) -> dict[str, Any]:
        """Evaluate a live tile transition with collusion-guard enforcement.

        Args:
            cart: Owning ``Cartridge`` instance.
            rt: Mutable ``_TileRuntime`` for the target tile.
            walker_hash: Salted hash of the submitting walker.
            label: Validated rubric label submitted by the walker.
            epoch: Monotonic integer epoch for the observation.

        Returns:
            Dictionary describing ``resulting_state``, ``promote_seam``,
            ``points_awarded``, ``collusion_flagged``, and
            ``ambiguity_incremented``.

        Raises:
            EngineError: If the tile state and observation count are invalid.
        """
        cid = cart.cartridge_id
        obs_count = len(rt.observations)
        resulting_state = rt.state
        promote_seam = False
        points_awarded: dict[str, int] = {}
        collusion_triggered = False
        ambiguity_incremented = False
        guard_on = self.config.collusion_guard_enabled
        threshold = self.config.collusion_pair_threshold

        if rt.state == STATE_UNCHECKED and obs_count == 0:
            resulting_state = STATE_IN_AUDIT
        elif rt.state == STATE_IN_AUDIT and obs_count == 1:
            obs_a = rt.observations[0]
            if label == obs_a.label:
                pair_streak = self._record_pair_coverification(
                    cid, obs_a.walker_hash, walker_hash
                )
                if guard_on and pair_streak >= threshold:
                    resulting_state = STATE_COLLUSION_FLAGGED
                    rt.collusion_flagged = True
                    collusion_triggered = True
                    self._collusion_flags[cid] += 1
                elif label == cart.pass_label:
                    resulting_state = STATE_VERIFIED_COMPLIANT
                    rt.verified_label = label
                    rt.verified_epoch = epoch
                    pts = self.config.points_verified_compliant
                    points_awarded[obs_a.walker_hash] = pts
                    points_awarded[walker_hash] = pts
                else:
                    resulting_state = STATE_VERIFIED_SEAM
                    rt.verified_label = label
                    rt.verified_epoch = epoch
                    promote_seam = True
                    pts = self.config.points_verified_seam
                    points_awarded[obs_a.walker_hash] = pts
                    points_awarded[walker_hash] = pts
            else:
                resulting_state = STATE_BRINE_CONTESTED
                rt.ambiguity_hits += 1
                self._ambiguity_counter[cid] += 1
                ambiguity_incremented = True
        elif rt.state == STATE_BRINE_CONTESTED and obs_count == 2:
            obs_a, obs_b = rt.observations[0], rt.observations[1]
            matched_partner: str | None = None
            if label == obs_a.label:
                matched_partner = obs_a.walker_hash
            elif label == obs_b.label:
                matched_partner = obs_b.walker_hash

            if matched_partner is not None:
                pair_streak = self._record_pair_coverification(
                    cid, matched_partner, walker_hash
                )
                if guard_on and pair_streak >= threshold:
                    resulting_state = STATE_COLLUSION_FLAGGED
                    rt.collusion_flagged = True
                    collusion_triggered = True
                    self._collusion_flags[cid] += 1
                elif label == cart.pass_label:
                    resulting_state = STATE_VERIFIED_COMPLIANT
                    rt.verified_label = label
                    rt.verified_epoch = epoch
                    pts = self.config.points_verified_compliant
                    points_awarded[matched_partner] = pts
                    points_awarded[walker_hash] = pts
                else:
                    resulting_state = STATE_VERIFIED_SEAM
                    rt.verified_label = label
                    rt.verified_epoch = epoch
                    promote_seam = True
                    pts = self.config.points_verified_seam
                    points_awarded[matched_partner] = pts
                    points_awarded[walker_hash] = pts
            else:
                resulting_state = STATE_BRINE_CONTESTED
                rt.escalated_rubric_ambiguity = True
                rt.ambiguity_hits += 1
                self._ambiguity_counter[cid] += 1
                ambiguity_incremented = True
        elif rt.state == STATE_COLLUSION_FLAGGED and obs_count in (2, 3):
            # The observation triggering COLLUSION_FLAGGED agreed with an
            # earlier walker on flagged_label.
            flagged_label = rt.observations[-1].label
            if label == flagged_label:
                agreeing = [
                    obs.walker_hash
                    for obs in rt.observations
                    if obs.label == flagged_label
                ]
                max_streak = max(
                    self._record_pair_coverification(cid, partner, walker_hash)
                    for partner in agreeing
                )
                if guard_on and max_streak >= threshold:
                    resulting_state = STATE_BRINE_CONTESTED
                    rt.escalated_rubric_ambiguity = True
                    rt.collusion_flagged = True
                    collusion_triggered = True
                    self._collusion_flags[cid] += 1
                    rt.ambiguity_hits += 1
                    self._ambiguity_counter[cid] += 1
                    ambiguity_incremented = True
                elif label == cart.pass_label:
                    resulting_state = STATE_VERIFIED_COMPLIANT
                    rt.verified_label = label
                    rt.verified_epoch = epoch
                    points_awarded[walker_hash] = (
                        self.config.points_verified_compliant
                    )
                else:
                    resulting_state = STATE_VERIFIED_SEAM
                    rt.verified_label = label
                    rt.verified_epoch = epoch
                    promote_seam = True
                    points_awarded[walker_hash] = (
                        self.config.points_verified_seam
                    )
            else:
                resulting_state = STATE_BRINE_CONTESTED
                rt.escalated_rubric_ambiguity = True
                rt.ambiguity_hits += 1
                self._ambiguity_counter[cid] += 1
                ambiguity_incremented = True
        else:
            raise EngineError(
                f"Invalid transition state {rt.state} with "
                f"{obs_count} observations."
            )

        rt.state = resulting_state
        for wh, pts in points_awarded.items():
            self._walker_points[cid][wh] = (
                self._walker_points[cid].get(wh, 0) + pts
            )
        count_key = (cid, epoch, walker_hash)
        self._epoch_obs_counts[count_key] = (
            self._epoch_obs_counts.get(count_key, 0) + 1
        )
        if epoch > self._current_epoch[cid]:
            self._current_epoch[cid] = epoch

        return {
            "resulting_state": resulting_state,
            "promote_seam": promote_seam,
            "points_awarded": points_awarded,
            "collusion_flagged": collusion_triggered,
            "ambiguity_incremented": ambiguity_incremented,
        }

    def _replay_entry(
        self, cart: Cartridge, rt: _TileRuntime, entry: LedgerEntry
    ) -> None:
        """Replay a committed ledger entry honoring its recorded state.

        Args:
            cart: Owning ``Cartridge`` instance.
            rt: Mutable ``_TileRuntime`` for the entry's tile.
            entry: Persisted ``LedgerEntry`` to fold into runtime state.
        """
        cid = cart.cartridge_id
        prev_state = rt.state
        recorded = entry.resulting_state
        wh = entry.walker_hash
        lbl = entry.label
        ep = entry.epoch

        agreeing = [
            obs.walker_hash for obs in rt.observations if obs.label == lbl
        ]
        if recorded in (STATE_VERIFIED_SEAM, STATE_VERIFIED_COMPLIANT):
            for partner in agreeing:
                self._record_pair_coverification(cid, partner, wh)
            rt.verified_label = lbl
            rt.verified_epoch = ep
            if recorded == STATE_VERIFIED_SEAM:
                rt.promoted_receipt_hash = entry.entry_hash
            pts = (
                self.config.points_verified_seam
                if recorded == STATE_VERIFIED_SEAM
                else self.config.points_verified_compliant
            )
            if prev_state == STATE_COLLUSION_FLAGGED:
                self._walker_points[cid][wh] = (
                    self._walker_points[cid].get(wh, 0) + pts
                )
            else:
                if agreeing:
                    partner = agreeing[0]
                    self._walker_points[cid][partner] = (
                        self._walker_points[cid].get(partner, 0) + pts
                    )
                self._walker_points[cid][wh] = (
                    self._walker_points[cid].get(wh, 0) + pts
                )
        elif recorded == STATE_COLLUSION_FLAGGED:
            for partner in agreeing:
                self._record_pair_coverification(cid, partner, wh)
            rt.collusion_flagged = True
            self._collusion_flags[cid] += 1
        elif recorded == STATE_BRINE_CONTESTED:
            rt.ambiguity_hits += 1
            self._ambiguity_counter[cid] += 1
            if prev_state in (STATE_BRINE_CONTESTED, STATE_COLLUSION_FLAGGED):
                rt.escalated_rubric_ambiguity = True
                if (
                    prev_state == STATE_COLLUSION_FLAGGED
                    and rt.observations
                    and lbl == rt.observations[-1].label
                    and agreeing
                ):
                    for partner in agreeing:
                        self._record_pair_coverification(cid, partner, wh)
                    self._collusion_flags[cid] += 1

        rt.state = recorded
        rt.observations.append(
            ObservationRecord(
                walker_hash=wh,
                label=lbl,
                receipt_hash=entry.entry_hash,
                epoch=ep,
            )
        )
        count_key = (cid, ep, wh)
        self._epoch_obs_counts[count_key] = (
            self._epoch_obs_counts.get(count_key, 0) + 1
        )
        if ep > self._current_epoch[cid]:
            self._current_epoch[cid] = ep

    def _replay_from_ledger(self) -> None:
        """Deterministically reconstruct engine state from persisted rows."""
        for entry in self.ledger.fetch_entries():
            if entry.cartridge_id not in self.cartridges:
                continue
            cart = self.cartridges[entry.cartridge_id]
            key = (entry.cartridge_id, entry.tile_id)
            if key not in self._tiles:
                continue
            self._replay_entry(cart, self._tiles[key], entry)

    def has_any_sealed_entries(self) -> bool:
        """Return True if any tile across any cartridge is under blind seal."""
        with self._lock:
            return any(
                rt.state in SEALED_STATES for rt in self._tiles.values()
            )

    def public_ledger_head_hash(self) -> str:
        """Return ledger head hash if unsealed/empty, else blind placeholder.

        Returns:
            Hex digest of the latest entry, ``GENESIS_HASH`` if empty, or
            ``BLIND_SEALED_VALUE`` when the head entry belongs to a sealed
            tile.
        """
        with self._lock:
            meta = self.ledger.head_entry_meta()
            if meta is None:
                return GENESIS_HASH
            cid, tid, head_h = meta
            rt = self._tiles.get((cid, tid))
            if rt is None or rt.state not in TERMINAL_STATES:
                return BLIND_SEALED_VALUE
            return head_h

    def get_public_ledger_verify(self) -> dict[str, Any]:
        """Return cryptographic ledger verification with sealed redaction.

        Redacts ``max_receipt_bytes`` and ``head_hash`` whenever any tile is
        under blind seal so label length cannot leak through side channels.

        Returns:
            Public verification report dictionary.
        """
        with self._lock:
            rep = self.ledger.verify_chain()
            sealed_active = self.has_any_sealed_entries()
            out = dict(rep)
            out["all_receipts_under_400b"] = (
                rep["max_receipt_bytes"] < MAX_RECEIPT_BYTES
            )
            out["blind_seal_active"] = sealed_active
            if sealed_active:
                out["max_receipt_bytes"] = None
                out["max_receipt_bytes_redacted"] = True
            else:
                out["max_receipt_bytes_redacted"] = False
            out["head_hash"] = self.public_ledger_head_hash()
            return out

    def advance_epoch(self, cartridge_id: str, *, steps: int = 1) -> int:
        """Advance the monotonic epoch counter for a cartridge.

        Args:
            cartridge_id: Target cartridge identifier.
            steps: Positive integer increment in ``[1, 100]``.

        Returns:
            Updated current epoch for ``cartridge_id``.

        Raises:
            EngineError: If ``steps`` is out of bounds or ``cartridge_id`` is
                unknown.
        """
        if type(steps) is not int or steps < 1 or steps > 100:
            raise EngineError("steps must be an int in [1, 100].")
        with self._lock:
            self._get_cartridge(cartridge_id)
            self._current_epoch[cartridge_id] += steps
            return self._current_epoch[cartridge_id]

    def current_epoch(self, cartridge_id: str) -> int:
        """Return the current integer epoch for ``cartridge_id``.

        Args:
            cartridge_id: Target cartridge identifier.

        Returns:
            Current monotonic epoch integer.

        Raises:
            EngineError: If ``cartridge_id`` is unknown.
        """
        with self._lock:
            self._get_cartridge(cartridge_id)
            return self._current_epoch[cartridge_id]

    def submit_observation(
        self,
        *,
        cartridge_id: str,
        tile_id: str,
        raw_walker_id: str,
        label: str,
        epoch: int | None = None,
        blinding_nonce: str | None = None,
    ) -> dict[str, Any]:
        """Record a blind walker observation and commit it to the ledger.

        Args:
            cartridge_id: Built-in cartridge identifier.
            tile_id: Target coarse public-asset tile identifier.
            raw_walker_id: Pseudonymous ASCII walker handle (hashed, never
                persisted raw).
            label: Rubric label submitted for the tile.
            epoch: Optional explicit epoch (>= current cartridge epoch).
            blinding_nonce: Optional 16-hex nonce for deterministic tests.

        Returns:
            Blind-safe observation outcome dictionary.

        Raises:
            EngineError: On unknown cartridge/tile, invalid label, or invalid
                epoch.
            TileAlreadyVerifiedError: If the tile is already terminal.
            TileEscalatedError: If the tile is escalated for rubric review.
            SelfVerificationError: If the walker already observed this tile.
            RateCapExceededError: If the walker reached the epoch cap.
        """
        with self._lock:
            cart = self._get_cartridge(cartridge_id)
            if (cartridge_id, tile_id) not in self._tiles:
                raise EngineError(
                    f"Unknown tile_id {tile_id!r} for cartridge "
                    f"{cartridge_id!r}."
                )
            if label not in cart.valid_labels:
                raise EngineError(
                    f"Invalid label {label!r} for {cartridge_id}; valid: "
                    f"{sorted(cart.valid_labels)}."
                )
            walker_hash = self.ledger.hash_walker(raw_walker_id)
            rt = self._tiles[(cartridge_id, tile_id)]

            if rt.state in TERMINAL_STATES:
                raise TileAlreadyVerifiedError(
                    f"Tile {tile_id} is already monotonically finalized as "
                    f"{rt.state} (r_to_w == 0)."
                )
            if rt.escalated_rubric_ambiguity:
                raise TileEscalatedError(
                    f"Tile {tile_id} is escalated to municipal rubric review."
                )
            if any(obs.walker_hash == walker_hash for obs in rt.observations):
                raise SelfVerificationError(
                    f"Walker {walker_hash} already observed {tile_id}; "
                    "independent Walker B != Walker A required."
                )

            cur_ep = self._current_epoch[cartridge_id]
            use_epoch = cur_ep if epoch is None else epoch
            if type(use_epoch) is not int or use_epoch < cur_ep:
                raise EngineError("epoch must be >= current cartridge epoch.")

            used = self._epoch_obs_counts.get(
                (cartridge_id, use_epoch, walker_hash), 0
            )
            if used >= self.config.max_obs_per_walker_per_epoch:
                raise RateCapExceededError(
                    f"Walker {walker_hash} reached epoch {use_epoch} cap "
                    f"({self.config.max_obs_per_walker_per_epoch} "
                    "observations)."
                )

            snap_rt = _TileRuntime(
                state=rt.state,
                observations=list(rt.observations),
                verified_label=rt.verified_label,
                verified_epoch=rt.verified_epoch,
                promoted_receipt_hash=rt.promoted_receipt_hash,
                ambiguity_hits=rt.ambiguity_hits,
                escalated_rubric_ambiguity=rt.escalated_rubric_ambiguity,
                collusion_flagged=rt.collusion_flagged,
            )
            snap_streaks = dict(self._pair_streaks[cartridge_id])
            snap_overlap = {
                k: set(v)
                for k, v in self._pair_outside_overlap[cartridge_id].items()
            }
            snap_points = dict(self._walker_points[cartridge_id])
            snap_ambig = self._ambiguity_counter[cartridge_id]
            snap_coll = self._collusion_flags[cartridge_id]
            snap_epoch = self._current_epoch[cartridge_id]
            count_key = (cartridge_id, use_epoch, walker_hash)
            snap_count = self._epoch_obs_counts.get(count_key, 0)

            try:
                outcome = self._apply_live_transition(
                    cart=cart,
                    rt=rt,
                    walker_hash=walker_hash,
                    label=label,
                    epoch=use_epoch,
                )
                entry: LedgerEntry = self.ledger.append_observation(
                    cartridge_id=cartridge_id,
                    tile_id=tile_id,
                    walker_hash=walker_hash,
                    label=label,
                    resulting_state=outcome["resulting_state"],
                    epoch=use_epoch,
                    promote_seam=outcome["promote_seam"],
                    blinding_nonce=blinding_nonce,
                )
            except Exception:
                self._tiles[(cartridge_id, tile_id)] = snap_rt
                self._pair_streaks[cartridge_id] = snap_streaks
                self._pair_outside_overlap[cartridge_id] = snap_overlap
                self._walker_points[cartridge_id] = snap_points
                self._ambiguity_counter[cartridge_id] = snap_ambig
                self._collusion_flags[cartridge_id] = snap_coll
                self._current_epoch[cartridge_id] = snap_epoch
                self._epoch_obs_counts[count_key] = snap_count
                raise

            rt.observations.append(
                ObservationRecord(
                    walker_hash=walker_hash,
                    label=label,
                    receipt_hash=entry.entry_hash,
                    epoch=use_epoch,
                )
            )
            if outcome["promote_seam"]:
                rt.promoted_receipt_hash = entry.entry_hash

            is_terminal = outcome["resulting_state"] in TERMINAL_STATES
            return {
                "ok": True,
                "cartridge_id": cartridge_id,
                "tile_id": tile_id,
                "walker_hash": walker_hash,
                "epoch": use_epoch,
                "resulting_state": outcome["resulting_state"],
                "verified_label": rt.verified_label if is_terminal else None,
                "blind_sealed": not is_terminal,
                "promoted_to_work_order": outcome["promote_seam"],
                "collusion_flagged": outcome["collusion_flagged"],
                "ambiguity_incremented": outcome["ambiguity_incremented"],
                "points_awarded": outcome["points_awarded"],
                "seq": entry.seq,
                "receipt_hash": (
                    entry.entry_hash if is_terminal else BLIND_SEALED_VALUE
                ),
                "receipt_bytes_len": (
                    entry.receipt_bytes_len if is_terminal else None
                ),
                "receipt_under_400b": (
                    entry.receipt_bytes_len < MAX_RECEIPT_BYTES
                ),
                "raw_pii_stored": False,
                "biometrics_required": False,
                "certifies_zero_unknowns": False,
            }

    def _tile_is_stale(self, cartridge_id: str, rt: _TileRuntime) -> bool:
        """Return True if a verified seam has aged past the staleness TTL.

        Args:
            cartridge_id: Owning cartridge identifier.
            rt: Tile runtime state.

        Returns:
            True when ``state == STATE_VERIFIED_SEAM`` and epoch age exceeds
            ``config.staleness_ttl_epochs``.
        """
        if rt.state != STATE_VERIFIED_SEAM or rt.verified_epoch is None:
            return False
        age = self._current_epoch[cartridge_id] - rt.verified_epoch
        return age > self.config.staleness_ttl_epochs

    def get_blind_tile_view(
        self,
        cartridge_id: str,
        tile_id: str,
        *,
        viewer_walker_id: str | None = None,
    ) -> dict[str, Any]:
        """Return a strictly blind projection of a single tile.

        Never exposes unfinalized Walker A/B labels, sealed receipt hashes,
        or simulation-only ground truth.

        Args:
            cartridge_id: Built-in cartridge identifier.
            tile_id: Target tile identifier.
            viewer_walker_id: Optional caller handle to compute
                ``viewer_already_observed`` and ``needs_blind_audit``.

        Returns:
            JSON-serializable blind tile view dictionary.

        Raises:
            EngineError: If ``cartridge_id`` or ``tile_id`` is unknown.
        """
        with self._lock:
            cart = self._get_cartridge(cartridge_id)
            tmap = cart.tile_map()
            if tile_id not in tmap:
                raise EngineError(f"Unknown tile_id {tile_id!r}.")
            tile = tmap[tile_id]
            rt = self._tiles[(cartridge_id, tile_id)]
            viewer_hash = (
                self.ledger.hash_walker(viewer_walker_id)
                if viewer_walker_id
                else None
            )
            already_observed = bool(
                viewer_hash is not None
                and any(
                    obs.walker_hash == viewer_hash for obs in rt.observations
                )
            )
            is_terminal = rt.state in TERMINAL_STATES
            needs_blind_audit = (
                rt.state in SEALED_STATES
                and not already_observed
                and not rt.escalated_rubric_ambiguity
            )
            stale = self._tile_is_stale(cartridge_id, rt)
            receipt_hashes = (
                [obs.receipt_hash for obs in rt.observations]
                if is_terminal
                else []
            )
            return {
                "tile_id": tile.tile_id,
                "cartridge_id": cartridge_id,
                "zone": tile.zone,
                "corridor_label": tile.corridor_label,
                "grid_x": tile.grid_x,
                "grid_y": tile.grid_y,
                "official_map_claim": tile.official_map_claim,
                "state": rt.state,
                "observation_count": len(rt.observations),
                "blind_sealed": rt.state in SEALED_STATES,
                "verified_label": rt.verified_label if is_terminal else None,
                "verified_epoch": rt.verified_epoch if is_terminal else None,
                "stale_repair_risk": stale,
                "reverification_recommended": stale,
                "ambiguity_hits": rt.ambiguity_hits,
                "escalated_rubric_ambiguity": rt.escalated_rubric_ambiguity,
                "collusion_flagged": rt.collusion_flagged,
                "viewer_already_observed": already_observed,
                "needs_blind_audit": needs_blind_audit,
                "receipt_hashes": receipt_hashes,
                "raw_pii_stored": False,
                "biometrics_required": False,
                "certifies_zero_unknowns": False,
            }

    def get_verified_seams(self, cartridge_id: str) -> list[dict[str, Any]]:
        """Return promoted verified seams enriched with TTL staleness flags.

        Args:
            cartridge_id: Target cartridge identifier.

        Returns:
            List of promoted seam dictionaries ordered by ``promo_id``.

        Raises:
            EngineError: If ``cartridge_id`` is unknown.
        """
        with self._lock:
            self._get_cartridge(cartridge_id)
            promoted = self.ledger.fetch_promoted_seams(cartridge_id)
            out: list[dict[str, Any]] = []
            for row in promoted:
                rt = self._tiles[(cartridge_id, row["tile_id"])]
                item = dict(row)
                item["stale_repair_risk"] = self._tile_is_stale(
                    cartridge_id, rt
                )
                out.append(item)
            return out

    def get_summary_stats(self, cartridge_id: str) -> dict[str, Any]:
        """Return aggregate state counts and guard metrics for a cartridge.

        Args:
            cartridge_id: Target cartridge identifier.

        Returns:
            Dictionary of tile state totals, staleness count, ambiguity
            counter, collusion flags, epoch metadata, and safety flags.

        Raises:
            EngineError: If ``cartridge_id`` is unknown.
        """
        with self._lock:
            cart = self._get_cartridge(cartridge_id)
            counts = {
                STATE_UNCHECKED: 0,
                STATE_IN_AUDIT: 0,
                STATE_VERIFIED_SEAM: 0,
                STATE_VERIFIED_COMPLIANT: 0,
                STATE_BRINE_CONTESTED: 0,
                STATE_COLLUSION_FLAGGED: 0,
            }
            stale_seams = 0
            for tile in cart.tiles:
                rt = self._tiles[(cartridge_id, tile.tile_id)]
                counts[rt.state] += 1
                if self._tile_is_stale(cartridge_id, rt):
                    stale_seams += 1

            return {
                "cartridge_id": cartridge_id,
                "total_tiles": len(cart.tiles),
                "unchecked": counts[STATE_UNCHECKED],
                "in_audit": counts[STATE_IN_AUDIT],
                "verified_seam": counts[STATE_VERIFIED_SEAM],
                "verified_compliant": counts[STATE_VERIFIED_COMPLIANT],
                "brine_contested": counts[STATE_BRINE_CONTESTED],
                "collusion_flagged": counts[STATE_COLLUSION_FLAGGED],
                "stale_verified_seams": stale_seams,
                "state_rubric_ambiguity_count": (
                    self._ambiguity_counter[cartridge_id]
                ),
                "collusion_flags_raised": self._collusion_flags[cartridge_id],
                "current_epoch": self._current_epoch[cartridge_id],
                "staleness_ttl_epochs": self.config.staleness_ttl_epochs,
                "r_to_w": 0,
                "raw_pii_stored": False,
                "biometrics_required": False,
                "certifies_zero_unknowns": False,
            }

    def get_blind_board_state(
        self,
        cartridge_id: str,
        *,
        viewer_walker_id: str | None = None,
    ) -> dict[str, Any]:
        """Return full blind board state for UI/API consumption.

        Args:
            cartridge_id: Target cartridge identifier.
            viewer_walker_id: Optional caller handle for quota and tile flags.

        Returns:
            Dictionary with cartridge metadata, viewer quota, summary stats,
            pseudonymous scoreboard, blind tiles, and redacted head hash.

        Raises:
            EngineError: If ``cartridge_id`` is unknown.
        """
        with self._lock:
            cart = self._get_cartridge(cartridge_id)
            viewer_hash = (
                self.ledger.hash_walker(viewer_walker_id)
                if viewer_walker_id
                else None
            )
            cur_epoch = self._current_epoch[cartridge_id]
            used_quota = (
                self._epoch_obs_counts.get(
                    (cartridge_id, cur_epoch, viewer_hash), 0
                )
                if viewer_hash is not None
                else 0
            )
            tiles = [
                self.get_blind_tile_view(
                    cartridge_id, t.tile_id, viewer_walker_id=viewer_walker_id
                )
                for t in cart.tiles
            ]
            scoreboard = [
                {"walker_hash": wh, "points": pts}
                for wh, pts in sorted(
                    self._walker_points[cartridge_id].items(),
                    key=lambda kv: (-kv[1], kv[0]),
                )
            ]
            cap = self.config.max_obs_per_walker_per_epoch
            return {
                "cartridge": cart.public_metadata(),
                "viewer_walker_hash": viewer_hash,
                "viewer_epoch_used": used_quota,
                "viewer_epoch_cap": cap,
                "viewer_epoch_remaining": max(0, cap - used_quota),
                "stats": self.get_summary_stats(cartridge_id),
                "scoreboard": scoreboard,
                "tiles": tiles,
                "ledger_head_hash": self.public_ledger_head_hash(),
                "raw_pii_stored": False,
                "biometrics_required": False,
                "certifies_zero_unknowns": False,
            }

    def get_recent_ledger_redacted(
        self,
        cartridge_id: str | None = None,
        *,
        limit: int = 25,
    ) -> list[dict[str, Any]]:
        """Return recent ledger entries with sealed labels/hashes redacted.

        Args:
            cartridge_id: Optional cartridge filter (all cartridges if None).
            limit: Maximum number of newest entries to return (clamped to
                ``1..200``).

        Returns:
            List of redacted entry dictionaries ordered newest-first.
        """
        with self._lock:
            all_entries = self.ledger.fetch_entries()
            sealed_by_seq: dict[int, bool] = {}
            for e in all_entries:
                rt = self._tiles.get((e.cartridge_id, e.tile_id))
                sealed_by_seq[e.seq] = (
                    True if rt is None else (rt.state not in TERMINAL_STATES)
                )

            filtered = [
                e
                for e in all_entries
                if cartridge_id is None or e.cartridge_id == cartridge_id
            ]
            tail = filtered[-max(1, min(limit, 200)) :]
            out: list[dict[str, Any]] = []
            for entry in reversed(tail):
                redact = sealed_by_seq.get(entry.seq, True)
                prev_sealed = (
                    sealed_by_seq.get(entry.seq - 1, False)
                    if entry.seq > 1
                    else False
                )
                out.append(
                    entry.to_dict(
                        redact_label=redact, redact_prev_hash=prev_sealed
                    )
                )
            return out

    def build_exports(self, cartridge_id: str) -> dict[str, Any]:
        """Build GeoJSON, CSV, and under-400-word digest packs for a cartridge.

        Args:
            cartridge_id: Target cartridge identifier.

        Returns:
            Dictionary with ``geojson``, ``csv``, and ``digest`` keys.

        Raises:
            EngineError: If ``cartridge_id`` is unknown.
        """
        with self._lock:
            cart = self._get_cartridge(cartridge_id)
            seams = self.get_verified_seams(cartridge_id)
            stats = self.get_summary_stats(cartridge_id)
            contested = [
                {
                    "tile_id": t.tile_id,
                    "ambiguity_hits": self._tiles[
                        (cartridge_id, t.tile_id)
                    ].ambiguity_hits,
                }
                for t in cart.tiles
                if self._tiles[(cartridge_id, t.tile_id)].state
                == STATE_BRINE_CONTESTED
            ]
            head = self.public_ledger_head_hash()
            return {
                "geojson": export_geojson(cart, seams, ledger_head_hash=head),
                "csv": export_csv(cart, seams),
                "digest": build_work_order_digest(
                    cart,
                    stats=stats,
                    verified_seams=seams,
                    contested_tiles=contested,
                    ledger_head_hash=head,
                ),
            }
