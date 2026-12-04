"""Pure rule tests for the two-lens dispute workflow.

These tests need no PostgreSQL or Redis: they exercise the domain engine that
implements the shift handoff rules (paired rate comparison, tie/missing
pending, three-per-lens block packing, closure consistency and basis freezing).
"""
import pytest

from src.domain import disputes as d
from src.domain.algorithm import evaluate
from src.domain.contract import Parameters
from src.domain.fixture import sample_rows


# ---------------------------------------------------------------------------
# Fixtures / builders
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def run_context():
    rows = sample_rows()
    result = evaluate(rows, Parameters())
    return rows, result


def evidence_item(key, lens, ref_key, *, correct, phase="balanced", predicted=None, peak=0.92):
    return {
        "evidence_key": key,
        "source": "backfill",
        "lens": lens,
        "shift_name": "shift-99",
        "phase": phase,
        "ref_key": ref_key,
        "readings": {"lip_c": 40, "base_c": 40, "pocket_c": 40, "reference_c": 40},
        "predicted": predicted or (phase if correct else "lip_bias"),
        "peak": peak,
        "margin": 0.5,
        "correct": correct,
    }


def paired_evidence(groups, lenses=("lens_a", "lens_b")):
    """groups: list of (ref_key, {lens: (correct, phase)})."""
    items = []
    for ref_key, outcomes in groups:
        for lens in lenses:
            correct, phase = outcomes[lens]
            items.append(evidence_item(
                f"{ref_key}-{lens}", lens, ref_key, correct=correct, phase=phase))
    return items


def candidate(case_key, lens, peak=0.9, obs_id=None):
    return {
        "case_key": case_key,
        "mold": case_key,
        "winner_lens": lens,
        "urgency": (0, 0, peak, obs_id or case_key),
        "winner_observation_id": obs_id or f"obs-{case_key}",
        "reference_similarity": peak,
        "point_check": "reference_plate",
    }


# ---------------------------------------------------------------------------
# Dispute extraction on the seeded demo
# ---------------------------------------------------------------------------

def test_demo_dataset_yields_36_two_lens_disputes(run_context):
    rows, result = run_context
    cases = d.extract_disputes(result["records"], rows)
    assert len(cases) == 36
    for case in cases:
        assert len(case["observations"]) == 2
        assert len({o["lens"] for o in case["observations"]}) == 2
        assert len({o["rbf_phase"] for o in case["observations"]}) == 2
        # Initial readings are snapshotted for read-back.
        for snap in case["observations"]:
            assert set(snap["readings"]) == {"lip_c", "base_c", "pocket_c", "reference_c"}


def test_original_holdout_has_no_cross_lens_pairs(run_context):
    """The fixture confounds lens with coupon condition, so the original
    holdout calibration cannot compare two lenses on the same reference
    setup -> every dispute is 缺证 pending until paired photos are补录."""
    rows, result = run_context
    holdout = result["diagnostics"]["holdout_shifts"]
    evidence = d.holdout_evidence(result["records"], rows, holdout)
    rates = d.rate_stats(evidence)
    # Each lens is validated only on its own assigned condition, perfectly.
    assert {lens: stat["errors"] for lens, stat in rates.items()} == {
        "spot_35mm": 0, "close_18mm": 0, "spot_50mm": 0}
    cases = d.extract_disputes(result["records"], rows)
    ornament_01 = next(c for c in cases if c["mold"] == "ornament-01")
    decision = d.decide_winner(ornament_01, evidence)
    assert decision["decidable"] is False
    assert decision["reason"] == d.REASON_MISSING
    assert decision["winner_lens"] is None


# ---------------------------------------------------------------------------
# Rate comparison / tie / missing evidence
# ---------------------------------------------------------------------------

def test_equal_paired_rates_is_tie():
    case = {"mold": "m1", "lenses": ["lens_a", "lens_b"], "observations": []}
    evidence = paired_evidence([
        ("g1", {"lens_a": (True, "balanced"), "lens_b": (False, "balanced")}),
        ("g2", {"lens_a": (False, "balanced"), "lens_b": (True, "balanced")}),
    ])
    decision = d.decide_winner(case, evidence)
    assert decision["decidable"] is False
    assert decision["reason"] == d.REASON_TIE
    assert set(decision["tied_lenses"]) == {"lens_a", "lens_b"}


def test_strictly_more_accurate_lens_wins_and_basis_is_kept():
    case = {"mold": "m1", "lenses": ["lens_a", "lens_b"], "observations": []}
    evidence = paired_evidence([
        ("g1", {"lens_a": (False, "balanced"), "lens_b": (True, "balanced")}),
        ("g2", {"lens_a": (False, "pocket_warm"), "lens_b": (True, "pocket_warm")}),
        ("g3", {"lens_a": (True, "lip_bias"), "lens_b": (True, "lip_bias")}),
    ])
    decision = d.decide_winner(case, evidence)
    assert decision["decidable"] is True
    assert decision["reason"] == d.REASON_ADVANTAGE
    assert decision["winner_lens"] == "lens_b"
    paired = decision["paired_rates"]
    assert (paired["lens_a"]["errors"], paired["lens_a"]["total"]) == (2, 3)
    assert (paired["lens_b"]["errors"], paired["lens_b"]["total"]) == (0, 3)
    # The reference-photo basis is the exact paired evidence set.
    basis_keys = {b["evidence_key"] for b in decision["basis"]}
    assert basis_keys == {f"g{i}-{lens}" for i in range(1, 4)
                          for lens in ("lens_a", "lens_b")}


def test_missing_one_lens_evidence_is_pending():
    case = {"mold": "m1", "lenses": ["lens_a", "lens_b"], "observations": []}
    evidence = [evidence_item("g1-lens_a", "lens_a", "g1", correct=True)]
    decision = d.decide_winner(case, evidence)
    assert decision["reason"] == d.REASON_MISSING


