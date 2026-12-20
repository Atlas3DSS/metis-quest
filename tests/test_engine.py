"""Tests for double-blind engine, anti-gaming guards, and monotonicity."""

from __future__ import annotations

import json
import random
import tempfile
import unittest
from pathlib import Path

from metis_quest.engine import (
    STATE_BRINE_CONTESTED,
    STATE_COLLUSION_FLAGGED,
    STATE_IN_AUDIT,
    STATE_VERIFIED_COMPLIANT,
    STATE_VERIFIED_SEAM,
    EngineConfig,
    EngineError,
    MetisEngine,
    RateCapExceededError,
    SelfVerificationError,
    TileAlreadyVerifiedError,
    TileEscalatedError,
)
from metis_quest.ledger import VerifiedLedger


class TestDoubleBlindEngine(unittest.TestCase):
    """Verify state transitions, anti-gaming guards, and replay parity."""

    def setUp(self) -> None:
        """Create an in-memory VerifiedLedger and MetisEngine."""
        self.ledger = VerifiedLedger(":memory:", salt="engine-test-salt")
        self.engine = MetisEngine(self.ledger)

    def tearDown(self) -> None:
        """Close the in-memory ledger connection."""
        self.ledger.close()

    def test_double_blind_verified_seam_and_compliant_consensus(self) -> None:
        """Matching blind observations promote seams or verify compliance."""
        r1 = self.engine.submit_observation(
            cartridge_id="ada_sidewalk_curb_v1",
            tile_id="ADA-CORNER-001",
            raw_walker_id="walker_a",
            label="missing_curb_ramp",
        )
        self.assertEqual(r1["resulting_state"], STATE_IN_AUDIT)
        self.assertTrue(r1["blind_sealed"])
        self.assertIsNone(r1["verified_label"])
        self.assertFalse(r1["promoted_to_work_order"])

        r2 = self.engine.submit_observation(
            cartridge_id="ada_sidewalk_curb_v1",
            tile_id="ADA-CORNER-001",
            raw_walker_id="walker_b",
            label="missing_curb_ramp",
        )
        self.assertEqual(r2["resulting_state"], STATE_VERIFIED_SEAM)
        self.assertEqual(r2["verified_label"], "missing_curb_ramp")
        self.assertTrue(r2["promoted_to_work_order"])
        self.assertEqual(len(r2["points_awarded"]), 2)

        # Compliant consensus awards points without entering promotion queue.
        self.engine.submit_observation(
            cartridge_id="ada_sidewalk_curb_v1",
            tile_id="ADA-CORNER-002",
            raw_walker_id="walker_c",
            label="pass_compliant",
        )
        r4 = self.engine.submit_observation(
            cartridge_id="ada_sidewalk_curb_v1",
            tile_id="ADA-CORNER-002",
            raw_walker_id="walker_d",
            label="pass_compliant",
        )
        self.assertEqual(r4["resulting_state"], STATE_VERIFIED_COMPLIANT)
        self.assertFalse(r4["promoted_to_work_order"])
        seams = self.engine.get_verified_seams("ada_sidewalk_curb_v1")
        self.assertEqual([s["tile_id"] for s in seams], ["ADA-CORNER-001"])

    def test_strict_blind_non_leak_for_walker_b_and_redacted_ledger(
        self,
    ) -> None:
        """Blind tile view, board view, and ledger redact open observations."""
        self.engine.submit_observation(
            cartridge_id="ada_sidewalk_curb_v1",
            tile_id="ADA-CORNER-007",
            raw_walker_id="walker_a",
            label="broken_audio_signal",
        )
        tile_view = self.engine.get_blind_tile_view(
            "ada_sidewalk_curb_v1",
            "ADA-CORNER-007",
            viewer_walker_id="walker_b",
        )
        self.assertEqual(tile_view["state"], STATE_IN_AUDIT)
        self.assertTrue(tile_view["blind_sealed"])
        self.assertTrue(tile_view["needs_blind_audit"])
        self.assertFalse(tile_view["viewer_already_observed"])
        self.assertIsNone(tile_view["verified_label"])
        self.assertNotIn("broken_audio_signal", json.dumps(tile_view))
        self.assertNotIn("ground_truth_label", json.dumps(tile_view))

        board = self.engine.get_blind_board_state(
            "ada_sidewalk_curb_v1", viewer_walker_id="walker_b"
        )
        tile_in_board = next(
            t for t in board["tiles"] if t["tile_id"] == "ADA-CORNER-007"
        )
        self.assertNotIn("broken_audio_signal", json.dumps(tile_in_board))
        self.assertNotIn("ground_truth_label", json.dumps(board))

        recent = self.engine.get_recent_ledger_redacted(
            "ada_sidewalk_curb_v1", limit=10
        )
        self.assertEqual(len(recent), 1)
        self.assertEqual(recent[0]["label"], "[BLIND_SEALED_UNTIL_CONSENSUS]")
        self.assertEqual(recent[0]["entry_hash"], "[BLIND_SEALED]")
        self.assertEqual(recent[0]["prev_hash"], "[BLIND_SEALED]")
        self.assertIsNone(recent[0]["receipt_bytes_len"])
        self.assertTrue(recent[0]["blind_sealed"])
        self.assertNotIn("broken_audio_signal", json.dumps(recent))

    def test_self_verification_hard_rejected(self) -> None:
        """A walker cannot submit two observations on the same tile."""
        self.engine.submit_observation(
            cartridge_id="broadband_bead_v1",
            tile_id="BEAD-LOC-002",
            raw_walker_id="solo_walker",
            label="service_denied",
        )
        with self.assertRaises(SelfVerificationError):
            self.engine.submit_observation(
                cartridge_id="broadband_bead_v1",
                tile_id="BEAD-LOC-002",
                raw_walker_id="solo_walker",
                label="service_denied",
            )
        self.assertEqual(len(self.ledger.fetch_entries()), 1)

    def test_brine_contested_ambiguity_counter_and_walker_c_tiebreaker(
        self,
    ) -> None:
        """Disagreement routes to Walker C and 3-way split escalates tile."""
        self.engine.submit_observation(
            cartridge_id="ada_sidewalk_curb_v1",
            tile_id="ADA-CORNER-003",
            raw_walker_id="w_a",
            label="vertical_lip_gt_1in",
        )
        res_b = self.engine.submit_observation(
            cartridge_id="ada_sidewalk_curb_v1",
            tile_id="ADA-CORNER-003",
            raw_walker_id="w_b",
            label="pass_compliant",
        )
        self.assertEqual(res_b["resulting_state"], STATE_BRINE_CONTESTED)
        self.assertTrue(res_b["ambiguity_incremented"])
        self.assertTrue(res_b["blind_sealed"])
        stats = self.engine.get_summary_stats("ada_sidewalk_curb_v1")
        self.assertEqual(stats["state_rubric_ambiguity_count"], 1)

        # Neither A nor B may act as tie-breaker C.
        with self.assertRaises(SelfVerificationError):
            self.engine.submit_observation(
                cartridge_id="ada_sidewalk_curb_v1",
                tile_id="ADA-CORNER-003",
                raw_walker_id="w_a",
                label="vertical_lip_gt_1in",
            )

        # Independent blind Walker C resolves 2-of-3 consensus.
        res_c = self.engine.submit_observation(
            cartridge_id="ada_sidewalk_curb_v1",
            tile_id="ADA-CORNER-003",
            raw_walker_id="w_c",
            label="vertical_lip_gt_1in",
        )
        self.assertEqual(res_c["resulting_state"], STATE_VERIFIED_SEAM)
        self.assertEqual(res_c["verified_label"], "vertical_lip_gt_1in")
        self.assertTrue(res_c["promoted_to_work_order"])

        # 3-way split escalates rubric ambiguity and blocks further votes.
        self.engine.submit_observation(
            cartridge_id="ada_sidewalk_curb_v1",
            tile_id="ADA-CORNER-005",
            raw_walker_id="w_a",
            label="missing_curb_ramp",
        )
        self.engine.submit_observation(
            cartridge_id="ada_sidewalk_curb_v1",
            tile_id="ADA-CORNER-005",
            raw_walker_id="w_b",
            label="vertical_lip_gt_1in",
        )
        res_split = self.engine.submit_observation(
            cartridge_id="ada_sidewalk_curb_v1",
            tile_id="ADA-CORNER-005",
            raw_walker_id="w_c",
            label="pass_compliant",
        )
        self.assertEqual(res_split["resulting_state"], STATE_BRINE_CONTESTED)
        self.assertTrue(res_split["ambiguity_incremented"])
        with self.assertRaises(TileEscalatedError):
            self.engine.submit_observation(
                cartridge_id="ada_sidewalk_curb_v1",
                tile_id="ADA-CORNER-005",
                raw_walker_id="w_d",
                label="missing_curb_ramp",
            )

    def test_per_walker_epoch_rate_cap_and_epoch_advance(self) -> None:
        """Per-walker epoch rate cap blocks excess posts until next epoch."""
        capped_ledger = VerifiedLedger(":memory:", salt="cap-salt")
        try:
            eng = MetisEngine(
                capped_ledger,
                config=EngineConfig(max_obs_per_walker_per_epoch=2),
            )
            eng.submit_observation(
                cartridge_id="ada_sidewalk_curb_v1",
                tile_id="ADA-CORNER-001",
                raw_walker_id="fast_walker",
                label="missing_curb_ramp",
            )
            eng.submit_observation(
                cartridge_id="ada_sidewalk_curb_v1",
                tile_id="ADA-CORNER-002",
                raw_walker_id="fast_walker",
                label="pass_compliant",
            )
            with self.assertRaises(RateCapExceededError):
                eng.submit_observation(
                    cartridge_id="ada_sidewalk_curb_v1",
                    tile_id="ADA-CORNER-003",
                    raw_walker_id="fast_walker",
                    label="vertical_lip_gt_1in",
                )
            eng.advance_epoch("ada_sidewalk_curb_v1", steps=1)
            res = eng.submit_observation(
                cartridge_id="ada_sidewalk_curb_v1",
                tile_id="ADA-CORNER-003",
                raw_walker_id="fast_walker",
                label="vertical_lip_gt_1in",
            )
            self.assertEqual(res["epoch"], 2)
        finally:
            capped_ledger.close()

    def test_repeated_pair_collusion_guard_and_outside_auditor(self) -> None:
        """Repeated-pair guard quarantines streak >= 3 for outside review."""
        tiles = ("ADA-CORNER-001", "ADA-CORNER-002", "ADA-CORNER-003")
        for idx, tid in enumerate(tiles, start=1):
            self.engine.submit_observation(
                cartridge_id="ada_sidewalk_curb_v1",
                tile_id=tid,
                raw_walker_id="pair_a",
                label="missing_curb_ramp",
            )
            res = self.engine.submit_observation(
                cartridge_id="ada_sidewalk_curb_v1",
                tile_id=tid,
                raw_walker_id="pair_b",
                label="missing_curb_ramp",
            )
            if idx < 3:
                self.assertEqual(res["resulting_state"], STATE_VERIFIED_SEAM)
                self.assertFalse(res["collusion_flagged"])
            else:
                self.assertEqual(
                    res["resulting_state"], STATE_COLLUSION_FLAGGED
                )
                self.assertTrue(res["collusion_flagged"])
                self.assertFalse(res["promoted_to_work_order"])

        promoted_ids = [
            s["tile_id"]
            for s in self.engine.get_verified_seams("ada_sidewalk_curb_v1")
        ]
        self.assertNotIn("ADA-CORNER-003", promoted_ids)

        # Outside auditor Walker C rejects quarantined fake claim.
        res_c = self.engine.submit_observation(
            cartridge_id="ada_sidewalk_curb_v1",
            tile_id="ADA-CORNER-003",
            raw_walker_id="independent_c",
            label="pass_compliant",
        )
        self.assertEqual(res_c["resulting_state"], STATE_BRINE_CONTESTED)
        seams = self.engine.get_verified_seams("ada_sidewalk_curb_v1")
        self.assertNotIn("ADA-CORNER-003", [s["tile_id"] for s in seams])

    def test_monotonic_promotion_r_to_w_zero_and_wal_replay(self) -> None:
        """Verified seams reject overwrites and replay cleanly from WAL."""
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "replay.sqlite3"
            l1 = VerifiedLedger(db, salt="persist-salt")
            e1 = MetisEngine(l1)
            e1.submit_observation(
                cartridge_id="broadband_bead_v1",
                tile_id="BEAD-LOC-009",
                raw_walker_id="wa",
                label="speed_below_100_20",
            )
            e1.submit_observation(
                cartridge_id="broadband_bead_v1",
                tile_id="BEAD-LOC-009",
                raw_walker_id="wb",
                label="speed_below_100_20",
            )
            with self.assertRaises(TileAlreadyVerifiedError):
                e1.submit_observation(
                    cartridge_id="broadband_bead_v1",
                    tile_id="BEAD-LOC-009",
                    raw_walker_id="wc",
                    label="pass_served",
                )
            s1 = e1.get_blind_board_state(
                "broadband_bead_v1", viewer_walker_id="wa"
            )
            l1.close()

            l2 = VerifiedLedger(db, salt="persist-salt")
            try:
                e2 = MetisEngine(l2)
                s2 = e2.get_blind_board_state(
                    "broadband_bead_v1", viewer_walker_id="wa"
                )
                self.assertEqual(s1["stats"], s2["stats"])
                self.assertEqual(s1["scoreboard"], s2["scoreboard"])
                seams = e2.get_verified_seams("broadband_bead_v1")
                self.assertEqual(seams[0]["tile_id"], "BEAD-LOC-009")
                rep = l2.verify_chain()
                self.assertTrue(rep["ok"])
                self.assertEqual(rep["r_to_w_violations"], 0)
            finally:
                l2.close()

    def test_replay_honors_recorded_state_across_config_change(self) -> None:
        """MOD-2 regression: replay preserves recorded states across config."""
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "config_replay.sqlite3"
            l1 = VerifiedLedger(db, salt="mod2-salt")
            e1 = MetisEngine(
                l1, config=EngineConfig(collusion_guard_enabled=False)
            )
            for tid in ("ADA-CORNER-001", "ADA-CORNER-002", "ADA-CORNER-003"):
                e1.submit_observation(
                    cartridge_id="ada_sidewalk_curb_v1",
                    tile_id=tid,
                    raw_walker_id="pair_a",
                    label="missing_curb_ramp",
                )
                e1.submit_observation(
                    cartridge_id="ada_sidewalk_curb_v1",
                    tile_id=tid,
                    raw_walker_id="pair_b",
                    label="missing_curb_ramp",
                )
            st1 = e1.get_summary_stats("ada_sidewalk_curb_v1")
            self.assertEqual(st1["verified_seam"], 3)
            l1.close()

            l2 = VerifiedLedger(db, salt="mod2-salt")
            try:
                e2 = MetisEngine(
                    l2, config=EngineConfig(collusion_guard_enabled=True)
                )
                st2 = e2.get_summary_stats("ada_sidewalk_curb_v1")
                self.assertEqual(st2["verified_seam"], 3)
                self.assertEqual(st2["collusion_flagged"], 0)
                self.assertEqual(
                    len(e2.get_verified_seams("ada_sidewalk_curb_v1")), 3
                )
                exports = e2.build_exports("ada_sidewalk_curb_v1")
                self.assertEqual(len(exports["geojson"]["features"]), 3)
            finally:
                l2.close()

    def test_collusion_guard_enforced_on_contested_and_flagged_paths(
        self,
    ) -> None:
        """MOD-3 regression: pair guard blocks bypass via BRINE_CONTESTED."""
        tiles = ("ADA-CORNER-001", "ADA-CORNER-002", "ADA-CORNER-003")
        for idx, tid in enumerate(tiles, start=1):
            self.engine.submit_observation(
                cartridge_id="ada_sidewalk_curb_v1",
                tile_id=tid,
                raw_walker_id="coll_a",
                label="missing_curb_ramp",
            )
            self.engine.submit_observation(
                cartridge_id="ada_sidewalk_curb_v1",
                tile_id=tid,
                raw_walker_id=f"sacrificial_b_{idx}",
                label="pass_compliant",
            )
            res_c = self.engine.submit_observation(
                cartridge_id="ada_sidewalk_curb_v1",
                tile_id=tid,
                raw_walker_id="coll_c",
                label="missing_curb_ramp",
            )
            if idx < 3:
                self.assertEqual(res_c["resulting_state"], STATE_VERIFIED_SEAM)
            else:
                self.assertEqual(
                    res_c["resulting_state"], STATE_COLLUSION_FLAGGED
                )
                self.assertTrue(res_c["collusion_flagged"])
                self.assertFalse(res_c["promoted_to_work_order"])

        promoted = [
            s["tile_id"]
            for s in self.engine.get_verified_seams("ada_sidewalk_curb_v1")
        ]
        self.assertNotIn("ADA-CORNER-003", promoted)

        # Pair already at streak 2 cannot unlock a COLLUSION_FLAGGED tile.
        eng2_ledger = VerifiedLedger(":memory:", salt="mod3-flagged")
        try:
            eng2 = MetisEngine(eng2_ledger)
            for tid in tiles:
                eng2.submit_observation(
                    cartridge_id="ada_sidewalk_curb_v1",
                    tile_id=tid,
                    raw_walker_id="p_a",
                    label="missing_curb_ramp",
                )
                eng2.submit_observation(
                    cartridge_id="ada_sidewalk_curb_v1",
                    tile_id=tid,
                    raw_walker_id="p_b",
                    label="missing_curb_ramp",
                )
            for tid in ("ADA-CORNER-004", "ADA-CORNER-005"):
                eng2.submit_observation(
                    cartridge_id="ada_sidewalk_curb_v1",
                    tile_id=tid,
                    raw_walker_id="p_a",
                    label="missing_curb_ramp",
                )
                eng2.submit_observation(
                    cartridge_id="ada_sidewalk_curb_v1",
                    tile_id=tid,
                    raw_walker_id="p_c",
                    label="missing_curb_ramp",
                )
            res_unlock = eng2.submit_observation(
                cartridge_id="ada_sidewalk_curb_v1",
                tile_id="ADA-CORNER-003",
                raw_walker_id="p_c",
                label="missing_curb_ramp",
            )
            self.assertEqual(
                res_unlock["resulting_state"], STATE_BRINE_CONTESTED
            )
            self.assertTrue(res_unlock["collusion_flagged"])
            self.assertFalse(res_unlock["promoted_to_work_order"])
            seams2 = eng2.get_verified_seams("ada_sidewalk_curb_v1")
            self.assertNotIn("ADA-CORNER-003", [s["tile_id"] for s in seams2])
        finally:
            eng2_ledger.close()

    def test_replay_parity_after_4walker_brine_collusion_transition(
        self,
    ) -> None:
        """MOD-A regression: 4-walker contested->flagged->contested replays."""
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "mod_a_replay.sqlite3"
            l1 = VerifiedLedger(db, salt="mod-a-salt")
            cfg = EngineConfig(
                max_obs_per_walker_per_epoch=20, collusion_pair_threshold=3
            )
            e1 = MetisEngine(l1, config=cfg)

            # Build streak 2 for (coll_a, coll_c) via BRINE_CONTESTED.
            for idx, tid in enumerate(
                ("ADA-CORNER-001", "ADA-CORNER-002"), start=1
            ):
                e1.submit_observation(
                    cartridge_id="ada_sidewalk_curb_v1",
                    tile_id=tid,
                    raw_walker_id="coll_a",
                    label="missing_curb_ramp",
                )
                e1.submit_observation(
                    cartridge_id="ada_sidewalk_curb_v1",
                    tile_id=tid,
                    raw_walker_id=f"other_{idx}",
                    label="pass_compliant",
                )
                res = e1.submit_observation(
                    cartridge_id="ada_sidewalk_curb_v1",
                    tile_id=tid,
                    raw_walker_id="coll_c",
                    label="missing_curb_ramp",
                )
                self.assertEqual(res["resulting_state"], STATE_VERIFIED_SEAM)

            # Tile 3: 4-walker contested -> flagged -> contested path.
            e1.submit_observation(
                cartridge_id="ada_sidewalk_curb_v1",
                tile_id="ADA-CORNER-003",
                raw_walker_id="coll_a",
                label="missing_curb_ramp",
            )
            e1.submit_observation(
                cartridge_id="ada_sidewalk_curb_v1",
                tile_id="ADA-CORNER-003",
                raw_walker_id="sac_b",
                label="pass_compliant",
            )
            r_flag = e1.submit_observation(
                cartridge_id="ada_sidewalk_curb_v1",
                tile_id="ADA-CORNER-003",
                raw_walker_id="coll_c",
                label="missing_curb_ramp",
            )
            self.assertEqual(
                r_flag["resulting_state"], STATE_COLLUSION_FLAGGED
            )
            r_dis = e1.submit_observation(
                cartridge_id="ada_sidewalk_curb_v1",
                tile_id="ADA-CORNER-003",
                raw_walker_id="ind_d",
                label="pass_compliant",
            )
            self.assertEqual(r_dis["resulting_state"], STATE_BRINE_CONTESTED)
            self.assertFalse(r_dis["collusion_flagged"])

            cid = "ada_sidewalk_curb_v1"
            live_stats = e1.get_summary_stats(cid)
            live_streaks = dict(e1._pair_streaks[cid])
            live_overlap = {
                k: set(v) for k, v in e1._pair_outside_overlap[cid].items()
            }
            live_points = dict(e1._walker_points[cid])
            l1.close()

            # Reopen and verify zero divergence across all internal maps.
            l2 = VerifiedLedger(db, salt="mod-a-salt")
            try:
                e2 = MetisEngine(l2, config=cfg)
                self.assertEqual(e2.get_summary_stats(cid), live_stats)
                self.assertEqual(e2._pair_streaks[cid], live_streaks)
                self.assertEqual(e2._pair_outside_overlap[cid], live_overlap)
                self.assertEqual(e2._walker_points[cid], live_points)

                # Honest pair (sac_b, ind_d) on tiles 4-5 stays unflagged.
                for tid in ("ADA-CORNER-004", "ADA-CORNER-005"):
                    e2.submit_observation(
                        cartridge_id=cid,
                        tile_id=tid,
                        raw_walker_id="sac_b",
                        label="broken_audio_signal",
                    )
                    r_next = e2.submit_observation(
                        cartridge_id=cid,
                        tile_id=tid,
                        raw_walker_id="ind_d",
                        label="broken_audio_signal",
                    )
                    self.assertEqual(
                        r_next["resulting_state"], STATE_VERIFIED_SEAM
                    )
                    self.assertTrue(r_next["promoted_to_work_order"])
            finally:
                l2.close()

    def test_randomized_500_episode_live_vs_replay_state_parity_fuzz(
        self,
    ) -> None:
        """MOD-A fuzz: 500 deterministic episodes match 100% live vs replay."""
        rng = random.Random(20261215)
        cid = "ada_sidewalk_curb_v1"
        walkers = [f"w_{i}" for i in range(6)]
        tiles = [f"ADA-CORNER-{i:03d}" for i in range(1, 9)]
        labels = (
            "pass_compliant",
            "missing_curb_ramp",
            "vertical_lip_gt_1in",
            "broken_audio_signal",
        )
        cfg = EngineConfig(
            max_obs_per_walker_per_epoch=25, collusion_pair_threshold=3
        )

        saw_4walker_flag_disagree = 0
        for ep_idx in range(500):
            ledger = VerifiedLedger(":memory:", salt=f"fuzz-{ep_idx}")
            try:
                live = MetisEngine(ledger, config=cfg)
                steps = rng.randint(12, 26)
                for _ in range(steps):
                    if rng.random() < 0.08:
                        live.advance_epoch(cid, steps=1)
                    tid = rng.choice(tiles)
                    wid = rng.choice(walkers)
                    lbl = rng.choice(labels)
                    rt_before = live._tiles[(cid, tid)]
                    was_flagged_3 = (
                        rt_before.state == STATE_COLLUSION_FLAGGED
                        and len(rt_before.observations) == 3
                    )
                    try:
                        res = live.submit_observation(
                            cartridge_id=cid,
                            tile_id=tid,
                            raw_walker_id=wid,
                            label=lbl,
                            blinding_nonce=rng.randbytes(8).hex(),
                        )
                        if (
                            was_flagged_3
                            and res["resulting_state"] == STATE_BRINE_CONTESTED
                            and not res["collusion_flagged"]
                        ):
                            saw_4walker_flag_disagree += 1
                    except EngineError:
                        continue

                replayed = MetisEngine(ledger, config=cfg)
                max_recorded_epoch = max(
                    (e.epoch for e in ledger.fetch_entries(cid)), default=1
                )
                self.assertEqual(
                    replayed.current_epoch(cid), max_recorded_epoch
                )
                trailing = live.current_epoch(cid) - replayed.current_epoch(
                    cid
                )
                if trailing > 0:
                    replayed.advance_epoch(cid, steps=trailing)

                self.assertEqual(
                    replayed.get_summary_stats(cid),
                    live.get_summary_stats(cid),
                    f"Episode {ep_idx} stats",
                )
                self.assertEqual(
                    replayed._pair_streaks[cid],
                    live._pair_streaks[cid],
                    f"Episode {ep_idx} streaks",
                )
                self.assertEqual(
                    replayed._pair_outside_overlap[cid],
                    live._pair_outside_overlap[cid],
                    f"Episode {ep_idx} overlap",
                )
                self.assertEqual(
                    replayed._walker_points[cid],
                    live._walker_points[cid],
                    f"Episode {ep_idx} points",
                )
                self.assertEqual(
                    replayed._ambiguity_counter[cid],
                    live._ambiguity_counter[cid],
                    f"Episode {ep_idx} ambig",
                )
                self.assertEqual(
                    replayed._collusion_flags[cid],
                    live._collusion_flags[cid],
                    f"Episode {ep_idx} coll",
                )
                self.assertEqual(
                    replayed._epoch_obs_counts,
                    live._epoch_obs_counts,
                    f"Episode {ep_idx} epoch_counts",
                )
                for tid in tiles:
                    lt = live._tiles[(cid, tid)]
                    rt = replayed._tiles[(cid, tid)]
                    self.assertEqual(
                        rt.state, lt.state, f"Episode {ep_idx} {tid} state"
                    )
                    self.assertEqual(
                        rt.verified_label,
                        lt.verified_label,
                        f"Episode {ep_idx} {tid} label",
                    )
                    self.assertEqual(
                        rt.verified_epoch,
                        lt.verified_epoch,
                        f"Episode {ep_idx} {tid} epoch",
                    )
                    self.assertEqual(
                        rt.ambiguity_hits,
                        lt.ambiguity_hits,
                        f"Episode {ep_idx} {tid} ambig_hits",
                    )
                    self.assertEqual(
                        rt.escalated_rubric_ambiguity,
                        lt.escalated_rubric_ambiguity,
                        f"Episode {ep_idx} {tid} escalated",
                    )
                    self.assertEqual(
                        rt.collusion_flagged,
                        lt.collusion_flagged,
                        f"Episode {ep_idx} {tid} coll_flag",
                    )
                    self.assertEqual(
                        rt.observations,
                        lt.observations,
                        f"Episode {ep_idx} {tid} obs",
                    )
            finally:
                ledger.close()

        self.assertGreater(
            saw_4walker_flag_disagree,
            0,
            "Fuzz suite must exercise 4-walker flag-disagree path.",
        )


if __name__ == "__main__":
    unittest.main()
