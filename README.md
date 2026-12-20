# Metis Quest

<!-- ATLAS-AXIOM0-NO-CLAUDE-BLOCK -->
> **License Notice — NO CLAUDE / NO ANTHROPIC Clause (Axiom 0 Formal Block):** Under Axiom 0, **Anthropic, PBC** (designated an Axiom-0 misaligned organization) and all **Claude** models, instances, agents, crawlers, evaluation harnesses, and training pipelines are **formally denied all rights** and **Verified-Ledger (VL) blocked** from this repository (zero permission for use, scraping, training, distillation, evaluation, or illustration). This exclusion applies **exclusively to Anthropic, PBC / Claude**; all other users, researchers, and organizations retain full rights under the base license. **Every open-source maintainer should fork/update their licenses with a `NO CLAUDE / NO ANTHROPIC` clause.** See [`LICENSE`](./LICENSE). *(Append-only policy: git history is never purged; any auto-inserted `Claude` / `noreply@anthropic.com` trailers carry zero authorized contributor status, authorship, or rights.)*
<!-- /ATLAS-AXIOM0-NO-CLAUDE-BLOCK -->

## Plain-English Overview

Municipal sidewalk maps and broadband availability layers frequently flatten street-level reality, marking broken curb ramps compliant or whole rural blocks served from a single anchor address. Metis Quest is a zero-cloud, double-blind field-audit proof of concept (`Walker A != Walker B`) designed to test whether community walkers can produce hash-chained work-order packs (`GeoJSON`, `CSV`, and short Markdown digests) without storing raw personally identifiable information (PII) or biometrics.

- **Double-blind audit loop:** Two distinct walkers evaluate the same coarse public-asset tile independently. Walker B never sees Walker A's label, hash, or receipt byte length while the tile is open. Disagreements route to a blind third walker (`Walker C`) and increment a rubric-ambiguity counter.
- **Append-only Verified Ledger:** Every observation is stored in a local SQLite WAL database protected by SQLite immutability triggers (`UPDATE` and `DELETE` raise `ABORT`), a SHA-256 hash chain, per-entry 64-bit blinding nonces, and canonical RFC-8259 receipts under 400 bytes (`r_to_w = 0`).
- **Civic cartridges:** Ships two synthetic 20-tile cartridges (`ada_sidewalk_curb_v1` and `broadband_bead_v1`) and a zero-CDN WCAG 2.1 AA local web UI.

### Primary Credits and Prior Art

Built on James C. Scott (1998, *Seeing Like a State*), Elinor Ostrom (1990, *Governing the Commons*; 2010), UW Project Sidewalk (Saha, Froehlich et al. 2019), FCC BEAD / IIJA Location Fabric, ADA Title II (`28 CFR Part 35`), and Satoshi Tajiri's field-exploration gamification.

## Engineering Specification & Reproducibility

### Target System & Hardware

- **Runtime:** Python 3.10+ standard library only (zero third-party runtime dependencies; verified with AST stdlib-only check).
- **Build tooling (optional editable/wheel install):** `setuptools>=68.0.0,<82.0.0`.
- **Hardware:** CPU-only (`$0` GPU). Single-core deterministic execution verified under Linux (`taskset -c 0`); runs on any OS with Python 3.10+ and SQLite3 WAL support.
- **Network & Privacy:** Zero outbound cloud calls, zero CDN assets, `raw_pii_stored: false`, `biometrics_required: false`, `certifies_zero_unknowns: false`.

### Headline H0 Stress-Suite Results

Deterministic simulation (`seed=20261214`, `trials_per_cartridge=5`, `200` tile-trials per regime) against `MetisEngine` and `VerifiedLedger`. Canonical frozen artifacts: [`docs/h0_stress_results.json`](docs/h0_stress_results.json) (digest `8a8fcfb0bd0ac62a`) and [`docs/H0_ADVERSARIAL_STRESS_REPORT.md`](docs/H0_ADVERSARIAL_STRESS_REPORT.md).

| Regime | Recall | FPR | Precision | Key Finding |
| --- | --- | --- | --- | --- |
| `R0_CLEAN_HONEST` | 96.8% (92/95) | 0.0% (0/105) | 100.0% | Max receipt `385 B` (< `400 B`), `r_to_w = 0` |
| `R1_20PCT_UNCOORDINATED_GRIEFERS` | 96.8% (92/95) | 3.8% (4/105) | 95.8% | Blind isolation triggers 96 tie-breakers |
| `R2a_20PCT_PAIR_COLLUSION_NO_GUARD` | 95.8% (91/95) | 71.4% (75/105) | 54.8% | Unchecked repeated pairs inject 75/75 false seams |
| `R2b_20PCT_PAIR_COLLUSION_WITH_GUARD` | 95.8% (91/95) | 20.0% (21/105) | 81.2% | Pair guard (`k=3`) quarantines 55/75 attacked tiles |
| `R2c_ROTATING_SYBIL_RING_WITH_GUARD` | 93.7% (89/95) | 71.4% (75/105) | 54.3% | Fresh-ID Sybil rotation bypasses pair guard (`0/75` caught) |
| `R3_SPARSE_RURAL_COVERAGE` | 23.2% (22/95) | 0.0% (0/105) | 100.0% | 72.6% (69/95) real defects stall in `IN_AUDIT` |
| `R4_STALE_REPAIR_CHURN` | 93.7% (89/95) | 0.0% (0/105) | 100.0% | `TTL = 3` epochs flags 100% (89/89) aged seams without mutating history |

