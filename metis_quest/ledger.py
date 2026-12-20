"""Append-only SQLite WAL Verified Ledger with SHA-256 hash chain.

Enforces database immutability triggers, salted non-biometric walker hashes,
per-entry blinding nonces, canonical RFC-8259 receipts under 400 bytes, and
fail-closed read-only verification.
"""

from __future__ import annotations

import hashlib
import re
import secrets
import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from metis_quest.json_guard import (
    StrictJSONError,
    canonical_json_bytes,
    strict_loads,
)

GENESIS_HASH = "0" * 64
MAX_RECEIPT_BYTES = 400
SCHEMA_VERSION = "metis_verified_ledger/v2"
BLIND_SEALED_VALUE = "[BLIND_SEALED]"
BLIND_SEALED_LABEL = "[BLIND_SEALED_UNTIL_CONSENSUS]"

TILE_ID_RE = re.compile(r"^[A-Z]{2,8}-[A-Z]{2,10}-[0-9]{3}$", re.ASCII)
CARTRIDGE_ID_RE = re.compile(r"^[a-z0-9_]{3,32}$", re.ASCII)
LABEL_RE = re.compile(r"^[a-z0-9_]{3,32}$", re.ASCII)
STATE_RE = re.compile(r"^[A-Z0-9_]{3,24}$", re.ASCII)
WALKER_HASH_RE = re.compile(r"^w_[0-9a-f]{12}$", re.ASCII)
NONCE_RE = re.compile(r"^[0-9a-f]{16}$", re.ASCII)

REQUIRED_TRIGGERS: dict[str, tuple[str, str]] = {
    "trg_ledger_meta_no_update": ("UPDATE", "ledger_meta"),
    "trg_ledger_meta_no_delete": ("DELETE", "ledger_meta"),
    "trg_ledger_entries_no_update": ("UPDATE", "ledger_entries"),
    "trg_ledger_entries_no_delete": ("DELETE", "ledger_entries"),
    "trg_promoted_seams_no_update": ("UPDATE", "promoted_seams"),
    "trg_promoted_seams_no_delete": ("DELETE", "promoted_seams"),
}


class LedgerError(ValueError):
    """Raised when a ledger invariant, validation, or integrity check fails."""


@dataclass(frozen=True)
class LedgerEntry:
    """Immutable record of a single hash-chained observation in the ledger.

    Attributes:
        seq: Contiguous 1-based sequence number.
        prev_hash: SHA-256 hex digest of the preceding entry (or genesis).
        entry_hash: SHA-256 hex digest of this entry's canonical preimage.
        cartridge_id: Built-in cartridge identifier.
        tile_id: Validated coarse public-asset tile identifier.
        walker_hash: Salted non-biometric pseudonymous walker hash.
        label: Submitted rubric label for the tile.
        resulting_state: Tile state produced by this observation.
        epoch: Monotonic integer epoch when the observation was recorded.
        nonce: 16-hex-character blinding nonce preventing hash-oracle leaks.
        receipt_json: Canonical RFC-8259 compact ASCII JSON receipt text.
        receipt_bytes_len: Byte length of ``receipt_json`` (< 400 bytes).
    """

    seq: int
    prev_hash: str
    entry_hash: str
    cartridge_id: str
    tile_id: str
    walker_hash: str
    label: str
    resulting_state: str
    epoch: int
    nonce: str
    receipt_json: str
    receipt_bytes_len: int

    def to_dict(
        self,
        *,
        redact_label: bool = False,
        redact_prev_hash: bool = False,
    ) -> dict[str, Any]:
        """Convert this entry into a public API dictionary with optional seal.

        Args:
            redact_label: When True, redact label, hashes, and byte length so
                sealed in-audit entries cannot leak via API responses.
            redact_prev_hash: When True, redact ``prev_hash`` even if this
                entry is terminal (protects an immediately preceding sealed
                entry).

        Returns:
            JSON-serializable dictionary representing the ledger entry.
        """
        sealed_prev = redact_label or redact_prev_hash
        return {
            "seq": self.seq,
            "prev_hash": BLIND_SEALED_VALUE if sealed_prev else self.prev_hash,
            "entry_hash": (
                BLIND_SEALED_VALUE if redact_label else self.entry_hash
            ),
            "cartridge_id": self.cartridge_id,
            "tile_id": self.tile_id,
            "walker_hash": self.walker_hash,
            "label": BLIND_SEALED_LABEL if redact_label else self.label,
            "resulting_state": self.resulting_state,
            "epoch": self.epoch,
            "receipt_bytes_len": (
                None if redact_label else self.receipt_bytes_len
            ),
            "receipt_under_400b": self.receipt_bytes_len < MAX_RECEIPT_BYTES,
            "blind_sealed": redact_label,
            "raw_pii_stored": False,
            "biometrics_required": False,
            "certifies_zero_unknowns": False,
        }


