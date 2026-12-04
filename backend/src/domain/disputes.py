"""Two-lens dispute resolution, lens error calibration and block packing.

This module is the pure rules core of the wax-mold handoff workflow.  It has
no database or HTTP dependencies so the scheduling and closure rules can be
reasoned about (and unit tested) directly.

Business rules (shift handoff spec):

* When two lenses judge the same wax mold as different reference conditions
  the mold becomes a dispute case.
* Lens misjudgment rates are compared on the *paired* held-out reference
  photos (same reference setup shot by every lens in the pair).  The strictly
  more accurate lens is chosen for the repeat measurement.  Equal rates or
  missing paired evidence leave the case ``pending`` (待查).
* One calibration block serves exactly one lens and at most three molds.
  Blocks are packed so the number of scheduled dispute items is maximal;
  urgency only breaks ties between equal-size chunks.
* A claim freezes the calibration version it was issued under.  A backfill
  commits a new version; transaction commit order decides whether a claim
  uses the original or the new rates (the service layer serializes the two
  transactions on a per-run lock).
* A case closes only when the chosen lens's retest classification equals
  that lens's initial classification.  Closed cases keep their accepted
  reading and the reference-photo basis forever.
"""
from collections import defaultdict
from math import isfinite

import numpy as np

from src.domain.signatures import NOMINAL, TOLERANCE, contrasts, transform

# One calibration block = one lens reference-plate reset, at most three molds.
BLOCK_ITEMS_PER_LENS = 3

# Case lifecycle.
STATUS_PENDING = "pending"                # 待查：平手或缺证
STATUS_WAITING_BLOCK = "waiting_block"    # 已选出较准镜头，但预算不足，等余块重排
STATUS_SCHEDULED = "scheduled"            # 已领块，等待较准镜头复测
STATUS_CLOSED = "closed"                  # 结案：复测与初判一致
STATUS_MISMATCH = "mismatch"              # 复测与初判不一致，未结，可随余块重排

OPEN_STATUSES = {
    STATUS_PENDING,
    STATUS_WAITING_BLOCK,
    STATUS_SCHEDULED,
    STATUS_MISMATCH,
}
# Cases that a new claim may (re)schedule.  A case already sitting in an
# issued block is waiting for its retest and must not be double-booked.
RESCHEDULABLE_STATUSES = {
    STATUS_PENDING,
    STATUS_WAITING_BLOCK,
    STATUS_MISMATCH,
}

REASON_ADVANTAGE = "accuracy_advantage"
REASON_TIE = "rate_tie"
REASON_MISSING = "missing_reference_evidence"

PHASES = tuple(NOMINAL)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def readings_tuple(readings):
    """Accept either a mapping or a 4-tuple of (lip, base, pocket, reference)."""
    if isinstance(readings, dict):
        return (
            float(readings["lip_c"]), float(readings["base_c"]),
            float(readings["pocket_c"]), float(readings["reference_c"]),
        )
    lip, base, pocket, reference = readings
    return float(lip), float(base), float(pocket), float(reference)


def classify_readings(readings, centers, sigma):
    """Run the project RBF mapping for one four-point observation.

    Mirrors :func:`src.domain.algorithm.evaluate` so backfilled reference
    photos and retest readings are scored exactly like the run's records.
    """
    vector = np.array(contrasts({
        "lip_c": readings_tuple(readings)[0],
        "base_c": readings_tuple(readings)[1],
        "pocket_c": readings_tuple(readings)[2],
        "reference_c": readings_tuple(readings)[3],
    }), dtype=float)
    centers_array = np.asarray(centers, dtype=float)
    mapped = transform(vector[None, :], centers_array, float(sigma))[0]
    rank = np.argsort(-mapped, kind="stable")
    nearest = PHASES[int(rank[0])]
    peak = float(mapped[rank[0]])
    runner_up = float(mapped[rank[1]]) if len(rank) > 1 else 0.0
    return {
        "predicted": nearest,
        "peak": round(peak, 8),
        "margin": round(peak - runner_up, 8),
    }


def is_correct_forecast(phase_label, classification):
    """Same acceptance criterion as the run holdout metric."""
    return bool(
        phase_label in NOMINAL
        and classification["predicted"] == phase_label
        and classification["peak"] >= 0.15
    )


def urgency_key(snapshot):
    """Ordering key copied from ``handoff._rank`` (lower = more urgent)."""
    peak = float(snapshot.get("rbf_peak", 0.0))
    margin = float(snapshot.get("margin", 0.0))
    return (int(peak < 0.15), int(margin < 0.1), peak, str(snapshot.get("observation_id", "")))


