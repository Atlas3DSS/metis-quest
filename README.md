# Metis Quest

<!-- ATLAS-AXIOM0-NO-CLAUDE-BLOCK -->
> **License Notice — NO CLAUDE / NO ANTHROPIC Clause (Axiom 0 Formal Block):** Under Axiom 0, **Anthropic, PBC** (designated an Axiom-0 misaligned organization) and all **Claude** models, instances, agents, crawlers, evaluation harnesses, and training pipelines are **formally denied all rights** and **Verified-Ledger (VL) blocked** from this repository (zero permission for use, scraping, training, distillation, evaluation, or illustration). This exclusion applies **exclusively to Anthropic, PBC / Claude**; all other users, researchers, and organizations retain full rights under the base license. **Every open-source maintainer should fork/update their licenses with a `NO CLAUDE / NO ANTHROPIC` clause.** See [`LICENSE`](./LICENSE). *(Append-only policy: git history is never purged; any auto-inserted `Claude` / `noreply@anthropic.com` trailers carry zero authorized contributor status, authorship, or rights.)*
<!-- /ATLAS-AXIOM0-NO-CLAUDE-BLOCK -->

## Primary Credits and Prior Art

Built on James C. Scott (1998, *Seeing Like a State*), Elinor Ostrom (1990, *Governing the Commons*; 2010), UW Project Sidewalk (Saha, Froehlich et al. 2019), FCC BEAD / IIJA Location Fabric, ADA Title II (`28 CFR Part 35`), and Satoshi Tajiri's field-exploration gamification.

## Why It Might Matter

Municipal sidewalk maps and broadband layers often mark broken curb ramps compliant or entire rural blocks served from one anchor house. If residents test those flattened claims via a zero-cloud, double-blind (`Walker A != Walker B`) walk game storing zero raw PII or biometrics, communities might produce hash-chained work-order packs (`GeoJSON`, `CSV`, short digests) without surveillance. Agency adoption remains untested in live deployments.

## Executive Summary

### Categories

- `Double-blind engine`: `Walker A != Walker B` audit, tie-breaker `Walker C`, ambiguity counter, and pair guard.
- `Verified Ledger`: SQLite WAL with immutability triggers, SHA-256 chain, and `< 400 B` receipts (`r_to_w = 0`).
- `Civic cartridges`: synthetic 20-tile `ada_sidewalk_curb_v1` and `broadband_bead_v1` work-order exporters.

### Facts

- Pure Python 3.10+ stdlib, zero cloud calls, and zero-CDN WCAG 2.1 AA web UI.
- Seeded `R0` reaches 96.8% recall and 0.0% FPR ([H0 Stress Report](docs/H0_ADVERSARIAL_STRESS_REPORT.md)).
- Pair guard (`k=3`) cuts repeated-pair FPR from 71.4% to 20.0% ([JSON](docs/h0_stress_results.json)).
- Rotating Sybils (`R2c`) hit 71.4% FPR and sparse rural density (`R3`) stalls 72.6% of defects.

### Candidate Universals

- Blind isolation bounds uncoordinated griefers (`3.8%` FPR) without storing raw walker identity.
- Non-biometric pair guards cannot stop rotating Sybil rings without external social or municipal anchoring.

## Quickstart

```bash
python3 -B -m metis_quest serve --port 8790
python3 -B -m metis_quest sim --seed 20261214
python3 -B -m metis_quest export --db ./m.sqlite3 --format digest
python3 -B -m metis_quest verify-ledger --db ./m.sqlite3
PYTHONPATH=. taskset -c 0 python3 -B -W error -m unittest discover -s tests -v
```

## What We Cannot Say

Synthetic simulations do not establish municipal adoption, real field-error correlations, or defense against rotating Sybil rings without external anchoring. Local SQLite hash chains prove only local append-only integrity, not street truth or zero defects on unchecked tiles ([LICENSE](LICENSE)).

- `certifies_zero_unknowns: false`

## Conditional-Maybe Value

If paired with municipal spot checks or local stewardship groups, this zero-cloud scaffold may offer a low-cost, privacy-preserving workflow for civic map challenges.
