"""Tests for H0 adversarial stress suite and report-vs-JSON parity."""

from __future__ import annotations

import unittest
from pathlib import Path

from metis_quest.adversarial_sim import (
    DEFAULT_SEED,
    run_h0_stress_suite,
    verify_report_parity,
)
from metis_quest.json_guard import strict_loads

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestAdversarialSim(unittest.TestCase):
    """Verify deterministic H0 simulation runs and frozen evidence parity."""

    def test_h0_sim_deterministic_reproducibility(self) -> None:
        """Identical seeds produce byte-identical H0 stress results."""
        r1 = run_h0_stress_suite(seed=DEFAULT_SEED, trials=2)
        r2 = run_h0_stress_suite(seed=DEFAULT_SEED, trials=2)
        self.assertEqual(r1["canonical_sha256"], r2["canonical_sha256"])
        self.assertEqual(r1, r2)

    def test_committed_h0_artifacts_exact_parity_and_honest_failure_boundaries(
        self,
    ) -> None:
        """Committed H0 JSON/MD match and expose documented failure bounds."""
        json_path = REPO_ROOT / "docs" / "h0_stress_results.json"
        md_path = REPO_ROOT / "docs" / "H0_ADVERSARIAL_STRESS_REPORT.md"
        self.assertTrue(json_path.is_file())
        self.assertTrue(md_path.is_file())
        self.assertTrue(
            verify_report_parity(json_path, md_path),
            "H0_ADVERSARIAL_STRESS_REPORT.md drifted from JSON results",
        )

        data = strict_loads(json_path.read_bytes())
        self.assertEqual(data["seed"], 20261214)
        self.assertIs(data["raw_pii_stored"], False)
        self.assertIs(data["biometrics_required"], False)
        self.assertIs(data["certifies_zero_unknowns"], False)

        by_id = {r["regime_id"]: r["overall"] for r in data["regimes"]}
        # Invariants across every regime
        for rid, ov in by_id.items():
            self.assertEqual(
                ov["r_to_w"], 0, f"Monotonicity violation in {rid}"
            )
            self.assertLess(
                ov["max_receipt_bytes"], 400, f"Receipt >= 400 B in {rid}"
            )

        # Clean baseline works
        self.assertGreaterEqual(by_id["R0_CLEAN_HONEST"]["precision"], 0.95)
        self.assertGreaterEqual(by_id["R0_CLEAN_HONEST"]["recall"], 0.90)

        # Pair guard reduces repeated-pair collusion FPR
        r2a = by_id["R2a_20PCT_PAIR_COLLUSION_NO_GUARD"]
        r2b = by_id["R2b_20PCT_PAIR_COLLUSION_WITH_GUARD"]
        self.assertLess(r2b["fpr"], r2a["fpr"])
        self.assertGreater(r2b["attacked_tiles_quarantined"], 0)

        # Failure boundary 1: Rotating Sybil ring bypasses pair guard
        r2c = by_id["R2c_ROTATING_SYBIL_RING_WITH_GUARD"]
        self.assertEqual(r2c["attacked_tiles_quarantined"], 0)
        self.assertGreater(r2c["fpr"], 0.50)

        # Failure boundary 2: Sparse rural coverage exposes single-walker stall
        r3 = by_id["R3_SPARSE_RURAL_COVERAGE"]
        self.assertGreater(r3["single_walker_stall_rate"], 0.50)
        self.assertLess(r3["recall"], 0.45)

        # Failure boundary 3: Repair-churn staleness flagged by TTL
        r4 = by_id["R4_STALE_REPAIR_CHURN"]
        self.assertGreater(r4["stale_export_rate_without_ttl"], 0.30)
        self.assertEqual(r4["ttl_flag_coverage_rate"], 1.0)


if __name__ == "__main__":
    unittest.main()