def reference_key(shift_name, phase, pair_id=None, coupon_id=None):
    """Group simultaneous / same-setup reference shots across lenses.

    Explicit ``pair_id`` (两镜同拍的一次拍摄) wins.  Otherwise shots of the
    same shift + reference condition are treated as the paired coupon set.
    """
    if pair_id:
        return f"pair:{pair_id}"
    if coupon_id:
        return f"coupon:{shift_name}:{phase}:{coupon_id}"
    return f"shift:{shift_name}:{phase}"


# ---------------------------------------------------------------------------
# Dispute extraction
# ---------------------------------------------------------------------------

def _initial_snapshot(record, raw):
    return {
        "observation_id": record["id"],
        "lens": record["lens"],
        "shift_name": raw["shift_name"],
        "readings": {
            "lip_c": raw["lip_c"], "base_c": raw["base_c"],
            "pocket_c": raw["pocket_c"], "reference_c": raw["reference_c"],
        },
        "contrasts": {
            "lip_minus_base": round(raw["lip_c"] - raw["base_c"], 6),
            "pocket_minus_base": round(raw["pocket_c"] - raw["base_c"], 6),
            "surface_mean_minus_reference": round(
                (raw["lip_c"] + raw["base_c"] + raw["pocket_c"]) / 3 - raw["reference_c"], 6),
        },
        "rbf_phase": record["rbf_phase"],
        "rbf_peak": record["rbf_peak"],
        "margin": record["margin"],
        "point_check": record.get("point_check"),
        "review": bool(record.get("review")),
    }


def extract_disputes(records, rows):
    """Return one dispute draft per mold whose lenses disagree on condition.

    ``records`` are the run artifact records (with RBF fields) and ``rows``
    are the original imported observations.  Each returned case keeps the
    frozen initial judgment and four-point reading of every lens observation.
    """
    raw_by_id = {row["id"]: row for row in rows}
    by_mold = defaultdict(list)
    for record in records:
        raw = raw_by_id.get(record["id"])
        if raw is None or raw.get("phase") != "unlabeled":
            continue
        by_mold[record["mold"]].append((record, raw))
    cases = []
    for mold in sorted(by_mold):
        observations = sorted(
            (_initial_snapshot(record, raw) for record, raw in by_mold[mold]),
            key=lambda snap: (snap["lens"], snap["observation_id"]),
        )
        judged = {snap["rbf_phase"] for snap in observations}
        if len(observations) >= 2 and len(judged) >= 2:
            cases.append({
                "mold": mold,
                "lenses": [snap["lens"] for snap in observations],
                "observations": observations,
            })
    return cases


# ---------------------------------------------------------------------------
# Reference evidence and misjudgment rates
# ---------------------------------------------------------------------------

def holdout_evidence(records, rows, holdout_shifts):
    """Build the immutable original-calibration evidence (version 0)."""
    raw_by_id = {row["id"]: row for row in rows}
    holdout = set(holdout_shifts)
    evidence = []
    for record in records:
        raw = raw_by_id.get(record["id"])
        if raw is None or raw.get("phase") == "unlabeled":
            continue
        if raw["shift_name"] not in holdout:
            continue
        classification = {
            "predicted": record["rbf_phase"],
            "peak": record["rbf_peak"],
            "margin": record.get("margin", 0.0),
        }
        phase = raw["phase"]
        evidence.append({
            "evidence_key": f"holdout:{record['id']}",
            "source": "holdout",
            "lens": raw["lens"],
            "shift_name": raw["shift_name"],
            "phase": phase,
            "ref_key": reference_key(raw["shift_name"], phase),
            "readings": {
                "lip_c": raw["lip_c"], "base_c": raw["base_c"],
                "pocket_c": raw["pocket_c"], "reference_c": raw["reference_c"],
            },
            "predicted": classification["predicted"],
            "peak": classification["peak"],
            "margin": classification["margin"],
            "correct": is_correct_forecast(phase, classification),
        })
    return evidence


def score_backfill_photo(photo, centers, sigma):
    """Score one补录 reference photo with the run's fitted mapping."""
    classification = classify_readings(photo, centers, sigma)
    phase = photo["phase"]
    return {
        "evidence_key": photo.get("id") or "",
        "source": "backfill",
        "lens": photo["lens"],
        "shift_name": photo["shift_name"],
        "phase": phase,
        "ref_key": reference_key(
            photo["shift_name"], phase,
            pair_id=photo.get("pair_id"), coupon_id=photo.get("coupon_id"),
        ),
        "readings": {
            "lip_c": photo["lip_c"], "base_c": photo["base_c"],
            "pocket_c": photo["pocket_c"], "reference_c": photo["reference_c"],
        },
        "pair_id": photo.get("pair_id"),
        "coupon_id": photo.get("coupon_id"),
        "predicted": classification["predicted"],
        "peak": classification["peak"],
        "margin": classification["margin"],
        "correct": is_correct_forecast(phase, classification),
    }


