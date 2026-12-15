"""Double-blind Walker A != Walker B state machine with deterministic anti-gaming guards."""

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
SEALED_STATES = frozenset({STATE_IN_AUDIT, STATE_BRINE_CONTESTED, STATE_COLLUSION_FLAGGED})


class EngineError(ValueError):
    """Base error for game-state or anti-gaming rejections."""

    status_code: int = 400
    error_code: str = "ENGINE_ERROR"


class SelfVerificationError(EngineError):
    status_code = 409
    error_code = "SELF_VERIFICATION_FORBIDDEN"


class TileAlreadyVerifiedError(EngineError):
    status_code = 409
    error_code = "TILE_ALREADY_VERIFIED"


class TileEscalatedError(EngineError):
    status_code = 409
    error_code = "TILE_ESCALATED_RUBRIC_REVIEW"


class RateCapExceededError(EngineError):
    status_code = 429
    error_code = "EPOCH_RATE_CAP_EXCEEDED"


@dataclass(frozen=True)
class EngineConfig:
    max_obs_per_walker_per_epoch: int = 8
    collusion_pair_threshold: int = 3
    collusion_guard_enabled: bool = True
    staleness_ttl_epochs: int = 3
    points_verified_seam: int = 10
    points_verified_compliant: int = 4


@dataclass(frozen=True)
class ObservationRecord:
    walker_hash: str
    label: str
    receipt_hash: str
    epoch: int


@dataclass
class _TileRuntime:
    state: str = STATE_UNCHECKED
    observations: list[ObservationRecord] = field(default_factory=list)
    verified_label: str | None = None
    verified_epoch: int | None = None
    promoted_receipt_hash: str | None = None
    ambiguity_hits: int = 0
    escalated_rubric_ambiguity: bool = False
    collusion_flagged: bool = False


