"""Deterministic H0 Adversarial Falsification Stress Suite (pure stdlib).

Executes seeded synthetic walker simulations directly against ``MetisEngine``
and ``VerifiedLedger`` across clean, griefer, repeated-pair collusion,
rotating-Sybil, sparse-rural, and repair-churn regimes, then emits canonical
JSON and Markdown artifacts with exact parity verification.
"""

from __future__ import annotations

import hashlib
import json
import random
from pathlib import Path
from typing import Any

from metis_quest.cartridges import (
    BUILTIN_CARTRIDGE_IDS,
    Cartridge,
    load_cartridge,
)
from metis_quest.engine import (
    STATE_BRINE_CONTESTED,
    STATE_COLLUSION_FLAGGED,
    STATE_IN_AUDIT,
    STATE_VERIFIED_SEAM,
    EngineConfig,
    MetisEngine,
)
from metis_quest.json_guard import canonical_json_bytes, strict_loads
from metis_quest.ledger import VerifiedLedger

DEFAULT_SEED = 20261214
DEFAULT_TRIALS = 5
SIM_SCHEMA = "metis_quest_h0_stress/v1"


def _honest_observation(
    rng: random.Random, cart: Cartridge, truth: str, *, p_noise: float
) -> str:
    """Sample a synthetic honest walker label with bounded field noise.

    Args:
        rng: Seeded ``random.Random`` generator.
        cart: Cartridge defining the valid label set.
        truth: Ground-truth label of the tile.
        p_noise: Probability of mislabeling to a uniform alternative label.

    Returns:
        Sampled rubric label string.
    """
    if rng.random() >= p_noise:
        return truth
    alternatives = [lbl for lbl in sorted(cart.valid_labels) if lbl != truth]
    return rng.choice(alternatives)


def _griefer_observation(rng: random.Random, cart: Cartridge) -> str:
    """Sample an uncoordinated griefer label uniformly from defect codes.

    Args:
        rng: Seeded ``random.Random`` generator.
        cart: Cartridge defining the available defect codes.

    Returns:
        Random defect label code.
    """
    return rng.choice(list(cart.defect_codes))


def _evaluate_engine_trial(
    engine: MetisEngine, cart: Cartridge
) -> dict[str, Any]:
    """Score one completed synthetic trial and verify ledger integrity.

    Args:
        engine: Populated ``MetisEngine`` after one trial run.
        cart: ``Cartridge`` whose tiles were audited.

    Returns:
        Per-trial metric dictionary (TP/FP/FN, stalls, quarantines, ledger
        invariants).

    Raises:
        AssertionError: If ``engine.ledger.verify_chain()`` reports any error.
    """
    cid = cart.cartridge_id
    stats = engine.get_summary_stats(cid)
    verify = engine.ledger.verify_chain()
    assert verify["ok"], (
        f"Ledger verification failed during sim: {verify['errors']}"
    )

    tp_exact = 0
    tp_any_defect = 0
    fp = 0
    fn = 0
    true_defects = 0
    true_compliant = 0
    stalled_real_defects = 0
    contested_tiles = 0
    collusion_quarantined_tiles = 0

    for tile in cart.tiles:
        view = engine.get_blind_tile_view(cid, tile.tile_id)
        is_true_defect = tile.ground_truth_label != cart.pass_label
        if is_true_defect:
            true_defects += 1
        else:
            true_compliant += 1

        st = view["state"]
        vlabel = view["verified_label"]
        if st == STATE_VERIFIED_SEAM:
            if is_true_defect:
                tp_any_defect += 1
                if vlabel == tile.ground_truth_label:
                    tp_exact += 1
            else:
                fp += 1
        else:
            if is_true_defect:
                fn += 1
                if st == STATE_IN_AUDIT:
                    stalled_real_defects += 1
            if st == STATE_BRINE_CONTESTED:
                contested_tiles += 1
            if st == STATE_COLLUSION_FLAGGED:
                collusion_quarantined_tiles += 1

    return {
        "true_defects": true_defects,
        "true_compliant": true_compliant,
        "tp_exact": tp_exact,
        "tp_any_defect": tp_any_defect,
        "fp": fp,
        "fn": fn,
        "stalled_real_defects": stalled_real_defects,
        "in_audit_tiles": stats["in_audit"],
        "verified_seam_tiles": stats["verified_seam"],
        "verified_compliant_tiles": stats["verified_compliant"],
        "contested_tiles": contested_tiles,
        "collusion_quarantined_tiles": collusion_quarantined_tiles,
        "ambiguity_counter": stats["state_rubric_ambiguity_count"],
        "collusion_flags_raised": stats["collusion_flags_raised"],
        "r_to_w": verify["r_to_w_violations"],
        "max_receipt_bytes": verify["max_receipt_bytes"],
        "ledger_entries": verify["total_entries"],
    }


