# H0 Adversarial Falsification Stress Report

Deterministic simulation (`seed=20261214`, `trials_per_cartridge=5`, `2` cartridges x `20` tiles x `5` trials = `200` tile-trials per regime) executed directly against `MetisEngine` and append-only `VerifiedLedger` SQLite triggers (`$0` GPU, `taskset -c 0`).
Canonical JSON source: [`docs/h0_stress_results.json`](h0_stress_results.json) (digest `8a8fcfb0bd0ac62a`).

## Headline Results and Exposed Failure Shapes

1. **Clean baseline (`R0_CLEAN_HONEST`):** Double-blind `Walker A != Walker B` with blind tie-breaker `Walker C` achieves 96.8% seam recall (92/95), 0.0% false-positive rate (0/105), and 100.0% precision with `r_to_w = 0` and max receipt size `385 B` (< 400 B).
2. **Uncoordinated griefers (`R1_20PCT_UNCOORDINATED_GRIEFERS`):** With 20% random fake-defect walkers, blind isolation holds FPR to 3.8% (4/105) and precision to 95.8%, at the cost of 96 disagreement triggers requiring blind tie-breakers.
3. **Repeated-pair collusion (`R2a` vs `R2b`):** Without the repeated-pair guard, coordinated pairs inject 75/105 false seams (71.4% FPR, 54.8% precision; 75/75 attacked tiles promoted). Enabling the repeated-pair guard (`k=3`) quarantines 55/75 attacked tiles (56 total including honest pair collisions) and cuts FPR to 20.0% (21/105).
4. **Failure boundary 1 -- Rotating Sybil ring (`R2c_ROTATING_SYBIL_RING_WITH_GUARD`):** When attackers mint fresh pseudonymous IDs per tile so no pair repeats 3 times, the non-biometric pair guard quarantines `0/75` attacked tiles (while falsely quarantining 4 honest-pool recurring pairs) and FPR returns to 71.4% (75/105). Software pair heuristics cannot defeat unlimited fresh-ID Sybils without external social, physical, or municipal anchoring.
5. **Failure boundary 2 -- Cold-Start / Single-Walker Stall (`R3_SPARSE_RURAL_COVERAGE`):** At `p_second_walker = 0.25`, 69/95 real defects (72.6%) remain trapped in `IN_AUDIT`, dropping recall to 23.2% despite 0.0% FPR.
6. **Failure boundary 3 -- Repair-Churn Staleness (`R4_STALE_REPAIR_CHURN`):** When ~40% of verified seams per trial are repaired by epoch 5 (39/89 seams = 43.8%), unexpired exports emit stale work orders. The `TTL = 3` epoch staleness window flags 89/89 (100.0%) aged seams for blind re-audit without mutating historical receipts (`r_to_w = 0`).

## Combined Regime Summary (Both Cartridges)

Max canonical receipt size across all regimes: `385 B` (< 400 B cap; `raw_pii_stored: false`, `biometrics_required: false`).

| Regime | Seam Recall | False-Positive Rate | Precision | Single-Walker Stall | Collusion Quarantined | Ambiguity Triggers | r_to_w |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `R0_CLEAN_HONEST` | 92/95 (96.8%) | 0/105 (0.0%) | 100.0% | 0 (0.0%) | 3 | 39 | 0 |
| `R1_20PCT_UNCOORDINATED_GRIEFERS` | 92/95 (96.8%) | 4/105 (3.8%) | 95.8% | 0 (0.0%) | 0 | 96 | 0 |
| `R2a_20PCT_PAIR_COLLUSION_NO_GUARD` | 91/95 (95.8%) | 75/105 (71.4%) | 54.8% | 0 (0.0%) | 0 | 22 | 0 |
| `R2b_20PCT_PAIR_COLLUSION_WITH_GUARD` | 91/95 (95.8%) | 21/105 (20.0%) | 81.2% | 0 (0.0%) | 56 | 31 | 0 |
| `R2c_ROTATING_SYBIL_RING_WITH_GUARD` | 89/95 (93.7%) | 75/105 (71.4%) | 54.3% | 0 (0.0%) | 4 | 22 | 0 |
| `R3_SPARSE_RURAL_COVERAGE` | 22/95 (23.2%) | 0/105 (0.0%) | 100.0% | 69 (72.6%) | 0 | 8 | 0 |
| `R4_STALE_REPAIR_CHURN` | 89/95 (93.7%) | 0/105 (0.0%) | 100.0% | 0 (0.0%) | 0 | 37 | 0 |

