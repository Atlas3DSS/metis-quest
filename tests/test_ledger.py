"""Tests for JSON guard, SQLite WAL triggers, tamper checks, and receipts."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from metis_quest.json_guard import (
    MAX_JSON_DEPTH,
    StrictJSONError,
    strict_loads,
)
from metis_quest.ledger import (
    GENESIS_HASH,
    MAX_RECEIPT_BYTES,
    LedgerError,
    VerifiedLedger,
    build_canonical_receipt,
    hash_walker_id,
    verify_ledger_file,
    verify_receipt_bytes,
)


class TestLedgerAndJsonGuard(unittest.TestCase):
    """Verify strict JSON parsing, SQLite immutability, and chain checks."""

    def test_json_guard_depth_64_cap_dup_keys_nonfinite_and_nul(self) -> None:
        """Strict JSON rejects depth >64, dup keys, non-finite, and NUL."""
        ok_depth = "[" * MAX_JSON_DEPTH + "1" + "]" * MAX_JSON_DEPTH
        self.assertIsInstance(strict_loads(ok_depth), list)

        too_deep = (
            "[" * (MAX_JSON_DEPTH + 1) + "1" + "]" * (MAX_JSON_DEPTH + 1)
        )
        with self.assertRaises(StrictJSONError):
            strict_loads(too_deep)

        for bad in (
            '{"a":1,"a":2}',
            '{"x":NaN}',
            '{"x":Infinity}',
            '{"x":-Infinity}',
            '{"x":1e309}',
            '{"x":"bad\\u0000str"}',
            '{"x":"lone\\ud800surrogate"}',
            b'{"x":"raw\x00nul"}',
        ):
            with self.assertRaises(
                StrictJSONError, msg=f"Failed to reject {bad!r}"
            ):
                strict_loads(bad)

    def test_sqlite_wal_and_immutability_triggers_block_update_and_delete(
        self,
    ) -> None:
        """WAL mode and immutability triggers abort UPDATE and DELETE."""
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "ledger.sqlite3"
            ledger = VerifiedLedger(db, salt="test-salt-wal")
            try:
                wh = ledger.hash_walker("alice_local")
                ledger.append_observation(
                    cartridge_id="ada_sidewalk_curb_v1",
                    tile_id="ADA-CORNER-001",
                    walker_hash=wh,
                    label="missing_curb_ramp",
                    resulting_state="VERIFIED_SEAM",
                    epoch=1,
                    promote_seam=True,
                )
                rep = ledger.verify_chain()
                self.assertTrue(rep["ok"])
                self.assertEqual(rep["journal_mode"], "wal")
                self.assertTrue(rep["immutability_triggers_present"])
                self.assertEqual(rep["total_entries"], 1)
                self.assertEqual(rep["promoted_seam_count"], 1)

                conn = sqlite3.connect(str(db))
                try:
                    stmts = (
                        "UPDATE ledger_entries SET label = 'pass_compliant' "
                        "WHERE seq = 1;",
                        "DELETE FROM ledger_entries WHERE seq = 1;",
                        "UPDATE ledger_meta SET meta_value = 'evil' "
                        "WHERE meta_key = 'salt';",
                        "DELETE FROM ledger_meta WHERE meta_key = 'salt';",
                        "UPDATE promoted_seams SET verified_label = "
                        "'pass_compliant' WHERE promo_id = 1;",
                        "DELETE FROM promoted_seams WHERE promo_id = 1;",
                    )
                    for stmt in stmts:
                        with self.assertRaises(
                            sqlite3.IntegrityError,
                            msg=f"Trigger failed on: {stmt}",
                        ):
                            conn.execute(stmt)
                finally:
                    conn.close()
            finally:
                ledger.close()

    def test_tamper_detection_catches_dropped_trigger_and_row_modification(
        self,
    ) -> None:
        """Verifier catches dropped triggers and mutated row columns."""
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "tamper.sqlite3"
            ledger = VerifiedLedger(db, salt="test-salt-tamper")
            wh1 = ledger.hash_walker("w1")
            wh2 = ledger.hash_walker("w2")
            ledger.append_observation(
                cartridge_id="ada_sidewalk_curb_v1",
                tile_id="ADA-CORNER-001",
                walker_hash=wh1,
                label="missing_curb_ramp",
                resulting_state="IN_AUDIT",
                epoch=1,
            )
            ledger.append_observation(
                cartridge_id="ada_sidewalk_curb_v1",
                tile_id="ADA-CORNER-001",
                walker_hash=wh2,
                label="missing_curb_ramp",
                resulting_state="VERIFIED_SEAM",
                epoch=1,
                promote_seam=True,
            )
            ledger.close()

            # Simulate out-of-band attacker dropping trigger and mutating row.
            raw_conn = sqlite3.connect(str(db))
            try:
                raw_conn.execute("DROP TRIGGER trg_ledger_entries_no_update;")
                raw_conn.execute(
                    "UPDATE ledger_entries SET label = 'pass_compliant' "
                    "WHERE seq = 1;"
                )
                raw_conn.commit()
            finally:
                raw_conn.close()

            # Read-only verifier detects both missing trigger and row tamper.
            ro_rep = verify_ledger_file(db)
            self.assertFalse(ro_rep["ok"])
            self.assertFalse(ro_rep["immutability_triggers_present"])
            self.assertTrue(
                any("immutability triggers" in e for e in ro_rep["errors"])
            )
            self.assertTrue(
                any(
                    "column label does not match receipt" in e
                    for e in ro_rep["errors"]
                )
            )

            # Re-opening recreates trigger, yet hash chain still fails closed.
            reopened = VerifiedLedger(db, salt="test-salt-tamper")
            try:
                rep = reopened.verify_chain()
                self.assertFalse(rep["ok"])
                self.assertTrue(
                    any(
                        "column label does not match receipt" in e
                        for e in rep["errors"]
                    )
                )
            finally:
                reopened.close()

    def test_receipt_under_400b_zero_pii_and_coarse_tile_id_enforcement(
        self,
    ) -> None:
        """Receipts remain <400 B, strip PII, and enforce coarse tile IDs."""
        wh = hash_walker_id("resident_pseudonym_42", "salt-abc")
        self.assertTrue(wh.startswith("w_"))
        self.assertNotIn("resident_pseudonym_42", wh)

        h, raw = build_canonical_receipt(
            seq=999999,
            prev_hash=GENESIS_HASH,
            cartridge_id="ada_sidewalk_curb_v1",
            tile_id="ADA-CORNER-014",
            walker_hash=wh,
            label="obstruction_width_lt_36in",
            resulting_state="VERIFIED_COMPLIANT",
            epoch=99999,
            nonce="0123456789abcdef",
        )
        self.assertLess(len(raw), MAX_RECEIPT_BYTES)
        parsed = verify_receipt_bytes(raw, expected_prev_hash=GENESIS_HASH)
        self.assertEqual(parsed["h"], h)
        self.assertEqual(parsed["n"], "0123456789abcdef")
        self.assertIs(parsed["raw_pii_stored"], False)
        self.assertIs(parsed["biometrics_required"], False)
        self.assertIs(parsed["certifies_zero_unknowns"], False)

        # Reject tampered receipt bytes
        tampered = raw.replace(b"ADA-CORNER-014", b"ADA-CORNER-015")
        with self.assertRaises(LedgerError):
            verify_receipt_bytes(tampered, expected_prev_hash=GENESIS_HASH)

        # Reject street addresses, GPS coordinates, or emails as tile_id
        bad_tiles = (
            "123 Main St",
            "36.120,-115.170",
            "user" + chr(64) + "local.invalid",
            "ada-corner-001",
        )
        for bad_tile in bad_tiles:
            with self.assertRaises(LedgerError):
                build_canonical_receipt(
                    seq=1,
                    prev_hash=GENESIS_HASH,
                    cartridge_id="ada_sidewalk_curb_v1",
                    tile_id=bad_tile,
                    walker_hash=wh,
                    label="missing_curb_ramp",
                    resulting_state="IN_AUDIT",
                    epoch=1,
                    nonce="0123456789abcdef",
                )

    def test_blinding_nonce_blocks_5_label_sha256_bruteforce_oracle(
        self,
    ) -> None:
        """Per-entry 64-bit nonce blocks brute-force label guessing."""
        ledger = VerifiedLedger(":memory:", salt="nonce-oracle-salt")
        try:
            wh = ledger.hash_walker("walker_a")
            entry = ledger.append_observation(
                cartridge_id="ada_sidewalk_curb_v1",
                tile_id="ADA-CORNER-001",
                walker_hash=wh,
                label="missing_curb_ramp",
                resulting_state="IN_AUDIT",
                epoch=1,
            )
            guessed_nonce = "0000000000000000"
            self.assertNotEqual(entry.nonce, guessed_nonce)
            candidate_labels = (
                "pass_compliant",
                "missing_curb_ramp",
                "vertical_lip_gt_1in",
                "obstruction_width_lt_36in",
                "broken_audio_signal",
            )
            matches = []
            for cand in candidate_labels:
                cand_hash, _ = build_canonical_receipt(
                    seq=entry.seq,
                    prev_hash=entry.prev_hash,
                    cartridge_id=entry.cartridge_id,
                    tile_id=entry.tile_id,
                    walker_hash=entry.walker_hash,
                    label=cand,
                    resulting_state=entry.resulting_state,
                    epoch=entry.epoch,
                    nonce=guessed_nonce,
                )
                if cand_hash == entry.entry_hash:
                    matches.append(cand)
            self.assertEqual(matches, [])
        finally:
            ledger.close()

    def test_verify_ledger_catches_seam_epoch_trigger_and_dup_tamper(
        self,
    ) -> None:
        """Verifier catches deleted seams, epoch tamper, stubs, duplicates."""
        # (a) Reverse check: deleted promoted_seams row must fail verification.
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "del_promo.sqlite3"
            ledger = VerifiedLedger(db, salt="mod1-a")
            wh1, wh2 = ledger.hash_walker("w1"), ledger.hash_walker("w2")
            ledger.append_observation(
                cartridge_id="ada_sidewalk_curb_v1",
                tile_id="ADA-CORNER-001",
                walker_hash=wh1,
                label="missing_curb_ramp",
                resulting_state="IN_AUDIT",
                epoch=1,
            )
            ledger.append_observation(
                cartridge_id="ada_sidewalk_curb_v1",
                tile_id="ADA-CORNER-001",
                walker_hash=wh2,
                label="missing_curb_ramp",
                resulting_state="VERIFIED_SEAM",
                epoch=1,
                promote_seam=True,
            )
            ledger.close()

            conn = sqlite3.connect(str(db))
            try:
                conn.execute("DROP TRIGGER trg_promoted_seams_no_delete;")
                conn.execute(
                    "DELETE FROM promoted_seams "
                    "WHERE tile_id = 'ADA-CORNER-001';"
                )
                conn.execute(
                    "CREATE TRIGGER trg_promoted_seams_no_delete "
                    "BEFORE DELETE ON promoted_seams "
                    "BEGIN SELECT RAISE(ABORT, 'blocked'); END;"
                )
                conn.commit()
            finally:
                conn.close()

            rep = verify_ledger_file(db)
            self.assertFalse(rep["ok"])
            self.assertTrue(
                any("Missing promoted_seams row" in e for e in rep["errors"])
            )

        # (b) Epoch tamper on promoted_seams must fail verification.
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "epoch_tamper.sqlite3"
            ledger = VerifiedLedger(db, salt="mod1-b")
            wh1 = ledger.hash_walker("w1")
            ledger.append_observation(
                cartridge_id="ada_sidewalk_curb_v1",
                tile_id="ADA-CORNER-001",
                walker_hash=wh1,
                label="missing_curb_ramp",
                resulting_state="VERIFIED_SEAM",
                epoch=1,
                promote_seam=True,
            )
            ledger.close()

            conn = sqlite3.connect(str(db))
            try:
                conn.execute("DROP TRIGGER trg_promoted_seams_no_update;")
                conn.execute(
                    "UPDATE promoted_seams SET verified_epoch = 999 "
                    "WHERE tile_id = 'ADA-CORNER-001';"
                )
                conn.execute(
                    "CREATE TRIGGER trg_promoted_seams_no_update "
                    "BEFORE UPDATE ON promoted_seams "
                    "BEGIN SELECT RAISE(ABORT, 'blocked'); END;"
                )
                conn.commit()
            finally:
                conn.close()

            rep = verify_ledger_file(db)
            self.assertFalse(rep["ok"])
            self.assertTrue(
                any(
                    "mismatch with ledger entry (incl. epoch)" in e
                    for e in rep["errors"]
                )
            )

        # (c) Stubbed trigger body must fail trigger verification.
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "stub_trig.sqlite3"
            ledger = VerifiedLedger(db, salt="mod1-c")
            ledger.close()

            conn = sqlite3.connect(str(db))
            try:
                conn.execute("DROP TRIGGER trg_ledger_entries_no_update;")
                conn.execute(
                    "CREATE TRIGGER trg_ledger_entries_no_update "
                    "BEFORE UPDATE ON ledger_entries "
                    "BEGIN SELECT 1; END;"
                )
                conn.commit()
            finally:
                conn.close()

            rep = verify_ledger_file(db)
            self.assertFalse(rep["ok"])
            self.assertFalse(rep["immutability_triggers_present"])
            self.assertTrue(
                any(
                    "trg_ledger_entries_no_update(invalid_body)" in e
                    for e in rep["errors"]
                )
            )

        # (d) Second VERIFIED_SEAM overwrite increments r_to_w_violations.
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "dup_seam.sqlite3"
            ledger = VerifiedLedger(db, salt="mod1-d")
            wh1, wh2 = ledger.hash_walker("w1"), ledger.hash_walker("w2")
            ledger.append_observation(
                cartridge_id="ada_sidewalk_curb_v1",
                tile_id="ADA-CORNER-001",
                walker_hash=wh1,
                label="missing_curb_ramp",
                resulting_state="VERIFIED_SEAM",
                epoch=1,
                promote_seam=True,
            )
            ledger.append_observation(
                cartridge_id="ada_sidewalk_curb_v1",
                tile_id="ADA-CORNER-001",
                walker_hash=wh2,
                label="broken_audio_signal",
                resulting_state="VERIFIED_SEAM",
                epoch=1,
                promote_seam=False,
            )
            ledger.close()

            rep = verify_ledger_file(db)
            self.assertFalse(rep["ok"])
            self.assertGreaterEqual(rep["r_to_w_violations"], 1)

    def test_verify_ledger_rejects_noop_trigger_sql_bypasses(self) -> None:
        """MOD-B regression: SQL trigger bypass patterns all fail closed."""
        bypass_triggers = [
            (
                "where_false",
                "CREATE TRIGGER trg_ledger_entries_no_update "
                "BEFORE UPDATE ON ledger_entries "
                "BEGIN SELECT RAISE(ABORT, 'x') WHERE 1=0; END;",
            ),
            (
                "string_literal",
                "CREATE TRIGGER trg_ledger_entries_no_update "
                "BEFORE UPDATE ON ledger_entries "
                "BEGIN SELECT 'SELECT RAISE(ABORT, 1)'; END;",
            ),
            (
                "block_comment",
                "CREATE TRIGGER trg_ledger_entries_no_update "
                "BEFORE UPDATE ON ledger_entries "
                "BEGIN /* SELECT RAISE(ABORT, 'x') */ SELECT 1; END;",
            ),
            (
                "line_comment",
                "CREATE TRIGGER trg_ledger_entries_no_update "
                "BEFORE UPDATE ON ledger_entries "
                "BEGIN SELECT 1; -- SELECT RAISE(ABORT, 'x')\nEND;",
            ),
            (
                "when_false",
                "CREATE TRIGGER trg_ledger_entries_no_update "
                "BEFORE UPDATE ON ledger_entries WHEN 1=0 "
                "BEGIN SELECT RAISE(ABORT, 'x'); END;",
            ),
            (
                "column_scoped",
                "CREATE TRIGGER trg_ledger_entries_no_update "
                "BEFORE UPDATE OF label ON ledger_entries "
                "BEGIN SELECT RAISE(ABORT, 'x'); END;",
            ),
        ]
        for case_name, trigger_ddl in bypass_triggers:
            with (
                self.subTest(bypass=case_name),
                tempfile.TemporaryDirectory() as td,
            ):
                db = Path(td) / f"bypass_{case_name}.sqlite3"
                ledger = VerifiedLedger(db, salt=f"mod-b-{case_name}")
                ledger.close()

                conn = sqlite3.connect(str(db))
                try:
                    conn.execute("DROP TRIGGER trg_ledger_entries_no_update;")
                    conn.execute(trigger_ddl)
                    conn.commit()
                finally:
                    conn.close()

                rep = verify_ledger_file(db)
                self.assertFalse(
                    rep["ok"], f"Failed to reject trigger bypass: {case_name}"
                )
                self.assertFalse(rep["immutability_triggers_present"])
                self.assertTrue(
                    any(
                        "trg_ledger_entries_no_update(invalid_body)" in e
                        for e in rep["errors"]
                    ),
                    f"Missing invalid_body for {case_name}: {rep['errors']}",
                )


if __name__ == "__main__":
    unittest.main()