def rate_stats(evidence):
    """Per-lens misjudgment statistics over the given evidence set."""
    stats = {}
    for item in evidence:
        lens = item["lens"]
        bucket = stats.setdefault(lens, {
            "lens": lens, "total": 0, "correct": 0, "errors": 0,
            "misjudgment_rate": 0.0, "evidence_ids": [],
        })
        bucket["total"] += 1
        bucket["correct"] += int(bool(item["correct"]))
        bucket["errors"] += int(not item["correct"])
        bucket["evidence_ids"].append(item["evidence_key"])
    for bucket in stats.values():
        bucket["misjudgment_rate"] = (
            bucket["errors"] / bucket["total"] if bucket["total"] else 0.0
        )
    return stats


def _fraction_equal(errors_a, total_a, errors_b, total_b):
    return errors_a * total_b == errors_b * total_a


def paired_comparison(case_lenses, evidence):
    """Compare the case lenses on shared reference setups.

    Returns ``(matched_keys, paired_stats)`` where ``paired_stats[lens]`` only
    counts evidence belonging to reference groups shot by every case lens.
    """
    wanted = set(case_lenses)
    groups = defaultdict(lambda: defaultdict(list))
    for item in evidence:
        if item["lens"] in wanted:
            groups[item["ref_key"]][item["lens"]].append(item)
    matched_keys = []
    paired_items = defaultdict(list)
    for ref_key, by_lens in sorted(groups.items()):
        if all(lens in by_lens for lens in wanted):
            matched_keys.append(ref_key)
            for lens in case_lenses:
                paired_items[lens].extend(by_lens[lens])
    paired_stats = {}
    for lens in case_lenses:
        items = paired_items.get(lens, [])
        errors = sum(1 for item in items if not item["correct"])
        paired_stats[lens] = {
            "lens": lens,
            "total": len(items),
            "errors": errors,
            "misjudgment_rate": (errors / len(items)) if items else None,
            "evidence_ids": [item["evidence_key"] for item in items],
        }
    return matched_keys, paired_stats


def decide_winner(case, evidence, global_rates=None):
    """Apply the accuracy/tie/missing-evidence rule to one dispute case.

    Returns a decision dict persisted on the case and frozen by a claim.
    """
    lenses = list(case["lenses"])
    global_rates = global_rates or rate_stats(evidence)
    matched_keys, paired = paired_comparison(lenses, evidence)

    if any(paired.get(lens, {}).get("total", 0) == 0 for lens in lenses) or not matched_keys:
        return {
            "decidable": False,
            "reason": REASON_MISSING,
            "winner_lens": None,
            "matched_reference_keys": matched_keys,
            "paired_rates": paired,
            "global_rates": {lens: global_rates.get(lens) for lens in lenses},
            "basis": _basis_items(evidence, paired),
        }

    # Exact fraction comparison so 0/9 vs 0/9 is a tie, never float noise.
    ranked = sorted(
        lenses,
        key=lambda lens: (
            paired[lens]["errors"] / paired[lens]["total"],
            lens,
        ),
    )
    best = ranked[0]
    best_stat = paired[best]
    tied = [
        lens for lens in lenses
        if _fraction_equal(
            paired[lens]["errors"], paired[lens]["total"],
            best_stat["errors"], best_stat["total"],
        )
    ]
    if len(tied) > 1:
        return {
            "decidable": False,
            "reason": REASON_TIE,
            "winner_lens": None,
            "tied_lenses": tied,
            "matched_reference_keys": matched_keys,
            "paired_rates": paired,
            "global_rates": {lens: global_rates.get(lens) for lens in lenses},
            "basis": _basis_items(evidence, paired),
        }

    return {
        "decidable": True,
        "reason": REASON_ADVANTAGE,
        "winner_lens": best,
        "matched_reference_keys": matched_keys,
        "paired_rates": paired,
        "global_rates": {lens: global_rates.get(lens) for lens in lenses},
        "basis": _basis_items(evidence, paired),
    }


def _basis_items(evidence, paired_stats):
    """Flatten the reference photos that back the pairwise comparison."""
    wanted_ids = set()
    for stat in paired_stats.values():
        wanted_ids.update(stat.get("evidence_ids", []))
    basis = []
    for item in evidence:
        if item["evidence_key"] in wanted_ids:
            basis.append({
                "evidence_key": item["evidence_key"],
                "source": item["source"],
                "lens": item["lens"],
                "shift_name": item["shift_name"],
                "phase": item["phase"],
                "ref_key": item["ref_key"],
                "predicted": item["predicted"],
                "peak": item["peak"],
                "correct": item["correct"],
                "readings": item["readings"],
            })
    basis.sort(key=lambda b: (b["ref_key"], b["lens"], b["evidence_key"]))
    return basis