## Per-Cartridge Breakdown

| Regime | Cartridge | Seam Recall | False-Positive Rate | Precision | Stalled Defects | Quarantined | r_to_w |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `R0_CLEAN_HONEST` | `ada_sidewalk_curb_v1` | 43/45 (95.6%) | 0/55 (0.0%) | 100.0% | 0 | 1 | 0 |
| `R0_CLEAN_HONEST` | `broadband_bead_v1` | 49/50 (98.0%) | 0/50 (0.0%) | 100.0% | 0 | 2 | 0 |
| `R1_20PCT_UNCOORDINATED_GRIEFERS` | `ada_sidewalk_curb_v1` | 43/45 (95.6%) | 3/55 (5.5%) | 93.5% | 0 | 0 | 0 |
| `R1_20PCT_UNCOORDINATED_GRIEFERS` | `broadband_bead_v1` | 49/50 (98.0%) | 1/50 (2.0%) | 98.0% | 0 | 0 | 0 |
| `R2a_20PCT_PAIR_COLLUSION_NO_GUARD` | `ada_sidewalk_curb_v1` | 44/45 (97.8%) | 40/55 (72.7%) | 52.4% | 0 | 0 | 0 |
| `R2a_20PCT_PAIR_COLLUSION_NO_GUARD` | `broadband_bead_v1` | 47/50 (94.0%) | 35/50 (70.0%) | 57.3% | 0 | 0 | 0 |
| `R2b_20PCT_PAIR_COLLUSION_WITH_GUARD` | `ada_sidewalk_curb_v1` | 43/45 (95.6%) | 10/55 (18.2%) | 81.1% | 0 | 30 | 0 |
| `R2b_20PCT_PAIR_COLLUSION_WITH_GUARD` | `broadband_bead_v1` | 48/50 (96.0%) | 11/50 (22.0%) | 81.4% | 0 | 26 | 0 |
| `R2c_ROTATING_SYBIL_RING_WITH_GUARD` | `ada_sidewalk_curb_v1` | 44/45 (97.8%) | 40/55 (72.7%) | 52.4% | 0 | 1 | 0 |
| `R2c_ROTATING_SYBIL_RING_WITH_GUARD` | `broadband_bead_v1` | 45/50 (90.0%) | 35/50 (70.0%) | 56.2% | 0 | 3 | 0 |
| `R3_SPARSE_RURAL_COVERAGE` | `ada_sidewalk_curb_v1` | 8/45 (17.8%) | 0/55 (0.0%) | 100.0% | 35 | 0 | 0 |
| `R3_SPARSE_RURAL_COVERAGE` | `broadband_bead_v1` | 14/50 (28.0%) | 0/50 (0.0%) | 100.0% | 34 | 0 | 0 |
| `R4_STALE_REPAIR_CHURN` | `ada_sidewalk_curb_v1` | 44/45 (97.8%) | 0/55 (0.0%) | 100.0% | 0 | 0 | 0 |
| `R4_STALE_REPAIR_CHURN` | `broadband_bead_v1` | 45/50 (90.0%) | 0/50 (0.0%) | 100.0% | 0 | 0 | 0 |

## What We Cannot Say

These measurements come from deterministic synthetic walker models over two 20-tile synthetic cartridges (`ada_sidewalk_curb_v1` and `broadband_bead_v1`), not live municipal field trials. Real human field error correlations, adversarial Sybil economics, municipal work-order acceptance rates, and geographic rural arrival distributions remain untested outside this simulation. Passing all ledger checks proves only local SQLite hash-chain integrity, not that physical infrastructure matches field labels or that zero Sybils participated.

- `certifies_zero_unknowns: false`