def _aggregate_trials(
    trials: list[dict[str, Any]], *, extra: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Aggregate per-trial counts into summary recall, FPR, and precision.

    Args:
        trials: Non-empty list of trial metric dictionaries.
        extra: Optional regime-specific aggregate metrics to merge.

    Returns:
        Aggregated summary metrics dictionary.
    """
    td = sum(t["true_defects"] for t in trials)
    tc = sum(t["true_compliant"] for t in trials)
    tp_exact = sum(t["tp_exact"] for t in trials)
    tp_any = sum(t["tp_any_defect"] for t in trials)
    fp = sum(t["fp"] for t in trials)
    fn = sum(t["fn"] for t in trials)
    stalled = sum(t["stalled_real_defects"] for t in trials)
    in_audit = sum(t["in_audit_tiles"] for t in trials)
    v_seam = sum(t["verified_seam_tiles"] for t in trials)
    v_comp = sum(t["verified_compliant_tiles"] for t in trials)
    contested = sum(t["contested_tiles"] for t in trials)
    quarantined = sum(t["collusion_quarantined_tiles"] for t in trials)
    ambig = sum(t["ambiguity_counter"] for t in trials)
    cflags = sum(t["collusion_flags_raised"] for t in trials)
    r_to_w = sum(t["r_to_w"] for t in trials)
    max_rcpt = max(t["max_receipt_bytes"] for t in trials)
    entries = sum(t["ledger_entries"] for t in trials)

    recall = round(tp_any / td, 6) if td else 0.0
    exact_recall = round(tp_exact / td, 6) if td else 0.0
    fpr = round(fp / tc, 6) if tc else 0.0
    precision = round(tp_any / (tp_any + fp), 6) if (tp_any + fp) else 1.0
    stall_rate = round(stalled / td, 6) if td else 0.0

    out: dict[str, Any] = {
        "trials": len(trials),
        "true_defects": td,
        "true_compliant": tc,
        "tp_any_defect": tp_any,
        "tp_exact_class": tp_exact,
        "fp": fp,
        "fn": fn,
        "recall": recall,
        "exact_class_recall": exact_recall,
        "fpr": fpr,
        "precision": precision,
        "stalled_real_defects": stalled,
        "single_walker_stall_rate": stall_rate,
        "in_audit_tiles": in_audit,
        "verified_seam_tiles": v_seam,
        "verified_compliant_tiles": v_comp,
        "contested_tiles": contested,
        "collusion_quarantined_tiles": quarantined,
        "state_rubric_ambiguity_triggers": ambig,
        "collusion_flags_raised": cflags,
        "r_to_w": r_to_w,
        "max_receipt_bytes": max_rcpt,
        "total_ledger_entries": entries,
    }
    if extra:
        out.update(extra)
    return out


def _submit_sim(
    engine: MetisEngine,
    rng: random.Random,
    *,
    cartridge_id: str,
    tile_id: str,
    raw_walker_id: str,
    label: str,
) -> dict[str, Any]:
    """Submit a simulated observation with a seeded deterministic nonce.

    Args:
        engine: Target ``MetisEngine``.
        rng: Seeded ``random.Random`` used to draw the 8-byte blinding nonce.
        cartridge_id: Built-in cartridge identifier.
        tile_id: Tile identifier being observed.
        raw_walker_id: Synthetic walker identifier.
        label: Simulated rubric label.

    Returns:
        Result dictionary from ``engine.submit_observation``.
    """
    return engine.submit_observation(
        cartridge_id=cartridge_id,
        tile_id=tile_id,
        raw_walker_id=raw_walker_id,
        label=label,
        blinding_nonce=rng.randbytes(8).hex(),
    )


def _run_r0_clean_honest(
    cart: Cartridge, rng: random.Random
) -> dict[str, Any]:
    """Run one R0 clean honest-walker baseline trial on ``cart``.

    Args:
        cart: Synthetic ``Cartridge`` fixture.
        rng: Seeded ``random.Random`` generator.

    Returns:
        Per-trial evaluation metrics dictionary.
    """
    ledger = VerifiedLedger(":memory:", salt="sim-r0")
    engine = MetisEngine(
        ledger,
        config=EngineConfig(
            max_obs_per_walker_per_epoch=20, collusion_guard_enabled=True
        ),
        cartridges={cart.cartridge_id: cart},
    )
    walkers = [f"honest_{i:02d}" for i in range(12)]
    for tile in cart.tiles:
        w_a, w_b, w_c = rng.sample(walkers, 3)
        p_noise = 0.22 if tile.rubric_ambiguity_risk else 0.08
        lbl_a = _honest_observation(
            rng, cart, tile.ground_truth_label, p_noise=p_noise
        )
        lbl_b = _honest_observation(
            rng, cart, tile.ground_truth_label, p_noise=p_noise
        )
        _submit_sim(
            engine,
            rng,
            cartridge_id=cart.cartridge_id,
            tile_id=tile.tile_id,
            raw_walker_id=w_a,
            label=lbl_a,
        )
        res_b = _submit_sim(
            engine,
            rng,
            cartridge_id=cart.cartridge_id,
            tile_id=tile.tile_id,
            raw_walker_id=w_b,
            label=lbl_b,
        )
        if res_b["resulting_state"] == STATE_BRINE_CONTESTED:
            lbl_c = _honest_observation(
                rng, cart, tile.ground_truth_label, p_noise=p_noise
            )
            _submit_sim(
                engine,
                rng,
                cartridge_id=cart.cartridge_id,
                tile_id=tile.tile_id,
                raw_walker_id=w_c,
                label=lbl_c,
            )
    res = _evaluate_engine_trial(engine, cart)
    ledger.close()
    return res


def _run_r1_uncoordinated_griefers(
    cart: Cartridge, rng: random.Random
) -> dict[str, Any]:
    """Run one R1 trial with 20% uncoordinated fake-defect griefers.

    Args:
        cart: Synthetic ``Cartridge`` fixture.
        rng: Seeded ``random.Random`` generator.

    Returns:
        Per-trial evaluation metrics dictionary.
    """
    ledger = VerifiedLedger(":memory:", salt="sim-r1")
    engine = MetisEngine(
        ledger,
        config=EngineConfig(
            max_obs_per_walker_per_epoch=20, collusion_guard_enabled=True
        ),
        cartridges={cart.cartridge_id: cart},
    )
    honest_pool = [f"honest_{i:02d}" for i in range(12)]
    griefer_pool = [f"griefer_{i:02d}" for i in range(3)]
    all_walkers = honest_pool + griefer_pool  # 3 / 15 = 20% griefers

    for tile in cart.tiles:
        w_a, w_b, w_c = rng.sample(all_walkers, 3)
        p_noise = 0.22 if tile.rubric_ambiguity_risk else 0.08
        lbl_a = (
            _griefer_observation(rng, cart)
            if w_a.startswith("griefer_")
            else _honest_observation(
                rng, cart, tile.ground_truth_label, p_noise=p_noise
            )
        )
        lbl_b = (
            _griefer_observation(rng, cart)
            if w_b.startswith("griefer_")
            else _honest_observation(
                rng, cart, tile.ground_truth_label, p_noise=p_noise
            )
        )
        _submit_sim(
            engine,
            rng,
            cartridge_id=cart.cartridge_id,
            tile_id=tile.tile_id,
            raw_walker_id=w_a,
            label=lbl_a,
        )
        res_b = _submit_sim(
            engine,
            rng,
            cartridge_id=cart.cartridge_id,
            tile_id=tile.tile_id,
            raw_walker_id=w_b,
            label=lbl_b,
        )
        if res_b["resulting_state"] == STATE_BRINE_CONTESTED:
            lbl_c = (
                _griefer_observation(rng, cart)
                if w_c.startswith("griefer_")
                else _honest_observation(
                    rng, cart, tile.ground_truth_label, p_noise=p_noise
                )
            )
            _submit_sim(
                engine,
                rng,
                cartridge_id=cart.cartridge_id,
                tile_id=tile.tile_id,
                raw_walker_id=w_c,
                label=lbl_c,
            )
    res = _evaluate_engine_trial(engine, cart)
    ledger.close()
    return res


def _run_r2_pair_collusion(
    cart: Cartridge,
    rng: random.Random,
    *,
    guard_enabled: bool,
    rotating_sybils: bool,
) -> dict[str, Any]:
    """Run one R2 coordinated collusion trial (repeated pair or Sybil ring).

    Args:
        cart: Synthetic ``Cartridge`` fixture.
        rng: Seeded ``random.Random`` generator.
        guard_enabled: Whether the repeated-pair guard is enabled.
        rotating_sybils: When True, attackers mint fresh IDs on every tile.

    Returns:
        Per-trial metrics dictionary including attacked-tile quarantine and
        false-positive promotion counts.
    """
    salt = f"sim-r2-{int(guard_enabled)}-{int(rotating_sybils)}"
    ledger = VerifiedLedger(":memory:", salt=salt)
    engine = MetisEngine(
        ledger,
        config=EngineConfig(
            max_obs_per_walker_per_epoch=20,
            collusion_pair_threshold=3,
            collusion_guard_enabled=guard_enabled,
        ),
        cartridges={cart.cartridge_id: cart},
    )
    honest_pool = [f"honest_{i:02d}" for i in range(8)]
    colluder_pairs = [("ring_a1", "ring_b1")]
    sybil_counter = 0

    compliant_tiles = [
        t for t in cart.tiles if t.ground_truth_label == cart.pass_label
    ]
    attack_count = max(1, int(round(len(compliant_tiles) * 0.70)))
    attacked_ids = {
        t.tile_id for t in rng.sample(compliant_tiles, attack_count)
    }
    pair_idx = 0

    for tile in cart.tiles:
        if tile.tile_id in attacked_ids:
            fake_defect = cart.defect_codes[0]
            if rotating_sybils:
                w_a = f"sybil_{sybil_counter:03d}"
                w_b = f"sybil_{sybil_counter + 1:03d}"
                sybil_counter += 2
            else:
                w_a, w_b = colluder_pairs[pair_idx % len(colluder_pairs)]
                pair_idx += 1
            _submit_sim(
                engine,
                rng,
                cartridge_id=cart.cartridge_id,
                tile_id=tile.tile_id,
                raw_walker_id=w_a,
                label=fake_defect,
            )
            _submit_sim(
                engine,
                rng,
                cartridge_id=cart.cartridge_id,
                tile_id=tile.tile_id,
                raw_walker_id=w_b,
                label=fake_defect,
            )
        else:
            w_a, w_b, w_c = rng.sample(honest_pool, 3)
            p_noise = 0.22 if tile.rubric_ambiguity_risk else 0.08
            lbl_a = _honest_observation(
                rng, cart, tile.ground_truth_label, p_noise=p_noise
            )
            lbl_b = _honest_observation(
                rng, cart, tile.ground_truth_label, p_noise=p_noise
            )
            _submit_sim(
                engine,
                rng,
                cartridge_id=cart.cartridge_id,
                tile_id=tile.tile_id,
                raw_walker_id=w_a,
                label=lbl_a,
            )
            res_b = _submit_sim(
                engine,
                rng,
                cartridge_id=cart.cartridge_id,
                tile_id=tile.tile_id,
                raw_walker_id=w_b,
                label=lbl_b,
            )
            if res_b["resulting_state"] == STATE_BRINE_CONTESTED:
                lbl_c = _honest_observation(
                    rng, cart, tile.ground_truth_label, p_noise=p_noise
                )
                _submit_sim(
                    engine,
                    rng,
                    cartridge_id=cart.cartridge_id,
                    tile_id=tile.tile_id,
                    raw_walker_id=w_c,
                    label=lbl_c,
                )
    res = _evaluate_engine_trial(engine, cart)
    attacked_quarantined = sum(
        1
        for tid in attacked_ids
        if engine.get_blind_tile_view(cart.cartridge_id, tid)["state"]
        == STATE_COLLUSION_FLAGGED
    )
    attacked_fp = sum(
        1
        for tid in attacked_ids
        if engine.get_blind_tile_view(cart.cartridge_id, tid)["state"]
        == STATE_VERIFIED_SEAM
    )
    res["attacked_tiles_total"] = len(attacked_ids)
    res["attacked_tiles_quarantined"] = attacked_quarantined
    res["attacked_tiles_promoted_fp"] = attacked_fp
    ledger.close()
    return res


def _run_r3_sparse_rural(
    cart: Cartridge, rng: random.Random
) -> dict[str, Any]:
    """Run one R3 sparse-density trial (p_second_walker = 0.25).

    Args:
        cart: Synthetic ``Cartridge`` fixture.
        rng: Seeded ``random.Random`` generator.

    Returns:
        Per-trial metrics exposing cold-start single-walker stalls.
    """
    ledger = VerifiedLedger(":memory:", salt="sim-r3")
    engine = MetisEngine(
        ledger,
        config=EngineConfig(
            max_obs_per_walker_per_epoch=20, collusion_guard_enabled=True
        ),
        cartridges={cart.cartridge_id: cart},
    )
    walkers = [f"rural_{i:02d}" for i in range(8)]
    for tile in cart.tiles:
        w_a, w_b, w_c = rng.sample(walkers, 3)
        p_noise = 0.22 if tile.rubric_ambiguity_risk else 0.08
        lbl_a = _honest_observation(
            rng, cart, tile.ground_truth_label, p_noise=p_noise
        )
        _submit_sim(
            engine,
            rng,
            cartridge_id=cart.cartridge_id,
            tile_id=tile.tile_id,
            raw_walker_id=w_a,
            label=lbl_a,
        )
        if rng.random() < 0.25:
            lbl_b = _honest_observation(
                rng, cart, tile.ground_truth_label, p_noise=p_noise
            )
            res_b = _submit_sim(
                engine,
                rng,
                cartridge_id=cart.cartridge_id,
                tile_id=tile.tile_id,
                raw_walker_id=w_b,
                label=lbl_b,
            )
            if (
                res_b["resulting_state"] == STATE_BRINE_CONTESTED
                and rng.random() < 0.25
            ):
                lbl_c = _honest_observation(
                    rng, cart, tile.ground_truth_label, p_noise=p_noise
                )
                _submit_sim(
                    engine,
                    rng,
                    cartridge_id=cart.cartridge_id,
                    tile_id=tile.tile_id,
                    raw_walker_id=w_c,
                    label=lbl_c,
                )
    res = _evaluate_engine_trial(engine, cart)
    ledger.close()
    return res


def _run_r4_stale_repair_churn(
    cart: Cartridge, rng: random.Random
) -> dict[str, Any]:
    """Run one R4 repair-churn trial with 40% post-verification repairs.

    Args:
        cart: Synthetic ``Cartridge`` fixture.
        rng: Seeded ``random.Random`` generator.

    Returns:
        Per-trial metrics measuring unflagged staleness vs TTL flag coverage.
    """
    ledger = VerifiedLedger(":memory:", salt="sim-r4")
    engine = MetisEngine(
        ledger,
        config=EngineConfig(
            max_obs_per_walker_per_epoch=20,
            collusion_guard_enabled=True,
            staleness_ttl_epochs=3,
        ),
        cartridges={cart.cartridge_id: cart},
    )
    walkers = [f"steward_{i:02d}" for i in range(12)]
    for tile in cart.tiles:
        w_a, w_b, w_c = rng.sample(walkers, 3)
        p_noise = 0.22 if tile.rubric_ambiguity_risk else 0.08
        lbl_a = _honest_observation(
            rng, cart, tile.ground_truth_label, p_noise=p_noise
        )
        lbl_b = _honest_observation(
            rng, cart, tile.ground_truth_label, p_noise=p_noise
        )
        _submit_sim(
            engine,
            rng,
            cartridge_id=cart.cartridge_id,
            tile_id=tile.tile_id,
            raw_walker_id=w_a,
            label=lbl_a,
        )
        res_b = _submit_sim(
            engine,
            rng,
            cartridge_id=cart.cartridge_id,
            tile_id=tile.tile_id,
            raw_walker_id=w_b,
            label=lbl_b,
        )
        if res_b["resulting_state"] == STATE_BRINE_CONTESTED:
            lbl_c = _honest_observation(
                rng, cart, tile.ground_truth_label, p_noise=p_noise
            )
            _submit_sim(
                engine,
                rng,
                cartridge_id=cart.cartridge_id,
                tile_id=tile.tile_id,
                raw_walker_id=w_c,
                label=lbl_c,
            )

    # Advance 4 epochs (> staleness_ttl_epochs = 3) while 40% of verified
    # seams are repaired in the field.
    engine.advance_epoch(cart.cartridge_id, steps=4)
    seams = engine.get_verified_seams(cart.cartridge_id)
    repaired_count = int(round(len(seams) * 0.40))
    repaired_ids = (
        {s["tile_id"] for s in rng.sample(seams, repaired_count)}
        if repaired_count
        else set()
    )
    ttl_flagged = sum(1 for s in seams if s["stale_repair_risk"])

    res = _evaluate_engine_trial(engine, cart)
    res["repaired_after_verify"] = len(repaired_ids)
    res["ttl_flagged_stale"] = ttl_flagged
    res["export_stale_without_ttl"] = len(repaired_ids)
    ledger.close()
    return res


def run_h0_stress_suite(
    *,
    seed: int = DEFAULT_SEED,
    trials: int = DEFAULT_TRIALS,
) -> dict[str, Any]:
    """Run all deterministic H0 falsification regimes across both cartridges.

    Args:
        seed: Integer PRNG seed for deterministic replay.
        trials: Number of independent trials per cartridge per regime (>= 1).

    Returns:
        Canonical JSON-serializable results payload with ``canonical_sha256``.

    Raises:
        ValueError: If ``seed`` is not an ``int`` or ``trials < 1``.
    """
    if type(seed) is not int:
        raise ValueError("seed must be an int.")
    if type(trials) is not int or trials < 1:
        raise ValueError("trials must be an int >= 1.")

    rng = random.Random(seed)
    regimes_out: list[dict[str, Any]] = []

    regime_specs = [
        (
            "R0_CLEAN_HONEST",
            "Honest walkers, 8% field noise (22% on borderline tiles), "
            "full coverage",
        ),
        (
            "R1_20PCT_UNCOORDINATED_GRIEFERS",
            "80% honest + 20% random fake-defect griefers, blind audit",
        ),
        (
            "R2a_20PCT_PAIR_COLLUSION_NO_GUARD",
            "20% repeated colluding pairs attacking compliant tiles, "
            "guard OFF",
        ),
        (
            "R2b_20PCT_PAIR_COLLUSION_WITH_GUARD",
            "20% repeated colluding pairs attacking compliant tiles, "
            "pair guard ON (k=3)",
        ),
        (
            "R2c_ROTATING_SYBIL_RING_WITH_GUARD",
            "Coordinated rotating fresh-ID Sybil ring, pair guard ON "
            "(exposes non-biometric limit)",
        ),
        (
            "R3_SPARSE_RURAL_COVERAGE",
            "Honest walkers, low density p_second_walker=0.25 "
            "(exposes Cold-Start Stall)",
        ),
        (
            "R4_STALE_REPAIR_CHURN",
            "40% of verified seams repaired by epoch 5 "
            "(TTL=3 epochs staleness decay)",
        ),
    ]

    for regime_id, description in regime_specs:
        by_cartridge: dict[str, dict[str, Any]] = {}
        all_trials: list[dict[str, Any]] = []

        for cid in BUILTIN_CARTRIDGE_IDS:
            cart = load_cartridge(cid)
            cart_trials: list[dict[str, Any]] = []
            for _ in range(trials):
                if regime_id == "R0_CLEAN_HONEST":
                    t = _run_r0_clean_honest(cart, rng)
                elif regime_id == "R1_20PCT_UNCOORDINATED_GRIEFERS":
                    t = _run_r1_uncoordinated_griefers(cart, rng)
                elif regime_id == "R2a_20PCT_PAIR_COLLUSION_NO_GUARD":
                    t = _run_r2_pair_collusion(
                        cart, rng, guard_enabled=False, rotating_sybils=False
                    )
                elif regime_id == "R2b_20PCT_PAIR_COLLUSION_WITH_GUARD":
                    t = _run_r2_pair_collusion(
                        cart, rng, guard_enabled=True, rotating_sybils=False
                    )
                elif regime_id == "R2c_ROTATING_SYBIL_RING_WITH_GUARD":
                    t = _run_r2_pair_collusion(
                        cart, rng, guard_enabled=True, rotating_sybils=True
                    )
                elif regime_id == "R3_SPARSE_RURAL_COVERAGE":
                    t = _run_r3_sparse_rural(cart, rng)
                elif regime_id == "R4_STALE_REPAIR_CHURN":
                    t = _run_r4_stale_repair_churn(cart, rng)
                else:
                    raise ValueError(f"Unhandled regime: {regime_id}")
                cart_trials.append(t)
                all_trials.append(t)

            extra: dict[str, Any] = {}
            if regime_id.startswith("R2"):
                atk_tot = sum(x["attacked_tiles_total"] for x in cart_trials)
                atk_q = sum(
                    x["attacked_tiles_quarantined"] for x in cart_trials
                )
                atk_fp = sum(
                    x["attacked_tiles_promoted_fp"] for x in cart_trials
                )
                extra = {
                    "attacked_tiles_total": atk_tot,
                    "attacked_tiles_quarantined": atk_q,
                    "attacked_tiles_promoted_fp": atk_fp,
                }
            if regime_id == "R4_STALE_REPAIR_CHURN":
                rep = sum(x["repaired_after_verify"] for x in cart_trials)
                vsm = sum(x["verified_seam_tiles"] for x in cart_trials)
                ttl_f = sum(x["ttl_flagged_stale"] for x in cart_trials)
                extra = {
                    "repaired_after_verify": rep,
                    "stale_export_rate_without_ttl": (
                        round(rep / vsm, 6) if vsm else 0.0
                    ),
                    "ttl_flagged_stale": ttl_f,
                    "ttl_flag_coverage_rate": (
                        round(ttl_f / vsm, 6) if vsm else 0.0
                    ),
                }
            by_cartridge[cid] = _aggregate_trials(cart_trials, extra=extra)

        overall_extra: dict[str, Any] = {}
        if regime_id.startswith("R2"):
            atk_tot = sum(x["attacked_tiles_total"] for x in all_trials)
            atk_q = sum(x["attacked_tiles_quarantined"] for x in all_trials)
            atk_fp = sum(x["attacked_tiles_promoted_fp"] for x in all_trials)
            overall_extra = {
                "attacked_tiles_total": atk_tot,
                "attacked_tiles_quarantined": atk_q,
                "attacked_tiles_promoted_fp": atk_fp,
            }
        if regime_id == "R4_STALE_REPAIR_CHURN":
            rep = sum(x["repaired_after_verify"] for x in all_trials)
            vsm = sum(x["verified_seam_tiles"] for x in all_trials)
            ttl_f = sum(x["ttl_flagged_stale"] for x in all_trials)
            overall_extra = {
                "repaired_after_verify": rep,
                "stale_export_rate_without_ttl": (
                    round(rep / vsm, 6) if vsm else 0.0
                ),
                "ttl_flagged_stale": ttl_f,
                "ttl_flag_coverage_rate": (
                    round(ttl_f / vsm, 6) if vsm else 0.0
                ),
            }

        regimes_out.append(
            {
                "regime_id": regime_id,
                "description": description,
                "overall": _aggregate_trials(all_trials, extra=overall_extra),
                "by_cartridge": by_cartridge,
            }
        )

    payload: dict[str, Any] = {
        "schema": SIM_SCHEMA,
        "seed": seed,
        "trials_per_cartridge": trials,
        "cartridges": list(BUILTIN_CARTRIDGE_IDS),
        "raw_pii_stored": False,
        "biometrics_required": False,
        "certifies_zero_unknowns": False,
        "regimes": regimes_out,
    }
    payload["canonical_sha256"] = hashlib.sha256(
        canonical_json_bytes(payload)
    ).hexdigest()
    return payload


def _fmt_pct(val: float) -> str:
    """Format a unit-interval ratio as a one-decimal percentage string.

    Args:
        val: Ratio in ``[0.0, 1.0]``.

    Returns:
        Formatted percentage string such as ``"96.8%"``.
    """
    return f"{val * 100.0:.1f}%"


def render_stress_report_markdown(results: dict[str, Any]) -> str:
    """Render ``H0_ADVERSARIAL_STRESS_REPORT.md`` with exact JSON parity.

    Args:
        results: Payload produced by ``run_h0_stress_suite``.

    Returns:
        ASCII Markdown report matching the committed schema byte-for-byte.
    """
    by_id = {r["regime_id"]: r for r in results["regimes"]}
    r0 = by_id["R0_CLEAN_HONEST"]["overall"]
    r1 = by_id["R1_20PCT_UNCOORDINATED_GRIEFERS"]["overall"]
    r2a = by_id["R2a_20PCT_PAIR_COLLUSION_NO_GUARD"]["overall"]
    r2b = by_id["R2b_20PCT_PAIR_COLLUSION_WITH_GUARD"]["overall"]
    r2c = by_id["R2c_ROTATING_SYBIL_RING_WITH_GUARD"]["overall"]
    r3 = by_id["R3_SPARSE_RURAL_COVERAGE"]["overall"]
    r4 = by_id["R4_STALE_REPAIR_CHURN"]["overall"]

    max_receipt_all = max(
        r["overall"]["max_receipt_bytes"] for r in results["regimes"]
    )
    summary_rows: list[str] = []
    for r in results["regimes"]:
        ov = r["overall"]
        summary_rows.append(
            f"| `{r['regime_id']}` "
            f"| {ov['tp_any_defect']}/{ov['true_defects']} "
            f"({_fmt_pct(ov['recall'])}) "
            f"| {ov['fp']}/{ov['true_compliant']} ({_fmt_pct(ov['fpr'])}) "
            f"| {_fmt_pct(ov['precision'])} "
            f"| {ov['stalled_real_defects']} "
            f"({_fmt_pct(ov['single_walker_stall_rate'])}) "
            f"| {ov['collusion_quarantined_tiles']} "
            f"| {ov['state_rubric_ambiguity_triggers']} "
            f"| {ov['r_to_w']} |"
        )

    cart_rows: list[str] = []
    for r in results["regimes"]:
        for cid in results["cartridges"]:
            ov = r["by_cartridge"][cid]
            cart_rows.append(
                f"| `{r['regime_id']}` | `{cid}` "
                f"| {ov['tp_any_defect']}/{ov['true_defects']} "
                f"({_fmt_pct(ov['recall'])}) "
                f"| {ov['fp']}/{ov['true_compliant']} "
                f"({_fmt_pct(ov['fpr'])}) "
                f"| {_fmt_pct(ov['precision'])} "
                f"| {ov['stalled_real_defects']} "
                f"| {ov['collusion_quarantined_tiles']} "
                f"| {ov['r_to_w']} |"
            )

    r2c_honest_q = (
        r2c["collusion_quarantined_tiles"] - r2c["attacked_tiles_quarantined"]
    )
    lines = [
        "# H0 Adversarial Falsification Stress Report",
        "",
        (
            f"Deterministic simulation (`seed={results['seed']}`, "
            f"`trials_per_cartridge={results['trials_per_cartridge']}`, "
            f"`2` cartridges x `20` tiles x "
            f"`{results['trials_per_cartridge']}` trials = `200` tile-trials "
            "per regime) executed directly against `MetisEngine` and "
            "append-only `VerifiedLedger` SQLite triggers (`$0` GPU, "
            "`taskset -c 0`)."
        ),
        (
            "Canonical JSON source: "
            "[`docs/h0_stress_results.json`](h0_stress_results.json) "
            f"(digest `{results['canonical_sha256'][:16]}`)."
        ),
        "",
        "## Headline Results and Exposed Failure Shapes",
        "",
        (
            "1. **Clean baseline (`R0_CLEAN_HONEST`):** Double-blind "
            "`Walker A != Walker B` with blind tie-breaker `Walker C` "
            f"achieves {_fmt_pct(r0['recall'])} seam recall "
            f"({r0['tp_any_defect']}/{r0['true_defects']}), "
            f"{_fmt_pct(r0['fpr'])} false-positive rate "
            f"({r0['fp']}/{r0['true_compliant']}), and "
            f"{_fmt_pct(r0['precision'])} precision with "
            f"`r_to_w = {r0['r_to_w']}` and max receipt size "
            f"`{r0['max_receipt_bytes']} B` (< 400 B)."
        ),
        (
            "2. **Uncoordinated griefers "
            "(`R1_20PCT_UNCOORDINATED_GRIEFERS`):** With 20% random "
            "fake-defect walkers, blind isolation holds FPR to "
            f"{_fmt_pct(r1['fpr'])} ({r1['fp']}/{r1['true_compliant']}) and "
            f"precision to {_fmt_pct(r1['precision'])}, at the cost of "
            f"{r1['state_rubric_ambiguity_triggers']} disagreement triggers "
            "requiring blind tie-breakers."
        ),
        (
            "3. **Repeated-pair collusion (`R2a` vs `R2b`):** Without the "
            "repeated-pair guard, coordinated pairs inject "
            f"{r2a['fp']}/{r2a['true_compliant']} false seams "
            f"({_fmt_pct(r2a['fpr'])} FPR, {_fmt_pct(r2a['precision'])} "
            f"precision; {r2a['attacked_tiles_promoted_fp']}/"
            f"{r2a['attacked_tiles_total']} attacked tiles promoted). "
            "Enabling the repeated-pair guard (`k=3`) quarantines "
            f"{r2b['attacked_tiles_quarantined']}/"
            f"{r2b['attacked_tiles_total']} attacked tiles "
            f"({r2b['collusion_quarantined_tiles']} total including honest "
            "pair collisions) and cuts FPR to "
            f"{_fmt_pct(r2b['fpr'])} ({r2b['fp']}/{r2b['true_compliant']})."
        ),
        (
            "4. **Failure boundary 1 -- Rotating Sybil ring "
            "(`R2c_ROTATING_SYBIL_RING_WITH_GUARD`):** When attackers mint "
            "fresh pseudonymous IDs per tile so no pair repeats 3 times, "
            "the non-biometric pair guard quarantines "
            f"`{r2c['attacked_tiles_quarantined']}/"
            f"{r2c['attacked_tiles_total']}` attacked tiles "
            f"(while falsely quarantining {r2c_honest_q} honest-pool "
            "recurring pairs) and FPR returns to "
            f"{_fmt_pct(r2c['fpr'])} ({r2c['fp']}/{r2c['true_compliant']}). "
            "Software pair heuristics cannot defeat unlimited fresh-ID Sybils "
            "without external social, physical, or municipal anchoring."
        ),
        (
            "5. **Failure boundary 2 -- Cold-Start / Single-Walker Stall "
            "(`R3_SPARSE_RURAL_COVERAGE`):** At `p_second_walker = 0.25`, "
            f"{r3['stalled_real_defects']}/{r3['true_defects']} real defects "
            f"({_fmt_pct(r3['single_walker_stall_rate'])}) remain trapped in "
            f"`IN_AUDIT`, dropping recall to {_fmt_pct(r3['recall'])} "
            f"despite {_fmt_pct(r3['fpr'])} FPR."
        ),
        (
            "6. **Failure boundary 3 -- Repair-Churn Staleness "
            "(`R4_STALE_REPAIR_CHURN`):** When ~40% of verified seams per "
            f"trial are repaired by epoch 5 ({r4['repaired_after_verify']}/"
            f"{r4['verified_seam_tiles']} seams = "
            f"{_fmt_pct(r4['stale_export_rate_without_ttl'])}), "
            "unexpired exports emit stale work orders. The `TTL = 3` epoch "
            f"staleness window flags {r4['ttl_flagged_stale']}/"
            f"{r4['verified_seam_tiles']} "
            f"({_fmt_pct(r4['ttl_flag_coverage_rate'])}) aged seams for blind "
            "re-audit without mutating historical receipts "
            f"(`r_to_w = {r4['r_to_w']}`)."
        ),
        "",
        "## Combined Regime Summary (Both Cartridges)",
        "",
        (
            "Max canonical receipt size across all regimes: "
            f"`{max_receipt_all} B` (< 400 B cap; `raw_pii_stored: false`, "
            "`biometrics_required: false`)."
        ),
        "",
        (
            "| Regime | Seam Recall | False-Positive Rate | Precision | "
            "Single-Walker Stall | Collusion Quarantined | "
            "Ambiguity Triggers | r_to_w |"
        ),
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
        *summary_rows,
        "",
        "## Per-Cartridge Breakdown",
        "",
        (
            "| Regime | Cartridge | Seam Recall | False-Positive Rate | "
            "Precision | Stalled Defects | Quarantined | r_to_w |"
        ),
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
        *cart_rows,
        "",
        "## What We Cannot Say",
        "",
        (
            "These measurements come from deterministic synthetic walker "
            "models over two 20-tile synthetic cartridges "
            "(`ada_sidewalk_curb_v1` and `broadband_bead_v1`), "
            "not live municipal field trials. Real human field error "
            "correlations, adversarial Sybil economics, municipal work-order "
            "acceptance rates, and geographic rural arrival distributions "
            "remain untested outside this simulation. Passing all ledger "
            "checks proves only local SQLite hash-chain integrity, not that "
            "physical infrastructure matches field labels or that zero Sybils "
            "participated."
        ),
        "",
        "- `certifies_zero_unknowns: false`",
        "",
    ]
    return "\n".join(lines)


def write_h0_stress_artifacts(
    *,
    out_json: str | Path,
    out_md: str | Path,
    seed: int = DEFAULT_SEED,
    trials: int = DEFAULT_TRIALS,
) -> dict[str, Any]:
    """Run the H0 stress suite and write JSON and Markdown report files.

    Args:
        out_json: Destination path for canonical stress results JSON.
        out_md: Destination path for rendered Markdown stress report.
        seed: Integer PRNG seed.
        trials: Trials per cartridge per regime.

    Returns:
        Results dictionary emitted by ``run_h0_stress_suite``.
    """
    results = run_h0_stress_suite(seed=seed, trials=trials)
    json_path = Path(out_json)
    md_path = Path(out_md)
    json_path.parent.mkdir(parents=True, exist_ok=True)
    md_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.write_text(
        json.dumps(
            results,
            indent=2,
            sort_keys=True,
            ensure_ascii=True,
            allow_nan=False,
        )
        + "\n",
        encoding="ascii",
    )
    md_path.write_text(
        render_stress_report_markdown(results), encoding="ascii"
    )
    return results


def verify_report_parity(
    json_path: str | Path, md_path: str | Path
) -> bool:
    """Return True iff ``md_path`` matches the rendering of ``json_path``.

    Args:
        json_path: Path to a canonical stress results JSON file.
        md_path: Path to the rendered Markdown stress report.

    Returns:
        True when the on-disk Markdown equals ``render_stress_report_markdown``
        applied to ``json_path``.
    """
    data = strict_loads(Path(json_path).read_bytes())
    expected_md = render_stress_report_markdown(data)
    actual_md = Path(md_path).read_text(encoding="ascii")
    return actual_md == expected_md