# ---------------------------------------------------------------------------
# Block packing
# ---------------------------------------------------------------------------

def build_candidate(case_row, decision):
    """Shape a persisted/extracted case into a packing candidate."""
    winner = decision["winner_lens"]
    winner_snapshot = next(
        snap for snap in case_row["observations"] if snap["lens"] == winner
    )
    return {
        "case_key": case_row["mold"],
        "mold": case_row["mold"],
        "winner_lens": winner,
        "urgency": urgency_key(winner_snapshot),
        "winner_observation_id": winner_snapshot["observation_id"],
        "reference_similarity": winner_snapshot["rbf_peak"],
        "point_check": winner_snapshot.get("point_check") or "reference_plate",
    }


def pack_blocks(candidates, capacity):
    """Pack dispute candidates into same-lens blocks of at most three.

    Count maximization first ("尽量多排争议件"): candidates are partitioned
    per lens in urgency order into chunks of three; with ``capacity`` blocks
    available the largest chunks are chosen first, with urgency breaking ties
    between equal-size chunks.  Block numbering then follows the existing
    lens urgency ordering so the shop sees urgent lenses first.

    Returns a plan dict (no ids -- the service persists block rows).
    """
    capacity = max(0, int(capacity))
    queues = defaultdict(list)
    for candidate in candidates:
        queues[candidate["winner_lens"]].append(candidate)

    chunks = []
    lens_head = {}
    for lens, items in queues.items():
        items.sort(key=lambda c: c["urgency"])
        lens_head[lens] = items[0]["urgency"]
        for index, start in enumerate(range(0, len(items), BLOCK_ITEMS_PER_LENS)):
            group = items[start:start + BLOCK_ITEMS_PER_LENS]
            head = group[0]["urgency"]
            chunks.append({
                "lens": lens,
                "chunk_index": index,
                "checks": group,
                "size": len(group),
                # Largest chunks first; equal size -> most urgent head first.
                "select_key": (-len(group), head, lens, index),
            })

    chunks.sort(key=lambda chunk: chunk["select_key"])
    chosen = chunks[:capacity] if capacity else []
    chosen_keys = {id(chunk) for chunk in chosen}

    # Deterministic shop-facing block order: urgent lens first, then chunk.
    chosen.sort(key=lambda chunk: (lens_head[chunk["lens"]], chunk["lens"], chunk["chunk_index"]))

    blocks = []
    placed = []
    for block_no, chunk in enumerate(chosen, start=1):
        checks = []
        for candidate in chunk["checks"]:
            checks.append({
                "case_key": candidate["case_key"],
                "mold": candidate["mold"],
                "id": candidate["winner_observation_id"],
                "point_check": candidate["point_check"],
                "reference_similarity": candidate["reference_similarity"],
            })
            placed.append(candidate["case_key"])
        blocks.append({
            "block_no": block_no,
            "id": f"calibrate:{chunk['lens']}#{block_no}",
            "lens": chunk["lens"],
            "reference_setup": "verify_against_reference_coupon",
            "capacity_per_block": BLOCK_ITEMS_PER_LENS,
            "checks": checks,
        })

    placed_set = set(placed)
    waiting = [
        candidate["case_key"]
        for lens in sorted(queues)
        for candidate in queues[lens]
        if candidate["case_key"] not in placed_set
    ]
    return {
        "items": blocks,
        "blocks": blocks,
        "capacity_unit": "one_lens_setup_block",
        "capacity": capacity,
        "issued_blocks": len(blocks),
        "unused_blocks": capacity - len(blocks),
        "placed_molds": len(placed),
        "placed_case_keys": placed,
        "waiting_case_keys": waiting,
    }


def reconcile_retest(case_initial, winner_lens, retest_classification):
    """Closure rule: winner lens retest must match its initial judgment."""
    winner_snapshot = next(
        snap for snap in case_initial if snap["lens"] == winner_lens
    )
    consistent = retest_classification["predicted"] == winner_snapshot["rbf_phase"]
    return {
        "consistent": consistent,
        "initial_phase": winner_snapshot["rbf_phase"],
        "retest_phase": retest_classification["predicted"],
    }


def assert_finite_numbers(value):
    """Defensive helper for callers building payloads."""
    return all(isfinite(float(v)) for v in value)