def validate_tile_id(tile_id: str) -> str:
    """Validate that a tile ID conforms to the coarse public-asset pattern.

    Args:
        tile_id: Candidate tile identifier such as ``ADA-CORNER-014``.

    Returns:
        The validated ``tile_id`` string unchanged.

    Raises:
        LedgerError: If ``tile_id`` is not a matching ASCII string.
    """
    if not isinstance(tile_id, str) or not TILE_ID_RE.fullmatch(tile_id):
        raise LedgerError(
            f"Invalid coarse public-asset tile_id {tile_id!r}; expected e.g. "
            "'ADA-CORNER-014'."
        )
    return tile_id


def hash_walker_id(raw_walker_id: str, salt: str) -> str:
    """Derive a salted opaque non-biometric walker hash from raw input.

    Args:
        raw_walker_id: Caller-supplied pseudonymous handle (1..64 printable
            ASCII characters; never stored in SQLite).
        salt: Non-empty printable ASCII ledger salt (1..128 characters).

    Returns:
        Salted walker hash formatted as ``w_<12 hex chars>``.

    Raises:
        LedgerError: If ``raw_walker_id`` or ``salt`` fails ASCII or length
            validation.
    """
    if not isinstance(raw_walker_id, str):
        raise LedgerError("walker_id must be an ASCII string.")
    cleaned = raw_walker_id.strip()
    if not cleaned or len(cleaned) > 64:
        raise LedgerError(
            "walker_id must be 1..64 printable ASCII characters."
        )
    if any(ord(ch) < 0x20 or ord(ch) >= 0x7F for ch in cleaned):
        raise LedgerError("walker_id must be printable ASCII.")
    if not isinstance(salt, str) or not salt or len(salt) > 128:
        raise LedgerError("Ledger salt must be a non-empty ASCII string.")
    if any(ord(ch) < 0x20 or ord(ch) >= 0x7F for ch in salt):
        raise LedgerError("Ledger salt must be printable ASCII.")
    preimage = f"metis-quest-walker-v1:{salt}:{cleaned}".encode("ascii")
    digest = hashlib.sha256(preimage).hexdigest()
    return f"w_{digest[:12]}"


def build_canonical_receipt(
    *,
    seq: int,
    prev_hash: str,
    cartridge_id: str,
    tile_id: str,
    walker_hash: str,
    label: str,
    resulting_state: str,
    epoch: int,
    nonce: str,
) -> tuple[str, bytes]:
    """Build and size-check a canonical blinded RFC-8259 receipt (< 400 B).

    Args:
        seq: 1-based sequence number.
        prev_hash: 64-hex-character hash of the prior entry (or genesis).
        cartridge_id: Validated cartridge identifier.
        tile_id: Validated coarse public-asset tile identifier.
        walker_hash: Validated ``w_<12 hex>`` walker hash.
        label: Validated rubric label identifier.
        resulting_state: Validated resulting tile state code.
        epoch: Positive integer epoch.
        nonce: 16-hex-character blinding nonce.

    Returns:
        Tuple of ``(entry_hash, receipt_bytes)`` where ``receipt_bytes`` is
        strictly under ``MAX_RECEIPT_BYTES`` bytes.

    Raises:
        LedgerError: If any field is invalid or the serialized receipt meets
            or exceeds ``MAX_RECEIPT_BYTES``.
    """
    if type(seq) is not int or seq < 1:
        raise LedgerError(f"Invalid seq: {seq!r}")
    if type(epoch) is not int or epoch < 1:
        raise LedgerError(f"Invalid epoch: {epoch!r}")
    if (
        not isinstance(prev_hash, str)
        or len(prev_hash) != 64
        or any(c not in "0123456789abcdef" for c in prev_hash)
    ):
        raise LedgerError(f"Invalid prev_hash: {prev_hash!r}")
    if (
        not isinstance(cartridge_id, str)
        or not CARTRIDGE_ID_RE.fullmatch(cartridge_id)
    ):
        raise LedgerError(f"Invalid cartridge_id: {cartridge_id!r}")
    validate_tile_id(tile_id)
    if (
        not isinstance(walker_hash, str)
        or not WALKER_HASH_RE.fullmatch(walker_hash)
    ):
        raise LedgerError(f"Invalid walker_hash: {walker_hash!r}")
    if not isinstance(label, str) or not LABEL_RE.fullmatch(label):
        raise LedgerError(f"Invalid label: {label!r}")
    if (
        not isinstance(resulting_state, str)
        or not STATE_RE.fullmatch(resulting_state)
    ):
        raise LedgerError(f"Invalid resulting_state: {resulting_state!r}")
    if not isinstance(nonce, str) or not NONCE_RE.fullmatch(nonce):
        raise LedgerError(f"Invalid 16-hex blinding nonce: {nonce!r}")

    preimage: dict[str, Any] = {
        "biometrics_required": False,
        "c": cartridge_id,
        "certifies_zero_unknowns": False,
        "e": epoch,
        "l": label,
        "n": nonce,
        "p": prev_hash,
        "q": seq,
        "raw_pii_stored": False,
        "s": resulting_state,
        "t": tile_id,
        "w": walker_hash,
    }
    entry_hash = hashlib.sha256(canonical_json_bytes(preimage)).hexdigest()
    receipt = dict(preimage)
    receipt["h"] = entry_hash
    receipt_bytes = canonical_json_bytes(receipt)
    if len(receipt_bytes) >= MAX_RECEIPT_BYTES:
        raise LedgerError(
            f"Canonical receipt length {len(receipt_bytes)} B violates "
            f"< {MAX_RECEIPT_BYTES} B cap."
        )
    return entry_hash, receipt_bytes