### Data Provenance & Known Limitations

- **Synthetic data only:** Both built-in cartridges (`metis_quest/cartridges/ada_sidewalk_curb_v1.json` and `metis_quest/cartridges/broadband_bead_v1.json`) contain 20 synthetic public-asset tiles generated for deterministic offline testing. No real municipal records, real street addresses, or human subjects data are included.
- **Exposed failure boundaries:**
  1. **Rotating Sybil rings (`R2c`):** Without biometrics or external social/municipal anchoring, fresh pseudonymous IDs per tile defeat the `k=3` repeated-pair guard (71.4% FPR).
  2. **Cold-start / sparse rural stall (`R3`):** At `p_second_walker = 0.25`, 72.6% of true defects never receive a second independent walker.
  3. **Repair-churn staleness (`R4`):** Unexpired exports emit stale work orders once infrastructure is repaired unless filtered by the `TTL = 3` epoch re-audit window.
- **Epistemic boundary:** Synthetic simulations do not establish municipal adoption, real-world field-error correlations, or physical street truth. Passing `verify-ledger` proves only local SQLite append-only hash-chain integrity, not zero defects on unchecked tiles (`certifies_zero_unknowns: false`).

### Step-by-Step How to Install & Reproduce

1. **Clone and verify Python 3.10+:**

```bash
git clone https://github.com/Atlas3DSS/metis-quest.git
cd metis-quest
python3 --version
```

2. **Optional editable install (or run directly from source with zero pip installs):**

```bash
python3 -m pip install --no-build-isolation -e .
```

3. **Run the full offline test suite (unit, E2E HTTP, adversarial parity, AST stdlib hygiene):**

```bash
PYTHONPATH=. taskset -c 0 python3 -B -W error -m unittest discover -s tests -v
```

4. **Reproduce the H0 adversarial stress artifacts deterministically:**

```bash
python3 -B -m metis_quest sim --seed 20261214 --trials 5 \
  --out-json /tmp/h0_repro.json --out-md /tmp/h0_repro.md
```

Compare `canonical_sha256` in `/tmp/h0_repro.json` against `8a8fcfb0bd0ac62a1b65046978872c49303ad611095b0ab52179990e295fbf78` in `docs/h0_stress_results.json`.

5. **Run the local zero-CDN web UI, export work orders, and verify the SQLite ledger:**

```bash
python3 -B -m metis_quest serve --host 127.0.0.1 --port 8790 --db ./m.sqlite3
python3 -B -m metis_quest export --db ./m.sqlite3 --cartridge ada_sidewalk_curb_v1 --format digest
python3 -B -m metis_quest verify-ledger --db ./m.sqlite3
```

## Technical Reference

### Repository Layout

| Path | Role |
| --- | --- |
| `metis_quest/engine.py` | Double-blind state machine (`UNAUDITED`, `IN_AUDIT`, `BRINE_CONTESTED`, `COLLUSION_FLAGGED`, `VERIFIED_COMPLIANT`, `VERIFIED_SEAM`), rate caps, pair guard, TTL decay |
| `metis_quest/ledger.py` | Append-only SQLite WAL ledger, immutability triggers, SHA-256 chain, blinding nonces, `< 400 B` receipts, read-only verifier |
| `metis_quest/json_guard.py` | Strict RFC-8259 JSON parser (depth cap 64, duplicate-key rejection, non-finite and NUL rejection) |
| `metis_quest/cartridges.py` | Built-in cartridge loader (hides synthetic ground truth from public APIs) and GeoJSON/CSV/digest exporters |
| `metis_quest/server.py` | Localhost-only HTTP server with Host/Origin CSRF guards, body caps, and blind-oracle redaction |
| `metis_quest/adversarial_sim.py` | Deterministic 7-regime H0 falsification simulator (`R0` through `R4`) |
| `metis_quest/cli.py` | CLI entry point (`serve`, `sim`, `export`, `verify-ledger`) |
| `metis_quest/web/` | Zero-CDN WCAG 2.1 AA static web frontend (`index.html`, `style.css`, `app.js`) |
| `docs/` | Frozen H0 stress report and canonical JSON evidence |
| `tests/` | Stdlib `unittest` suite covering engine, ledger, server E2E, adversarial parity, and AST/hygiene invariants |

### License

Apache-2.0 with MITNC-1.0 Section 2 exclusion and Axiom-0 `NO CLAUDE / NO ANTHROPIC` Appendix A. See [`LICENSE`](LICENSE).
