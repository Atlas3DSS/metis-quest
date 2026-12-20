"""Tests for cartridges, work-order exports, and CLI subcommands."""

from __future__ import annotations

import csv
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from metis_quest.cartridges import (
    BUILTIN_CARTRIDGE_IDS,
    DIGEST_WORD_CAP,
    load_cartridge,
)
from metis_quest.cli import main as cli_main
from metis_quest.engine import EngineConfig, MetisEngine
from metis_quest.ledger import VerifiedLedger


class TestCartridgesAndExports(unittest.TestCase):
    """Verify synthetic cartridges, exports, and CLI commands."""

    def test_both_cartridges_have_20_synthetic_tiles_and_hide_ground_truth(
        self,
    ) -> None:
        """Both built-in cartridges have 20 tiles and omit ground truth."""
        self.assertEqual(
            set(BUILTIN_CARTRIDGE_IDS),
            {"ada_sidewalk_curb_v1", "broadband_bead_v1"},
        )
        for cid in BUILTIN_CARTRIDGE_IDS:
            cart = load_cartridge(cid)
            self.assertEqual(len(cart.tiles), 20)
            self.assertTrue(cart.synthetic_dataset)
            pub = cart.public_metadata()
            self.assertNotIn("ground_truth_label", json.dumps(pub))
            self.assertEqual(pub["tile_count"], 20)

    def test_geojson_csv_and_under_400w_digest_even_at_full_20_tile_saturation(
        self,
    ) -> None:
        """Exports stay valid and digests stay under 400 words at 20 tiles."""
        for cid in BUILTIN_CARTRIDGE_IDS:
            ledger = VerifiedLedger(":memory:", salt=f"exp-{cid}")
            try:
                engine = MetisEngine(
                    ledger,
                    config=EngineConfig(
                        max_obs_per_walker_per_epoch=50,
                        collusion_guard_enabled=False,
                    ),
                )
                cart = load_cartridge(cid)
                defect = cart.defect_codes[0]
                for idx, tile in enumerate(cart.tiles):
                    engine.submit_observation(
                        cartridge_id=cid,
                        tile_id=tile.tile_id,
                        raw_walker_id=f"wa_{idx}",
                        label=defect,
                    )
                    engine.submit_observation(
                        cartridge_id=cid,
                        tile_id=tile.tile_id,
                        raw_walker_id=f"wb_{idx}",
                        label=defect,
                    )
                exports = engine.build_exports(cid)
                geo = exports["geojson"]
                self.assertEqual(geo["type"], "FeatureCollection")
                self.assertEqual(len(geo["features"]), 20)
                self.assertIs(geo["metadata"]["raw_pii_stored"], False)
                self.assertIs(
                    geo["metadata"]["certifies_zero_unknowns"], False
                )

                rows = list(csv.DictReader(io.StringIO(exports["csv"])))
                self.assertEqual(len(rows), 20)
                self.assertEqual(rows[0]["raw_pii_stored"], "false")
                self.assertEqual(rows[0]["certifies_zero_unknowns"], "false")

                digest = exports["digest"]
                self.assertLess(digest["word_count"], DIGEST_WORD_CAP)
                self.assertLess(
                    len(digest["markdown"].split()), DIGEST_WORD_CAP
                )
                self.assertIn(
                    "certifies_zero_unknowns: false", digest["markdown"]
                )
                self.assertIn("## What We Cannot Say", digest["markdown"])
            finally:
                ledger.close()

    def test_cli_verify_ledger_and_export_subcommands(self) -> None:
        """CLI verify-ledger and export subcommands succeed on valid DB."""
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "cli_test.sqlite3"
            ledger = VerifiedLedger(db, salt="cli-salt")
            engine = MetisEngine(ledger)
            engine.submit_observation(
                cartridge_id="ada_sidewalk_curb_v1",
                tile_id="ADA-CORNER-014",
                raw_walker_id="alpha",
                label="vertical_lip_gt_1in",
            )
            engine.submit_observation(
                cartridge_id="ada_sidewalk_curb_v1",
                tile_id="ADA-CORNER-014",
                raw_walker_id="beta",
                label="vertical_lip_gt_1in",
            )
            ledger.close()

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(["verify-ledger", "--db", str(db)])
            self.assertEqual(rc, 0)
            rep = json.loads(buf.getvalue())
            self.assertTrue(rep["ok"])
            self.assertEqual(rep["promoted_seam_count"], 1)

            for fmt in ("geojson", "csv", "digest"):
                out_buf = io.StringIO()
                with redirect_stdout(out_buf):
                    rc_exp = cli_main(
                        [
                            "export",
                            "--db",
                            str(db),
                            "--cartridge",
                            "ada_sidewalk_curb_v1",
                            "--format",
                            fmt,
                        ]
                    )
                self.assertEqual(rc_exp, 0)
                self.assertIn("ADA-CORNER-014", out_buf.getvalue())


if __name__ == "__main__":
    unittest.main()