def verify_receipt_bytes(
    receipt_bytes: bytes | str,
    *,
    expected_prev_hash: str | None = None,
) -> dict[str, Any]:
    """Fail-closed verifier for a standalone canonical blinded receipt.

    Args:
        receipt_bytes: Raw JSON receipt bytes or UTF-8 string.
        expected_prev_hash: Optional required ``p`` hash link to enforce.

    Returns:
        Parsed receipt dictionary when all schema, flag, canonicalization,
        and SHA-256 digest checks succeed.

    Raises:
        LedgerError: If length, RFC-8259 parsing, keys, epistemic/privacy
            flags, hash chain link, or canonical encoding checks fail.
    """
    raw = (
        receipt_bytes.encode("utf-8")
        if isinstance(receipt_bytes, str)
        else receipt_bytes
    )
    if not isinstance(raw, bytes):
        raise LedgerError("Receipt must be bytes or str.")
    if len(raw) == 0 or len(raw) >= MAX_RECEIPT_BYTES:
        raise LedgerError(
            f"Receipt byte length {len(raw)} out of bounds "
            f"(1..{MAX_RECEIPT_BYTES - 1})."
        )
    try:
        parsed = strict_loads(raw)
    except StrictJSONError as exc:
        raise LedgerError(
            f"Receipt failed strict RFC-8259 parsing: {exc}"
        ) from exc
    if not isinstance(parsed, dict):
        raise LedgerError("Receipt root must be a JSON object.")

    expected_keys = {
        "biometrics_required",
        "c",
        "certifies_zero_unknowns",
        "e",
        "h",
        "l",
        "n",
        "p",
        "q",
        "raw_pii_stored",
        "s",
        "t",
        "w",
    }
    if set(parsed.keys()) != expected_keys:
        raise LedgerError(
            f"Receipt key mismatch: got {sorted(parsed.keys())}."
        )
    if parsed["raw_pii_stored"] is not False:
        raise LedgerError("Receipt must assert raw_pii_stored: false.")
    if parsed["biometrics_required"] is not False:
        raise LedgerError("Receipt must assert biometrics_required: false.")
    if parsed["certifies_zero_unknowns"] is not False:
        raise LedgerError(
            "Receipt must assert certifies_zero_unknowns: false."
        )
    if expected_prev_hash is not None and parsed["p"] != expected_prev_hash:
        raise LedgerError(
            f"Receipt prev_hash mismatch: {parsed['p']} != "
            f"{expected_prev_hash}."
        )

    recomputed_hash, canonical = build_canonical_receipt(
        seq=parsed["q"],
        prev_hash=parsed["p"],
        cartridge_id=parsed["c"],
        tile_id=parsed["t"],
        walker_hash=parsed["w"],
        label=parsed["l"],
        resulting_state=parsed["s"],
        epoch=parsed["e"],
        nonce=parsed["n"],
    )
    if parsed["h"] != recomputed_hash:
        raise LedgerError("Receipt SHA-256 hash verification failed.")
    if raw != canonical:
        raise LedgerError(
            "Receipt is not in canonical RFC-8259 compact form."
        )
    return parsed


def _trigger_sql_enforces_abort(
    sql: str | None, *, name: str, event: str, table: str
) -> bool:
    """Strictly verify unconditional BEFORE <event> RAISE(ABORT) trigger DDL.

    Args:
        sql: Raw SQL definition stored in ``sqlite_master``.
        name: Expected trigger name.
        event: Expected trigger event (``UPDATE`` or ``DELETE``).
        table: Target table protected by the trigger.

    Returns:
        True iff ``sql`` contains no SQL comments and full-matches an
        unconditional single-statement ``RAISE(ABORT, ...)`` trigger.
    """
    if not isinstance(sql, str) or not sql.strip():
        return False
    # Reject SQL comments anywhere in trigger DDL to block smuggled payloads.
    if "--" in sql or "/*" in sql or "*/" in sql:
        return False
    norm = " ".join(sql.split())
    pat = re.compile(
        rf"^CREATE TRIGGER {re.escape(name)} BEFORE {re.escape(event)} "
        rf"ON {re.escape(table)} "
        r"BEGIN SELECT RAISE\s*\(\s*ABORT\s*,\s*'[^']*'\s*\)\s*;\s*END\s*;?$",
        re.ASCII | re.IGNORECASE,
    )
    return pat.fullmatch(norm) is not None