def test_explicit_pair_id_groups_simultaneous_shots():
    assert d.reference_key("s1", "balanced", pair_id="capture-7") == "pair:capture-7"
    assert d.reference_key("s1", "balanced") == "shift:s1:balanced"


# ---------------------------------------------------------------------------
# Block packing
# ---------------------------------------------------------------------------

def test_each_block_is_same_lens_and_at_most_three():
    candidates = [candidate(f"m{i}", "lens_a", peak=0.5 + i * 0.01) for i in range(7)]
    plan = d.pack_blocks(candidates, capacity=3)
    assert plan["issued_blocks"] == 3
    assert plan["placed_molds"] == 7
    for block in plan["blocks"]:
        assert block["lens"] == "lens_a"
        assert len(block["checks"]) <= 3
        assert all(check["mold"].startswith("m") for check in block["checks"])
    assert sorted(b["block_no"] for b in plan["blocks"]) == [1, 2, 3]


def test_packing_maximizes_dispute_count_under_tight_capacity():
    # One urgent singleton for A vs twelve strong candidates for B.
    candidates = [candidate("a1", "lens_a", peak=0.001)]
    candidates += [candidate(f"b{i:02d}", "lens_b", peak=0.9) for i in range(12)]
    plan = d.pack_blocks(candidates, capacity=2)
    # Two full B chunks place 6 disputes; the partial A tail loses the count race.
    assert plan["placed_molds"] == 6
    assert all(block["lens"] == "lens_b" for block in plan["blocks"])
    assert plan["waiting_case_keys"] == [
        "a1", *[f"b{i:02d}" for i in range(6, 12)]
    ]


def test_packing_zero_capacity_is_empty():
    plan = d.pack_blocks([candidate("m1", "lens_a")], capacity=0)
    assert plan["issued_blocks"] == 0
    assert plan["blocks"] == []
    assert plan["placed_molds"] == 0
    assert plan["waiting_case_keys"] == ["m1"]


def test_packing_orders_urgent_lens_first():
    candidates = [candidate(f"a{i}", "lens_a", peak=0.99) for i in range(3)]
    candidates += [candidate(f"b{i}", "lens_b", peak=0.001) for i in range(3)]
    plan = d.pack_blocks(candidates, capacity=2)
    # lens_b has the most urgent head (near-zero similarity) -> block 1 is lens_b.
    assert plan["blocks"][0]["lens"] == "lens_b"
    assert plan["blocks"][1]["lens"] == "lens_a"


# ---------------------------------------------------------------------------
# Retest closure rule
# ---------------------------------------------------------------------------

def test_closure_requires_winner_retest_to_match_initial():
    initial = [
        {"lens": "lens_a", "rbf_phase": "pocket_warm"},
        {"lens": "lens_b", "rbf_phase": "balanced"},
    ]
    good = {"predicted": "pocket_warm", "peak": 0.95, "margin": 0.8}
    bad = {"predicted": "balanced", "peak": 0.95, "margin": 0.8}
    assert d.reconcile_retest(initial, "lens_a", good)["consistent"] is True
    verdict = d.reconcile_retest(initial, "lens_a", bad)
    assert verdict["consistent"] is False
    assert verdict["initial_phase"] == "pocket_warm"
    assert verdict["retest_phase"] == "balanced"


def test_classify_backfill_readings_matches_run_mapping(run_context):
    rows, result = run_context
    centers = result["diagnostics"]["fitted_centers"]
    sigma = result["diagnostics"]["sigma"]
    # Nominal pocket_warm contrasts (0, 7, 3.5) with a consistent temperature set.
    readings = {"lip_c": 40.0, "base_c": 40.0, "pocket_c": 47.0, "reference_c": 38.8333}
    classification = d.classify_readings(readings, centers, sigma)
    assert classification["predicted"] == "pocket_warm"
    assert d.is_correct_forecast("pocket_warm", classification) is True


# ---------------------------------------------------------------------------
# End-to-end rule sequence at the engine level
# ---------------------------------------------------------------------------

def test_full_rule_sequence_backfill_claim_closure():
    case = {
        "mold": "ornament-x",
        "lenses": ["lens_a", "lens_b"],
        "observations": [
            {"observation_id": "o-a", "lens": "lens_a", "rbf_phase": "balanced",
             "rbf_peak": 0.9, "margin": 0.8},
            {"observation_id": "o-b", "lens": "lens_b", "rbf_phase": "pocket_warm",
             "rbf_peak": 0.9, "margin": 0.8},
        ],
    }
    # Before backfill: no paired evidence -> pending.
    assert d.decide_winner(case, [])["reason"] == d.REASON_MISSING

    # Paired backfill shows lens_a makes errors, lens_b is accurate.
    evidence = paired_evidence([
        ("p1", {"lens_a": (False, "balanced"), "lens_b": (True, "balanced")}),
        ("p2", {"lens_a": (False, "pocket_warm"), "lens_b": (True, "pocket_warm")}),
        ("p3", {"lens_a": (True, "lip_bias"), "lens_b": (True, "lip_bias")}),
    ])
    decision = d.decide_winner(case, evidence)
    assert decision["winner_lens"] == "lens_b"

    candidate = d.build_candidate(case, decision)
    plan = d.pack_blocks([candidate], capacity=1)
    assert plan["issued_blocks"] == 1 and plan["blocks"][0]["lens"] == "lens_b"

    # The accurate lens retests and reproduces its initial condition -> close.
    retest = {"predicted": "pocket_warm", "peak": 0.91, "margin": 0.7}
    verdict = d.reconcile_retest(case["observations"], "lens_b", retest)
    assert verdict["consistent"] is True