class MetisEngine:
    """Thread-safe double-blind state machine backed by append-only VerifiedLedger."""

    def __init__(
        self,
        ledger: VerifiedLedger,
        *,
        config: EngineConfig | None = None,
        cartridges: dict[str, Cartridge] | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self.ledger = ledger
        self.config = config or EngineConfig()
        self.cartridges = cartridges if cartridges is not None else load_all_cartridges()

        self._tiles: dict[tuple[str, str], _TileRuntime] = {}
        self._current_epoch: dict[str, int] = {}
        self._walker_points: dict[str, dict[str, int]] = {}
        self._epoch_obs_counts: dict[tuple[str, int, str], int] = {}
        self._ambiguity_counter: dict[str, int] = {}
        self._collusion_flags: dict[str, int] = {}
        self._pair_streaks: dict[str, dict[tuple[str, str], int]] = {}
        self._pair_outside_overlap: dict[str, dict[tuple[str, str], set[str]]] = {}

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
        if cartridge_id not in self.cartridges:
            raise EngineError(f"Unknown cartridge_id: {cartridge_id!r}.")
        return self.cartridges[cartridge_id]

    def _record_pair_coverification(self, cartridge_id: str, w1: str, w2: str) -> int:
        """Update consecutive repeated-pair count and outside-overlap state; return new pair streak."""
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
        """Evaluate live state transition with full collusion-guard enforcement across all consensus paths."""
        cid = cart.cartridge_id
        obs_count = len(rt.observations)
        resulting_state = rt.state
        promote_seam = False
        points_awarded: dict[str, int] = {}
        collusion_triggered = False
        ambiguity_incremented = False

        if rt.state == STATE_UNCHECKED and obs_count == 0:
            resulting_state = STATE_IN_AUDIT
        elif rt.state == STATE_IN_AUDIT and obs_count == 1:
            obs_a = rt.observations[0]
            if label == obs_a.label:
                pair_streak = self._record_pair_coverification(cid, obs_a.walker_hash, walker_hash)
                if self.config.collusion_guard_enabled and pair_streak >= self.config.collusion_pair_threshold:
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
                pair_streak = self._record_pair_coverification(cid, matched_partner, walker_hash)
                if self.config.collusion_guard_enabled and pair_streak >= self.config.collusion_pair_threshold:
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
            # The observation that triggered COLLUSION_FLAGGED agreed with an earlier walker on flagged_label.
            flagged_label = rt.observations[-1].label
            if label == flagged_label:
                agreeing = [obs.walker_hash for obs in rt.observations if obs.label == flagged_label]
                max_streak = max(
                    self._record_pair_coverification(cid, partner, walker_hash) for partner in agreeing
                )
                if self.config.collusion_guard_enabled and max_streak >= self.config.collusion_pair_threshold:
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
                    points_awarded[walker_hash] = self.config.points_verified_compliant
                else:
                    resulting_state = STATE_VERIFIED_SEAM
                    rt.verified_label = label
                    rt.verified_epoch = epoch
                    promote_seam = True
                    points_awarded[walker_hash] = self.config.points_verified_seam
            else:
                resulting_state = STATE_BRINE_CONTESTED
                rt.escalated_rubric_ambiguity = True
                rt.ambiguity_hits += 1
                self._ambiguity_counter[cid] += 1
                ambiguity_incremented = True
        else:
            raise EngineError(f"Invalid transition state {rt.state} with {obs_count} observations.")

        rt.state = resulting_state
        for wh, pts in points_awarded.items():
            self._walker_points[cid][wh] = self._walker_points[cid].get(wh, 0) + pts
        self._epoch_obs_counts[(cid, epoch, walker_hash)] = (
            self._epoch_obs_counts.get((cid, epoch, walker_hash), 0) + 1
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

    def _replay_entry(self, cart: Cartridge, rt: _TileRuntime, entry: LedgerEntry) -> None:
        """Faithfully replay a committed ledger entry using its recorded resulting_state."""
        cid = cart.cartridge_id
        prev_state = rt.state
        recorded = entry.resulting_state
        wh = entry.walker_hash
        lbl = entry.label
        ep = entry.epoch

        agreeing = [obs.walker_hash for obs in rt.observations if obs.label == lbl]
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
                self._walker_points[cid][wh] = self._walker_points[cid].get(wh, 0) + pts
            else:
                if agreeing:
                    partner = agreeing[0]
                    self._walker_points[cid][partner] = self._walker_points[cid].get(partner, 0) + pts
                self._walker_points[cid][wh] = self._walker_points[cid].get(wh, 0) + pts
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
        self._epoch_obs_counts[(cid, ep, wh)] = self._epoch_obs_counts.get((cid, ep, wh), 0) + 1
        if ep > self._current_epoch[cid]:
            self._current_epoch[cid] = ep

    def _replay_from_ledger(self) -> None:
        """Deterministically reconstruct engine state honoring committed ledger resulting_state."""
        for entry in self.ledger.fetch_entries():
            if entry.cartridge_id not in self.cartridges:
                continue
            cart = self.cartridges[entry.cartridge_id]
            key = (entry.cartridge_id, entry.tile_id)
            if key not in self._tiles:
                continue
            self._replay_entry(cart, self._tiles[key], entry)

    def has_any_sealed_entries(self) -> bool:
        """Return True if any tile across any cartridge is currently under blind seal."""
        with self._lock:
            return any(rt.state in SEALED_STATES for rt in self._tiles.values())

    def public_ledger_head_hash(self) -> str:
        """Return ledger head hash if unsealed/empty, or '[BLIND_SEALED]' if head entry is sealed."""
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
        """Return cryptographic ledger verification with sealed-entry side-channels redacted."""
        with self._lock:
            rep = self.ledger.verify_chain()
            sealed_active = self.has_any_sealed_entries()
            out = dict(rep)
            out["all_receipts_under_400b"] = rep["max_receipt_bytes"] < MAX_RECEIPT_BYTES
            out["blind_seal_active"] = sealed_active
            if sealed_active:
                out["max_receipt_bytes"] = None
                out["max_receipt_bytes_redacted"] = True
            else:
                out["max_receipt_bytes_redacted"] = False
            out["head_hash"] = self.public_ledger_head_hash()
            return out

    def advance_epoch(self, cartridge_id: str, *, steps: int = 1) -> int:
        if type(steps) is not int or steps < 1 or steps > 100:
            raise EngineError("steps must be an int in [1, 100].")
        with self._lock:
            self._get_cartridge(cartridge_id)
            self._current_epoch[cartridge_id] += steps
            return self._current_epoch[cartridge_id]

    def current_epoch(self, cartridge_id: str) -> int:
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
        """Record a blind walker observation, enforce all anti-gaming guards, and commit to ledger."""
        with self._lock:
            cart = self._get_cartridge(cartridge_id)
            if (cartridge_id, tile_id) not in self._tiles:
                raise EngineError(f"Unknown tile_id {tile_id!r} for cartridge {cartridge_id!r}.")
            if label not in cart.valid_labels:
                raise EngineError(
                    f"Invalid label {label!r} for {cartridge_id}; valid: {sorted(cart.valid_labels)}."
                )
            walker_hash = self.ledger.hash_walker(raw_walker_id)
            rt = self._tiles[(cartridge_id, tile_id)]

            if rt.state in TERMINAL_STATES:
                raise TileAlreadyVerifiedError(
                    f"Tile {tile_id} is already monotonically finalized as {rt.state} (r_to_w == 0)."
                )
            if rt.escalated_rubric_ambiguity:
                raise TileEscalatedError(
                    f"Tile {tile_id} is escalated to municipal rubric review."
                )
            if any(obs.walker_hash == walker_hash for obs in rt.observations):
                raise SelfVerificationError(
                    f"Walker {walker_hash} already observed {tile_id}; independent Walker B != Walker A required."
                )

            use_epoch = self._current_epoch[cartridge_id] if epoch is None else epoch
            if type(use_epoch) is not int or use_epoch < self._current_epoch[cartridge_id]:
                raise EngineError("epoch must be >= current cartridge epoch.")

            used = self._epoch_obs_counts.get((cartridge_id, use_epoch, walker_hash), 0)
            if used >= self.config.max_obs_per_walker_per_epoch:
                raise RateCapExceededError(
                    f"Walker {walker_hash} reached epoch {use_epoch} cap "
                    f"({self.config.max_obs_per_walker_per_epoch} observations)."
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
            snap_overlap = {k: set(v) for k, v in self._pair_outside_overlap[cartridge_id].items()}
            snap_points = dict(self._walker_points[cartridge_id])
            snap_ambig = self._ambiguity_counter[cartridge_id]
            snap_coll = self._collusion_flags[cartridge_id]
            snap_epoch = self._current_epoch[cartridge_id]
            snap_count = self._epoch_obs_counts.get((cartridge_id, use_epoch, walker_hash), 0)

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
                self._epoch_obs_counts[(cartridge_id, use_epoch, walker_hash)] = snap_count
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
                "receipt_hash": entry.entry_hash if is_terminal else BLIND_SEALED_VALUE,
                "receipt_bytes_len": entry.receipt_bytes_len if is_terminal else None,
                "receipt_under_400b": entry.receipt_bytes_len < MAX_RECEIPT_BYTES,
                "raw_pii_stored": False,
                "biometrics_required": False,
                "certifies_zero_unknowns": False,
            }

    def _tile_is_stale(self, cartridge_id: str, rt: _TileRuntime) -> bool:
        if rt.state != STATE_VERIFIED_SEAM or rt.verified_epoch is None:
            return False
        return (self._current_epoch[cartridge_id] - rt.verified_epoch) > self.config.staleness_ttl_epochs

    def get_blind_tile_view(
        self,
        cartridge_id: str,
        tile_id: str,
        *,
        viewer_walker_id: str | None = None,
    ) -> dict[str, Any]:
        """Return strictly blind tile projection: ZERO Walker A/B labels while sealed, ZERO ground truth."""
        with self._lock:
            cart = self._get_cartridge(cartridge_id)
            tmap = cart.tile_map()
            if tile_id not in tmap:
                raise EngineError(f"Unknown tile_id {tile_id!r}.")
            tile = tmap[tile_id]
            rt = self._tiles[(cartridge_id, tile_id)]
            viewer_hash = self.ledger.hash_walker(viewer_walker_id) if viewer_walker_id else None
            already_observed = bool(
                viewer_hash is not None and any(obs.walker_hash == viewer_hash for obs in rt.observations)
            )
            is_terminal = rt.state in TERMINAL_STATES
            needs_blind_audit = (
                rt.state in SEALED_STATES
                and not already_observed
                and not rt.escalated_rubric_ambiguity
            )
            stale = self._tile_is_stale(cartridge_id, rt)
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
                "receipt_hashes": [obs.receipt_hash for obs in rt.observations] if is_terminal else [],
                "raw_pii_stored": False,
                "biometrics_required": False,
                "certifies_zero_unknowns": False,
            }

    def get_verified_seams(self, cartridge_id: str) -> list[dict[str, Any]]:
        with self._lock:
            self._get_cartridge(cartridge_id)
            promoted = self.ledger.fetch_promoted_seams(cartridge_id)
            out: list[dict[str, Any]] = []
            for row in promoted:
                rt = self._tiles[(cartridge_id, row["tile_id"])]
                item = dict(row)
                item["stale_repair_risk"] = self._tile_is_stale(cartridge_id, rt)
                out.append(item)
            return out

    def get_summary_stats(self, cartridge_id: str) -> dict[str, Any]:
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
                "state_rubric_ambiguity_count": self._ambiguity_counter[cartridge_id],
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
        """Full blind board state for UI/API: zero in-audit labels, zero sealed hashes, zero ground truth."""
        with self._lock:
            cart = self._get_cartridge(cartridge_id)
            viewer_hash = self.ledger.hash_walker(viewer_walker_id) if viewer_walker_id else None
            cur_epoch = self._current_epoch[cartridge_id]
            used_quota = (
                self._epoch_obs_counts.get((cartridge_id, cur_epoch, viewer_hash), 0)
                if viewer_hash is not None
                else 0
            )
            tiles = [
                self.get_blind_tile_view(cartridge_id, t.tile_id, viewer_walker_id=viewer_walker_id)
                for t in cart.tiles
            ]
            scoreboard = [
                {"walker_hash": wh, "points": pts}
                for wh, pts in sorted(
                    self._walker_points[cartridge_id].items(),
                    key=lambda kv: (-kv[1], kv[0]),
                )
            ]
            return {
                "cartridge": cart.public_metadata(),
                "viewer_walker_hash": viewer_hash,
                "viewer_epoch_used": used_quota,
                "viewer_epoch_cap": self.config.max_obs_per_walker_per_epoch,
                "viewer_epoch_remaining": max(0, self.config.max_obs_per_walker_per_epoch - used_quota),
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
        """Return recent ledger entries with sealed labels, hashes, and byte lengths redacted."""
        with self._lock:
            all_entries = self.ledger.fetch_entries()
            sealed_by_seq: dict[int, bool] = {}
            for e in all_entries:
                rt = self._tiles.get((e.cartridge_id, e.tile_id))
                sealed_by_seq[e.seq] = True if rt is None else (rt.state not in TERMINAL_STATES)

            filtered = [e for e in all_entries if cartridge_id is None or e.cartridge_id == cartridge_id]
            tail = filtered[-max(1, min(limit, 200)) :]
            out: list[dict[str, Any]] = []
            for entry in reversed(tail):
                redact = sealed_by_seq.get(entry.seq, True)
                prev_sealed = sealed_by_seq.get(entry.seq - 1, False) if entry.seq > 1 else False
                out.append(entry.to_dict(redact_label=redact, redact_prev_hash=prev_sealed))
            return out

    def build_exports(self, cartridge_id: str) -> dict[str, Any]:
        with self._lock:
            cart = self._get_cartridge(cartridge_id)
            seams = self.get_verified_seams(cartridge_id)
            stats = self.get_summary_stats(cartridge_id)
            contested = [
                {"tile_id": t.tile_id, "ambiguity_hits": self._tiles[(cartridge_id, t.tile_id)].ambiguity_hits}
                for t in cart.tiles
                if self._tiles[(cartridge_id, t.tile_id)].state == STATE_BRINE_CONTESTED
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