class VerifiedLedger:
    """Append-only SQLite WAL ledger with triggers, nonces, and SHA-256 chain.

    Attributes:
        salt: Immutable ASCII salt persisted in ``ledger_meta``.
        db_path: Configured filesystem path or ``":memory:"``.
    """

    def __init__(
        self,
        db_path: str | Path = ":memory:",
        *,
        salt: str = "metis-quest-salt-v1",
    ) -> None:
        """Open or initialize an append-only SQLite Verified Ledger.

        Args:
            db_path: Path to SQLite database file or ``":memory:"``.
            salt: Initial pseudonymous walker hash salt (ignored if the
                database already recorded a salt in ``ledger_meta``).

        Raises:
            LedgerError: If WAL mode cannot be enabled or ``salt`` is invalid.
        """
        self._lock = threading.RLock()
        self._db_str = str(db_path)
        self._is_memory = self._db_str == ":memory:"
        if not self._is_memory:
            Path(self._db_str).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            self._db_str, check_same_thread=False, isolation_level=None
        )
        self._conn.row_factory = sqlite3.Row
        self._init_schema(salt)

    def _init_schema(self, salt: str) -> None:
        """Create append-only tables, immutability triggers, and metadata.

        Args:
            salt: Salt persisted on initial database creation.

        Raises:
            LedgerError: If WAL journal mode fails or ``salt`` is invalid.
        """
        with self._lock:
            self._conn.execute("PRAGMA foreign_keys = ON;")
            if not self._is_memory:
                mode_row = self._conn.execute(
                    "PRAGMA journal_mode = WAL;"
                ).fetchone()
                if not mode_row or str(mode_row[0]).lower() != "wal":
                    raise LedgerError(
                        f"Failed to enable SQLite WAL mode: got {mode_row!r}."
                    )
            self._conn.execute("PRAGMA synchronous = FULL;")

            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS ledger_meta (
                    meta_key TEXT PRIMARY KEY,
                    meta_value TEXT NOT NULL
                );

                CREATE TRIGGER IF NOT EXISTS trg_ledger_meta_no_update
                BEFORE UPDATE ON ledger_meta
                BEGIN
                    SELECT RAISE(
                        ABORT,
                        'ledger_meta is append-only: UPDATE forbidden'
                    );
                END;

                CREATE TRIGGER IF NOT EXISTS trg_ledger_meta_no_delete
                BEFORE DELETE ON ledger_meta
                BEGIN
                    SELECT RAISE(
                        ABORT,
                        'ledger_meta is append-only: DELETE forbidden'
                    );
                END;

                CREATE TABLE IF NOT EXISTS ledger_entries (
                    seq INTEGER PRIMARY KEY,
                    prev_hash TEXT NOT NULL,
                    entry_hash TEXT NOT NULL UNIQUE,
                    cartridge_id TEXT NOT NULL,
                    tile_id TEXT NOT NULL,
                    walker_hash TEXT NOT NULL,
                    label TEXT NOT NULL,
                    resulting_state TEXT NOT NULL,
                    epoch INTEGER NOT NULL CHECK (epoch >= 1),
                    nonce TEXT NOT NULL,
                    receipt_json TEXT NOT NULL,
                    receipt_bytes_len INTEGER NOT NULL
                        CHECK (
                            receipt_bytes_len > 0 AND receipt_bytes_len < 400
                        ),
                    raw_pii_stored INTEGER NOT NULL
                        CHECK (raw_pii_stored = 0),
                    biometrics_required INTEGER NOT NULL
                        CHECK (biometrics_required = 0),
                    certifies_zero_unknowns INTEGER NOT NULL
                        CHECK (certifies_zero_unknowns = 0)
                );

                CREATE INDEX IF NOT EXISTS idx_ledger_cart_tile
                ON ledger_entries (cartridge_id, tile_id, seq);

                CREATE TRIGGER IF NOT EXISTS trg_ledger_entries_no_update
                BEFORE UPDATE ON ledger_entries
                BEGIN
                    SELECT RAISE(
                        ABORT,
                        'ledger_entries is append-only: UPDATE forbidden'
                    );
                END;

                CREATE TRIGGER IF NOT EXISTS trg_ledger_entries_no_delete
                BEFORE DELETE ON ledger_entries
                BEGIN
                    SELECT RAISE(
                        ABORT,
                        'ledger_entries is append-only: DELETE forbidden'
                    );
                END;

                CREATE TABLE IF NOT EXISTS promoted_seams (
                    promo_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    cartridge_id TEXT NOT NULL,
                    tile_id TEXT NOT NULL,
                    verified_label TEXT NOT NULL,
                    verified_epoch INTEGER NOT NULL
                        CHECK (verified_epoch >= 1),
                    receipt_hash TEXT NOT NULL UNIQUE,
                    UNIQUE (cartridge_id, tile_id)
                );

                CREATE TRIGGER IF NOT EXISTS trg_promoted_seams_no_update
                BEFORE UPDATE ON promoted_seams
                BEGIN
                    SELECT RAISE(
                        ABORT,
            'promoted_seams is monotonic append-only: UPDATE forbidden'
                    );
                END;

                CREATE TRIGGER IF NOT EXISTS trg_promoted_seams_no_delete
                BEFORE DELETE ON promoted_seams
                BEGIN
                    SELECT RAISE(
                        ABORT,
            'promoted_seams is monotonic append-only: DELETE forbidden'
                    );
                END;
                """
            )

            existing = self._conn.execute(
                "SELECT meta_value FROM ledger_meta WHERE meta_key = 'salt';"
            ).fetchone()
            if existing is None:
                hash_walker_id("init_check", salt)
                self._conn.execute("BEGIN IMMEDIATE;")
                try:
                    self._conn.execute(
                        "INSERT INTO ledger_meta (meta_key, meta_value) "
                        "VALUES ('schema_version', ?);",
                        (SCHEMA_VERSION,),
                    )
                    self._conn.execute(
                        "INSERT INTO ledger_meta (meta_key, meta_value) "
                        "VALUES ('salt', ?);",
                        (salt,),
                    )
                    self._conn.execute("COMMIT;")
                except Exception:
                    self._conn.execute("ROLLBACK;")
                    raise
                self._salt = salt
            else:
                self._salt = str(existing["meta_value"])

    @property
    def salt(self) -> str:
        """Return the immutable ASCII salt stored in ``ledger_meta``."""
        return self._salt

    @property
    def db_path(self) -> str:
        """Return the configured SQLite database path or ``':memory:'``."""
        return self._db_str

    def close(self) -> None:
        """Close the underlying SQLite connection under the ledger lock."""
        with self._lock:
            self._conn.close()

    def hash_walker(self, raw_walker_id: str) -> str:
        """Derive a salted non-biometric walker hash using this ledger's salt.

        Args:
            raw_walker_id: Printable ASCII walker handle.

        Returns:
            Salted walker hash ``w_<12 hex>``.

        Raises:
            LedgerError: If ``raw_walker_id`` is invalid.
        """
        return hash_walker_id(raw_walker_id, self._salt)

    def append_observation(
        self,
        *,
        cartridge_id: str,
        tile_id: str,
        walker_hash: str,
        label: str,
        resulting_state: str,
        epoch: int,
        promote_seam: bool = False,
        blinding_nonce: str | None = None,
    ) -> LedgerEntry:
        """Atomically append a blinded receipt and optionally promote a seam.

        Args:
            cartridge_id: Built-in cartridge identifier.
            tile_id: Validated coarse public-asset tile identifier.
            walker_hash: Salted pseudonymous walker hash.
            label: Validated rubric label.
            resulting_state: Resulting tile state code.
            epoch: Monotonic integer epoch (>= 1).
            promote_seam: When True, also inserts a monotonic row in
                ``promoted_seams`` within the same transaction.
            blinding_nonce: Optional 16-hex deterministic nonce (auto-generated
                with ``secrets.token_hex(8)`` when omitted).

        Returns:
            Committed ``LedgerEntry`` record.

        Raises:
            LedgerError: If receipt fields fail validation or
                ``promote_seam`` is requested without ``VERIFIED_SEAM``.
        """
        nonce = (
            secrets.token_hex(8) if blinding_nonce is None else blinding_nonce
        )
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                head = self._conn.execute(
                    "SELECT seq, entry_hash FROM ledger_entries "
                    "ORDER BY seq DESC LIMIT 1;"
                ).fetchone()
                next_seq = 1 if head is None else int(head["seq"]) + 1
                prev_hash = (
                    GENESIS_HASH if head is None else str(head["entry_hash"])
                )

                entry_hash, receipt_bytes = build_canonical_receipt(
                    seq=next_seq,
                    prev_hash=prev_hash,
                    cartridge_id=cartridge_id,
                    tile_id=tile_id,
                    walker_hash=walker_hash,
                    label=label,
                    resulting_state=resulting_state,
                    epoch=epoch,
                    nonce=nonce,
                )
                receipt_text = receipt_bytes.decode("ascii")
                self._conn.execute(
                    """
                    INSERT INTO ledger_entries (
                        seq, prev_hash, entry_hash, cartridge_id, tile_id,
                        walker_hash, label, resulting_state, epoch, nonce,
                        receipt_json, receipt_bytes_len, raw_pii_stored,
                        biometrics_required, certifies_zero_unknowns
                    ) VALUES (
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0
                    );
                    """,
                    (
                        next_seq,
                        prev_hash,
                        entry_hash,
                        cartridge_id,
                        tile_id,
                        walker_hash,
                        label,
                        resulting_state,
                        epoch,
                        nonce,
                        receipt_text,
                        len(receipt_bytes),
                    ),
                )
                if promote_seam:
                    if resulting_state != "VERIFIED_SEAM":
                        raise LedgerError(
                            "promote_seam requires "
                            "resulting_state == 'VERIFIED_SEAM'."
                        )
                    self._conn.execute(
                        """
                        INSERT INTO promoted_seams (
                            cartridge_id, tile_id, verified_label,
                            verified_epoch, receipt_hash
                        ) VALUES (?, ?, ?, ?, ?);
                        """,
                        (cartridge_id, tile_id, label, epoch, entry_hash),
                    )
                self._conn.execute("COMMIT;")
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

            return LedgerEntry(
                seq=next_seq,
                prev_hash=prev_hash,
                entry_hash=entry_hash,
                cartridge_id=cartridge_id,
                tile_id=tile_id,
                walker_hash=walker_hash,
                label=label,
                resulting_state=resulting_state,
                epoch=epoch,
                nonce=nonce,
                receipt_json=receipt_text,
                receipt_bytes_len=len(receipt_bytes),
            )

    def fetch_entries(
        self, cartridge_id: str | None = None
    ) -> list[LedgerEntry]:
        """Fetch ordered ledger entries, optionally filtered by cartridge.

        Args:
            cartridge_id: Optional cartridge ID filter. Returns all entries
                when omitted.

        Returns:
            List of ``LedgerEntry`` instances ordered by ascending ``seq``.
        """
        with self._lock:
            if cartridge_id is None:
                rows = self._conn.execute(
                    "SELECT * FROM ledger_entries ORDER BY seq ASC;"
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM ledger_entries WHERE cartridge_id = ? "
                    "ORDER BY seq ASC;",
                    (cartridge_id,),
                ).fetchall()
            return [
                LedgerEntry(
                    seq=int(r["seq"]),
                    prev_hash=str(r["prev_hash"]),
                    entry_hash=str(r["entry_hash"]),
                    cartridge_id=str(r["cartridge_id"]),
                    tile_id=str(r["tile_id"]),
                    walker_hash=str(r["walker_hash"]),
                    label=str(r["label"]),
                    resulting_state=str(r["resulting_state"]),
                    epoch=int(r["epoch"]),
                    nonce=str(r["nonce"]),
                    receipt_json=str(r["receipt_json"]),
                    receipt_bytes_len=int(r["receipt_bytes_len"]),
                )
                for r in rows
            ]

    def fetch_promoted_seams(
        self, cartridge_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Fetch promoted verified seams ordered by ``promo_id``.

        Args:
            cartridge_id: Optional cartridge ID filter. Returns all promoted
                seams when omitted.

        Returns:
            List of promoted seam dictionaries.
        """
        with self._lock:
            if cartridge_id is None:
                rows = self._conn.execute(
                    "SELECT * FROM promoted_seams ORDER BY promo_id ASC;"
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM promoted_seams WHERE cartridge_id = ? "
                    "ORDER BY promo_id ASC;",
                    (cartridge_id,),
                ).fetchall()
            return [
                {
                    "promo_id": int(r["promo_id"]),
                    "cartridge_id": str(r["cartridge_id"]),
                    "tile_id": str(r["tile_id"]),
                    "verified_label": str(r["verified_label"]),
                    "verified_epoch": int(r["verified_epoch"]),
                    "receipt_hash": str(r["receipt_hash"]),
                }
                for r in rows
            ]

    def head_hash(self) -> str:
        """Return the latest ``entry_hash`` or ``GENESIS_HASH`` if empty."""
        with self._lock:
            row = self._conn.execute(
                "SELECT entry_hash FROM ledger_entries "
                "ORDER BY seq DESC LIMIT 1;"
            ).fetchone()
            return GENESIS_HASH if row is None else str(row["entry_hash"])

    def head_entry_meta(self) -> tuple[str, str, str] | None:
        """Return ``(cartridge_id, tile_id, entry_hash)`` of the head entry.

        Returns:
            3-tuple for the newest entry, or ``None`` if the ledger is empty.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT cartridge_id, tile_id, entry_hash FROM ledger_entries "
                "ORDER BY seq DESC LIMIT 1;"
            ).fetchone()
            if row is None:
                return None
            return (
                str(row["cartridge_id"]),
                str(row["tile_id"]),
                str(row["entry_hash"]),
            )

    def verify_chain(self) -> dict[str, Any]:
        """Verify triggers, WAL mode, hash chain, receipt caps, monotonicity.

        Returns:
            Verification report dictionary with ``ok`` status and any
            detected integrity ``errors``.
        """
        with self._lock:
            return _verify_sqlite_connection(
                self._conn, is_memory=self._is_memory
            )


def _verify_sqlite_connection(
    conn: sqlite3.Connection, *, is_memory: bool
) -> dict[str, Any]:
    """Run read-only verification checks against an open SQLite connection.

    Args:
        conn: Open SQLite connection with ``sqlite3.Row`` row factory.
        is_memory: True for in-memory ledgers (skips WAL mode requirement).

    Returns:
        Structured verification report dictionary.
    """
    errors: list[str] = []
    mode_row = conn.execute("PRAGMA journal_mode;").fetchone()
    journal_mode = str(mode_row[0]).lower() if mode_row else "unknown"
    if not is_memory and journal_mode != "wal":
        errors.append(
            f"Expected WAL journal_mode for file DB, got {journal_mode!r}."
        )

    table_rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table';"
    ).fetchall()
    found_tables = {str(r[0]) for r in table_rows}
    required_tables = {"ledger_meta", "ledger_entries", "promoted_seams"}
    missing_tables = sorted(required_tables - found_tables)
    if missing_tables:
        errors.append(f"Missing required ledger tables: {missing_tables}.")
        return {
            "ok": False,
            "schema_version": SCHEMA_VERSION,
            "journal_mode": journal_mode,
            "immutability_triggers_present": False,
            "total_entries": 0,
            "promoted_seam_count": 0,
            "head_hash": GENESIS_HASH,
            "max_receipt_bytes": 0,
            "receipt_byte_cap": MAX_RECEIPT_BYTES,
            "r_to_w_violations": 0,
            "raw_pii_stored": False,
            "biometrics_required": False,
            "certifies_zero_unknowns": False,
            "errors": errors,
        }

    trig_rows = conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE type = 'trigger';"
    ).fetchall()
    found_triggers = {
        str(r[0]): (str(r[1]) if r[1] is not None else "") for r in trig_rows
    }
    bad_triggers: list[str] = []
    for tname, (event, table) in sorted(REQUIRED_TRIGGERS.items()):
        if tname not in found_triggers:
            bad_triggers.append(f"{tname}(missing)")
        elif not _trigger_sql_enforces_abort(
            found_triggers[tname], name=tname, event=event, table=table
        ):
            bad_triggers.append(f"{tname}(invalid_body)")
    if bad_triggers:
        errors.append(
            f"Invalid or missing immutability triggers: {bad_triggers}."
        )

    rows = conn.execute(
        "SELECT * FROM ledger_entries ORDER BY seq ASC;"
    ).fetchall()
    expected_seq = 1
    expected_prev = GENESIS_HASH
    max_receipt_bytes = 0
    entries_by_hash: dict[str, sqlite3.Row] = {}
    verified_seam_records: dict[tuple[str, str], tuple[str, str, int]] = {}
    r_to_w_violations = 0

    for r in rows:
        seq = int(r["seq"])
        if seq != expected_seq:
            errors.append(
                f"Non-contiguous seq {seq} (expected {expected_seq})."
            )
        expected_seq = seq + 1

        raw_receipt = str(r["receipt_json"]).encode("utf-8")
        max_receipt_bytes = max(max_receipt_bytes, len(raw_receipt))
        if int(r["receipt_bytes_len"]) != len(raw_receipt):
            errors.append(f"seq {seq}: receipt_bytes_len column mismatch.")
        if (
            int(r["raw_pii_stored"]) != 0
            or int(r["biometrics_required"]) != 0
            or int(r["certifies_zero_unknowns"]) != 0
        ):
            errors.append(
                f"seq {seq}: privacy/epistemic flag column tampered."
            )

        try:
            parsed = verify_receipt_bytes(
                raw_receipt, expected_prev_hash=expected_prev
            )
        except LedgerError as exc:
            errors.append(f"seq {seq}: {exc}")
            expected_prev = str(r["entry_hash"])
            continue

        col_checks = [
            ("seq", seq, parsed["q"]),
            ("prev_hash", str(r["prev_hash"]), parsed["p"]),
            ("entry_hash", str(r["entry_hash"]), parsed["h"]),
            ("cartridge_id", str(r["cartridge_id"]), parsed["c"]),
            ("tile_id", str(r["tile_id"]), parsed["t"]),
            ("walker_hash", str(r["walker_hash"]), parsed["w"]),
            ("label", str(r["label"]), parsed["l"]),
            ("resulting_state", str(r["resulting_state"]), parsed["s"]),
            ("epoch", int(r["epoch"]), parsed["e"]),
            ("nonce", str(r["nonce"]), parsed["n"]),
        ]
        for col_name, col_val, rec_val in col_checks:
            if col_val != rec_val:
                errors.append(
                    f"seq {seq}: column {col_name} does not match receipt."
                )

        entries_by_hash[str(r["entry_hash"])] = r
        key = (str(r["cartridge_id"]), str(r["tile_id"]))
        st = str(r["resulting_state"])
        if key in verified_seam_records:
            # Any subsequent entry on a finalized VERIFIED_SEAM tile violates
            # strict monotonic promotion (r_to_w == 0).
            r_to_w_violations += 1
            errors.append(
                f"seq {seq}: monotonic r_to_w regression or overwrite on "
                f"finalized seam {key}."
            )
        elif st == "VERIFIED_SEAM":
            verified_seam_records[key] = (
                str(r["entry_hash"]),
                str(r["label"]),
                int(r["epoch"]),
            )

        expected_prev = str(r["entry_hash"])

    promo_rows = conn.execute(
        "SELECT * FROM promoted_seams ORDER BY promo_id ASC;"
    ).fetchall()
    promoted_by_key: dict[tuple[str, str], sqlite3.Row] = {}
    for pr in promo_rows:
        rh = str(pr["receipt_hash"])
        key = (str(pr["cartridge_id"]), str(pr["tile_id"]))
        promoted_by_key[key] = pr
        if rh not in entries_by_hash:
            errors.append(
                f"promoted_seams promo_id={pr['promo_id']}: orphan "
                f"receipt_hash {rh}."
            )
            continue
        er = entries_by_hash[rh]
        if (
            str(er["resulting_state"]) != "VERIFIED_SEAM"
            or str(er["cartridge_id"]) != str(pr["cartridge_id"])
            or str(er["tile_id"]) != str(pr["tile_id"])
            or str(er["label"]) != str(pr["verified_label"])
            or int(er["epoch"]) != int(pr["verified_epoch"])
        ):
            errors.append(
                f"promoted_seams promo_id={pr['promo_id']}: mismatch with "
                "ledger entry (incl. epoch)."
            )

    # Reverse check: every VERIFIED_SEAM must exist in promoted_seams.
    for key, (exp_hash, exp_label, exp_epoch) in sorted(
        verified_seam_records.items()
    ):
        pr = promoted_by_key.get(key)
        if pr is None:
            errors.append(
                f"Missing promoted_seams row for VERIFIED_SEAM tile {key}."
            )
        elif (
            str(pr["receipt_hash"]) != exp_hash
            or str(pr["verified_label"]) != exp_label
            or int(pr["verified_epoch"]) != exp_epoch
        ):
            errors.append(
                f"promoted_seams row for {key} diverges from VERIFIED_SEAM "
                "ledger entry."
            )

    return {
        "ok": len(errors) == 0,
        "schema_version": SCHEMA_VERSION,
        "journal_mode": journal_mode,
        "immutability_triggers_present": len(bad_triggers) == 0,
        "total_entries": len(rows),
        "promoted_seam_count": len(promo_rows),
        "head_hash": expected_prev,
        "max_receipt_bytes": max_receipt_bytes,
        "receipt_byte_cap": MAX_RECEIPT_BYTES,
        "r_to_w_violations": r_to_w_violations,
        "raw_pii_stored": False,
        "biometrics_required": False,
        "certifies_zero_unknowns": False,
        "errors": errors,
    }


def verify_ledger_file(db_path: str | Path) -> dict[str, Any]:
    """Open an on-disk SQLite ledger read-only and verify it fail-closed.

    Avoids executing any DDL or trigger recreation so tampered triggers are
    detected faithfully.

    Args:
        db_path: Path to an existing SQLite Verified Ledger database file.

    Returns:
        Verification report dictionary with ``ok`` boolean and ``errors`` list.
    """
    p = Path(db_path).resolve()
    if not p.is_file():
        return {
            "ok": False,
            "schema_version": SCHEMA_VERSION,
            "journal_mode": "missing",
            "immutability_triggers_present": False,
            "total_entries": 0,
            "promoted_seam_count": 0,
            "head_hash": GENESIS_HASH,
            "max_receipt_bytes": 0,
            "receipt_byte_cap": MAX_RECEIPT_BYTES,
            "r_to_w_violations": 0,
            "raw_pii_stored": False,
            "biometrics_required": False,
            "certifies_zero_unknowns": False,
            "errors": [f"Database file not found: {p.name}"],
        }
    uri = f"file:{p.as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        return _verify_sqlite_connection(conn, is_memory=False)
    finally:
        conn.close()
