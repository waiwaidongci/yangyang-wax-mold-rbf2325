"""Transactional dispute workflow: backfill, claim, retest and read-back."""
from types import SimpleNamespace
from uuid import uuid4

from src.database import pool
from src.domain import disputes as engine
from src.domain.disputes import (
    REASON_ADVANTAGE,
    STATUS_CLOSED,
    STATUS_SCHEDULED,
    classify_readings,
    decide_winner,
    extract_disputes,
    holdout_evidence,
    pack_blocks,
    rate_stats,
    reconcile_retest,
    score_backfill_photo,
)
from src.enums import RunState
from src.errors import Problem
from src.models import audit, datasets, disputes as store, runs


# ---------------------------------------------------------------------------
# Shared loading / serialization
# ---------------------------------------------------------------------------

def _require_succeeded(run):
    if run["state"] != RunState.SUCCEEDED or run.get("report") is None:
        raise Problem(409, "run_not_complete",
                      "The run must finish successfully before the dispute workflow.")


def _context(conn, run):
    dataset = datasets.retrieve(conn, run["dataset_id"])
    if dataset is None:
        raise Problem(404, "dataset_missing", "The batch behind this run was not found.")
    report = run["report"]
    diagnostics = report["diagnostics"]
    return SimpleNamespace(
        records=report["artifact"]["records"],
        rows=dataset["rows"],
        centers=diagnostics["fitted_centers"],
        sigma=float(diagnostics.get("sigma", run["parameters"].get("sigma", 1.35))),
        holdout_shifts=diagnostics["holdout_shifts"],
    )


def _base_evidence(ctx):
    return holdout_evidence(ctx.records, ctx.rows, ctx.holdout_shifts)


def _evidence(conn, ctx):
    return _base_evidence(ctx) + store.photo_evidence(conn, ctx.run_id)


def _iso(value):
    return value.isoformat() if hasattr(value, "isoformat") else value


def _block_view(row):
    if row is None:
        return None
    return {
        "id": str(row["id"]),
        "run_id": str(row["run_id"]),
        "claim_id": str(row["claim_id"]),
        "block_no": row["block_no"],
        "lens": row["lens"],
        "rate_version": row["rate_version"],
        "checks": row["checks_snapshot"],
        "status": row["status"],
        "created_at": _iso(row["created_at"]),
    }


def _case_view(conn, row, live_decision=None):
    block = None
    if row.get("block_id"):
        block_row = conn.execute(
            "SELECT * FROM calibration_blocks WHERE id=%s", (row["block_id"],),
        ).fetchone()
        block = _block_view(block_row)
    initial = row["initial"]
    stored_decision = row["decision"] or {}
    # A claim freezes the decision/basis on the case.  Before the first claim
    # the read model projects the decision under the current calibration.
    decision = stored_decision if stored_decision else (live_decision or {})
    return {
        "id": str(row["id"]),
        "run_id": str(row["run_id"]),
        "mold": row["mold"],
        "status": row["status"],
        "reason": row["reason"] or (decision or {}).get("reason"),
        "winner_lens": row["winner_lens"] or (decision or {}).get("winner_lens"),
        "rate_version": row["rate_version"],
        "initial": initial.get("observations", initial) if isinstance(initial, dict) else initial,
        "decision": decision,
        "decision_source": "frozen_claim" if stored_decision else "live_projection",
        "retest": row["retest"],
        "accepted_lens": row["accepted_lens"],
        "accepted_phase": row["accepted_phase"],
        "accepted_reading": row["accepted_reading"],
        "closed_at": _iso(row["closed_at"]),
        "block": block,
        "created_at": _iso(row["created_at"]),
        "updated_at": _iso(row["updated_at"]),
    }


def _live_decisions(conn, run):
    """Compute current-calibration decisions for every derived dispute."""
    ctx = _context(conn, run)
    ctx.run_id = run["id"]
    drafts = extract_disputes(ctx.records, ctx.rows)
    evidence = _evidence(conn, ctx)
    rates = rate_stats(evidence)
    decisions = {draft["mold"]: decide_winner(draft, evidence, rates) for draft in drafts}
    return drafts, evidence, rates, decisions


def _ledger_for(conn, run_id):
    budget = store.get_budget(conn, run_id)
    claimed = store.claimed_block_count(conn, run_id)
    capacity = budget["capacity"] if budget else None
    return {
        "capacity": capacity,
        "registered": budget is not None,
        "claimed_blocks": claimed,
        "remaining_blocks": None if capacity is None else max(0, capacity - claimed),
    }


def _status_counts(case_rows):
    counts = {}
    for row in case_rows:
        counts[row["status"]] = counts.get(row["status"], 0) + 1
    return counts


# ---------------------------------------------------------------------------
# Read models
# ---------------------------------------------------------------------------

def board(run_id, status=None):
    with pool.connection() as conn:
        run = runs.require_run(conn, run_id)
        _require_succeeded(run)
        ctx = _context(conn, run)
        ctx.run_id = run_id
        drafts = extract_disputes(ctx.records, ctx.rows)
        for draft in drafts:
            store.insert_case_if_absent(conn, run_id, draft)
        _, _, _, live_decisions = _live_decisions(conn, run)
        calibration = store.get_calibration(conn, run_id)
        if calibration is None:
            base = _base_evidence(ctx)
            calibration = {"version": 0, "rates": rate_stats(base)}
        case_rows = store.list_cases(conn, run_id, status)
        cases = [
            _case_view(conn, row, live_decisions.get(row["mold"]))
            for row in case_rows
        ]
        ledger = _ledger_for(conn, run_id)
        backfill_count = len(store.photo_evidence(conn, run_id))
    return {
        "run_id": str(run_id),
        "dataset_id": str(run["dataset_id"]),
        "calibration": {
            "version": calibration["version"],
            "rates": calibration["rates"],
            "holdout_reference_accuracy": run["report"]["metrics"][
                "holdout_reference_accuracy"],
            "backfilled_photos": backfill_count,
        },
        "ledger": ledger,
        "status_counts": _status_counts(case_rows),
        "dispute_count": len(drafts),
        "cases": cases,
    }


def case_detail(run_id, case_ref):
    with pool.connection() as conn:
        run = runs.require_run(conn, run_id)
        _require_succeeded(run)
        row = store.get_case_by_ref(conn, run_id, case_ref)
        _, _, _, live_decisions = _live_decisions(conn, run)
        return _case_view(conn, row, live_decisions.get(row["mold"]))


def calibration_status(run_id):
    with pool.connection() as conn:
        run = runs.require_run(conn, run_id)
        _require_succeeded(run)
        ctx = _context(conn, run)
        base = _base_evidence(ctx)
        backfill = store.photo_evidence(conn, run_id)
        calibration = store.get_calibration(conn, run_id)
        if calibration is None:
            version, rates = 0, rate_stats(base)
        else:
            version, rates = calibration["version"], calibration["rates"]
        ledger = _ledger_for(conn, run_id)
    return {
        "run_id": str(run_id),
        "version": version,
        "rates": rates,
        "holdout_evidence": {"photos": len(base), "rates": rate_stats(base)},
        "backfill_photos": len(backfill),
        "current_evidence_rates": rate_stats(base + backfill),
        "ledger": ledger,
    }


def list_reference_photos(run_id, limit=200, offset=0):
    with pool.connection() as conn:
        run = runs.require_run(conn, run_id)
        _require_succeeded(run)
        rows = store.list_photos(conn, run_id, limit, offset)
    return {
        "run_id": str(run_id),
        "limit": limit,
        "offset": offset,
        "items": [
            {
                "id": str(row["id"]),
                "evidence_key": row["evidence_key"],
                "source": row["source"],
                "lens": row["lens"],
                "shift_name": row["shift_name"],
                "phase": row["phase"],
                "ref_key": row["ref_key"],
                "pair_id": row["pair_id"],
                "coupon_id": row["coupon_id"],
                "readings": row["readings"],
                "predicted": row["predicted"],
                "peak": float(row["peak"]),
                "margin": float(row["margin"]),
                "correct": bool(row["correct"]),
                "rate_version": row["rate_version"],
                "created_at": _iso(row["created_at"]),
            }
            for row in rows
        ],
    }


def ledger(run_id):
    with pool.connection() as conn:
        run = runs.require_run(conn, run_id)
        _require_succeeded(run)
        budget = store.get_budget(conn, run_id)
        blocks = store.list_blocks(conn, run_id)
        claims = store.list_claims(conn, run_id)
        claimed = len(blocks)
        capacity = budget["capacity"] if budget else None
    return {
        "run_id": str(run_id),
        "capacity": capacity,
        "registered": budget is not None,
        "claimed_blocks": claimed,
        "remaining_blocks": None if capacity is None else max(0, capacity - claimed),
        "blocks": [_block_view(row) for row in blocks],
        "claims": [
            {
                "id": str(row["id"]),
                "idempotency_key": row["idempotency_key"],
                "capacity": row["capacity"],
                "rate_version": row["rate_version"],
                "summary": row["summary"],
                "created_at": _iso(row["created_at"]),
            }
            for row in claims
        ],
    }


def preview_plan(run_id, capacity, molds=None):
    """Read-only packing preview under the current calibration."""
    with pool.connection() as conn:
        run = runs.require_run(conn, run_id)
        _require_succeeded(run)
        ctx = _context(conn, run)
        ctx.run_id = run_id
        drafts = extract_disputes(ctx.records, ctx.rows)
        evidence = _evidence(conn, ctx)
        rates = rate_stats(evidence)
        filter_set = set(molds) if molds else None
        candidates, decisions = [], {}
        for draft in drafts:
            if filter_set is not None and draft["mold"] not in filter_set:
                continue
            decision = decide_winner(draft, evidence, rates)
            decisions[draft["mold"]] = decision
            if decision["decidable"]:
                candidates.append(engine.build_candidate(draft, decision))
        plan = pack_blocks(candidates, capacity)
        calibration = store.get_calibration(conn, run_id)
        version = calibration["version"] if calibration else 0
    return {
        "run_id": str(run_id),
        "capacity": capacity,
        "rate_version": version,
        "rates": rates,
        "plan": plan,
        "decisions": decisions,
    }


# ---------------------------------------------------------------------------
# Backfill reference photos (补录参照片)
# ---------------------------------------------------------------------------

def backfill_reference_photos(run_id, actor, payload, key=None):
    with pool.connection() as conn:
        store.advisory_lock(conn, run_id)
        run = runs.require_run(conn, run_id)
        _require_succeeded(run)

        if key:
            existing_batch = store.get_batch_by_key(conn, run_id, key)
            if existing_batch is not None:
                response = existing_batch["response"] or {}
                return {**response, "idempotent_replay": True}

        ctx = _context(conn, run)
        ctx.run_id = run_id
        base = _base_evidence(ctx)
        calibration = store.ensure_calibration(conn, run_id, rate_stats(base))
        previous_version = int(calibration["version"])

        existing_keys = {
            row["evidence_key"] for row in conn.execute(
                "SELECT evidence_key FROM reference_photos WHERE run_id=%s", (run_id,),
            ).fetchall()
        }
        photos = []
        for photo in payload.photos:
            data = photo.model_dump()
            if data["phase"] not in engine.PHASES:
                raise Problem(422, "invalid_reference_phase",
                              f"Reference phase must be one of {list(engine.PHASES)}; "
                              f"got {data['phase']!r}.")
            evidence_key = data.get("id") or f"backfill-{uuid4().hex}"
            if evidence_key in existing_keys:
                raise Problem(409, "reference_photo_key_conflict",
                              f"Reference photo id {evidence_key!r} already exists for this run.")
            item = score_backfill_photo(data, ctx.centers, ctx.sigma)
            item["evidence_key"] = evidence_key
            photos.append(item)

        new_version = previous_version + 1
        batch_row = store.insert_batch(conn, run_id, actor["id"], key, payload.note, None)
        batch_id = batch_row["id"]

        stored = []
        for item in photos:
            row = store.insert_photo(conn, run_id, batch_id, item, new_version, actor["id"])
            if row is not None:
                stored.append({
                    "evidence_key": row["evidence_key"],
                    "lens": row["lens"],
                    "shift_name": row["shift_name"],
                    "phase": row["phase"],
                    "ref_key": row["ref_key"],
                    "predicted": row["predicted"],
                    "peak": float(row["peak"]),
                    "correct": bool(row["correct"]),
                    "rate_version": row["rate_version"],
                })
            existing_keys.add(item["evidence_key"])

        all_evidence = base + store.photo_evidence(conn, run_id)
        new_rates = rate_stats(all_evidence)
        store.save_calibration(conn, run_id, new_version, new_rates)

        response = {
            "run_id": str(run_id),
            "calibration_version": new_version,
            "previous_version": previous_version,
            "rates": new_rates,
            "added_photos": len(stored),
            "photos": stored,
            "evidence_counts": {
                "holdout": len(base),
                "backfill": len(store.photo_evidence(conn, run_id)),
            },
            "idempotent_replay": False,
        }
        store.set_batch_response(conn, batch_id, response)
        audit.record(conn, actor["id"], "reference.backfilled", run_id, {
            "batch_id": str(batch_id), "added": len(stored),
            "version": new_version,
        })
        return response


# ---------------------------------------------------------------------------
# Claim calibration blocks (领块)
# ---------------------------------------------------------------------------

def _claim_replay(conn, run_id, claim_row):
    blocks = [_block_view(row) for row in store.list_blocks(conn, run_id)
              if row["claim_id"] == claim_row["id"]]
    summary = claim_row["summary"] or {}
    return {
        **summary,
        "run_id": str(run_id),
        "claim_id": str(claim_row["id"]),
        "idempotent_replay": True,
        "rate_version": claim_row["rate_version"],
        "rates": claim_row["rates_snapshot"],
        "blocks": blocks,
    }


def claim_blocks(run_id, actor, payload, key=None):
    with pool.connection() as conn:
        store.advisory_lock(conn, run_id)
        run = runs.require_run(conn, run_id)
        _require_succeeded(run)

        if key:
            prior = store.get_claim_by_key(conn, run_id, key)
            if prior is not None:
                return _claim_replay(conn, run_id, prior)

        ctx = _context(conn, run)
        ctx.run_id = run_id
        base = _base_evidence(ctx)
        calibration = store.ensure_calibration(conn, run_id, rate_stats(base))
        version = int(calibration["version"])

        budget = store.get_budget(conn, run_id, lock=True)
        if budget is None:
            if payload.capacity is None:
                raise Problem(422, "capacity_required",
                              "The first claim for a run must declare the shift block capacity (0-500).")
            capacity = int(payload.capacity)
            store.insert_budget(conn, run_id, capacity, actor["id"])
        else:
            capacity = int(budget["capacity"])
            if payload.capacity is not None and int(payload.capacity) != capacity:
                raise Problem(409, "budget_capacity_conflict",
                              f"This shift already registered capacity {capacity}; "
                              f"got {payload.capacity}. Blocks are deducted from that budget.")

        claimed_before = store.claimed_block_count(conn, run_id)
        remaining = max(0, capacity - claimed_before)

        drafts = extract_disputes(ctx.records, ctx.rows)
        draft_by_mold = {draft["mold"]: draft for draft in drafts}
        case_rows = [store.insert_case_if_absent(conn, run_id, draft) for draft in drafts]
        mold_to_case_id = {row["mold"]: row["id"] for row in case_rows}

        evidence = _evidence(conn, ctx)
        rates = rate_stats(evidence)
        filter_set = set(payload.molds) if payload.molds else None

        candidates = []
        decisions = {}
        for case_row in case_rows:
            if case_row["status"] == STATUS_CLOSED or case_row["status"] == STATUS_SCHEDULED:
                continue
            if filter_set is not None and case_row["mold"] not in filter_set:
                continue
            draft = draft_by_mold[case_row["mold"]]
            decision = decide_winner(draft, evidence, rates)
            decisions[case_row["id"]] = (case_row, decision)
            if decision["decidable"]:
                candidates.append(engine.build_candidate(draft, decision))
            else:
                store.mark_pending(conn, case_row["id"], decision["reason"], decision, version)

        plan = pack_blocks(candidates, remaining)
        claimed_after = claimed_before + plan["issued_blocks"]
        ledger = {
            "capacity": capacity,
            "registered": True,
            "claimed_blocks": claimed_after,
            "issued_in_claim": plan["issued_blocks"],
            "remaining_blocks": max(0, capacity - claimed_after),
        }

        claim_summary = {
            **plan,
            "ledger": ledger,
            "rate_version": version,
            "rates": rates,
        }
        claim_row = store.insert_claim(
            conn, run_id, actor["id"], key, capacity, version, rates, claim_summary,
        )

        block_views = []
        next_block_no = store.next_block_no(conn, run_id)
        for chunk in plan["blocks"]:
            global_block_no = next_block_no
            next_block_no += 1
            db_block = store.insert_block(
                conn, run_id, claim_row["id"], global_block_no, chunk["lens"],
                version, rates, chunk["checks"], actor["id"],
            )
            block_views.append(_block_view(db_block))
            for position, check in enumerate(chunk["checks"], start=1):
                case_id = mold_to_case_id[check["mold"]]
                store.insert_block_item(conn, db_block["id"], case_id, position)
                _, decision = decisions[case_id]
                store.mark_scheduled(
                    conn, case_id, db_block["id"], REASON_ADVANTAGE,
                    chunk["lens"], decision, version,
                )

        placed = set(plan["placed_case_keys"])
        for case_id, (case_row, decision) in decisions.items():
            if decision["decidable"] and case_row["mold"] not in placed:
                store.mark_waiting_block(
                    conn, case_id, REASON_ADVANTAGE, decision["winner_lens"], decision, version,
                )

        audit.record(conn, actor["id"], "blocks.claimed", run_id, {
            "claim_id": str(claim_row["id"]),
            "blocks": plan["issued_blocks"],
            "placed_molds": plan["placed_molds"],
            "rate_version": version,
            "remaining_blocks": ledger["remaining_blocks"],
        })

        return {
            **plan,
            "run_id": str(run_id),
            "claim_id": str(claim_row["id"]),
            "idempotent_replay": False,
            "rate_version": version,
            "rates": rates,
            "ledger": ledger,
            # Persisted blocks win over the claim-local plan block ids.
            "blocks": block_views,
        }


# ---------------------------------------------------------------------------
# Retest / closure (复测与结案)
# ---------------------------------------------------------------------------

def submit_retest(run_id, case_ref, actor, payload, key=None):
    idem_key = key or payload.retest_id
    with pool.connection() as conn:
        run = runs.require_run(conn, run_id)
        _require_succeeded(run)
        case = store.get_case_by_ref(conn, run_id, case_ref, lock=True)

        if idem_key:
            prior_event = store.get_retest_by_key(conn, case["id"], idem_key)
            if prior_event is not None:
                refreshed = store.get_case_by_id(conn, case["id"])
                return {
                    "run_id": str(run_id),
                    "case": _case_view(conn, refreshed),
                    "retest_event_id": str(prior_event["id"]),
                    "retest": prior_event["classification"],
                    "consistent": bool(prior_event["consistent"]),
                    "idempotent_replay": True,
                }

        if case["status"] == STATUS_CLOSED:
            raise Problem(409, "case_closed",
                          "This dispute is already closed; the closure reading and "
                          "reference-photo basis are preserved and cannot be overwritten.")
        if case["status"] != STATUS_SCHEDULED:
            raise Problem(409, "case_not_scheduled",
                          f"Case {case['mold']} is {case['status']}; claim a calibration "
                          "block for the chosen lens before recording a retest.")

        winner = case["winner_lens"]
        if payload.lens is not None and payload.lens != winner:
            raise Problem(422, "lens_mismatch",
                          f"Retest must be recorded with the more accurate lens {winner!r}, "
                          f"not {payload.lens!r}.")

        ctx = _context(conn, run)
        readings = {
            "lip_c": payload.lip_c, "base_c": payload.base_c,
            "pocket_c": payload.pocket_c, "reference_c": payload.reference_c,
        }
        classification = classify_readings(readings, ctx.centers, ctx.sigma)
        initial = case["initial"].get("observations", case["initial"])
        verdict = reconcile_retest(initial, winner, classification)
        consistent = verdict["consistent"]

        snapshot = {
            "lens": winner,
            "readings": readings,
            "classification": classification,
            "initial_phase": verdict["initial_phase"],
            "retest_phase": verdict["retest_phase"],
            "consistent": consistent,
        }
        event = store.save_retest_event(
            conn, case["id"], run_id, actor["id"], idem_key, winner,
            readings, classification, consistent,
        )
        if event is None and idem_key:
            event = store.get_retest_by_key(conn, case["id"], idem_key)
        store.apply_retest_result(conn, case["id"], snapshot, classification, consistent, winner)

        action = "dispute.closed" if consistent else "dispute.retest_mismatch"
        audit.record(conn, actor["id"], action, case["id"], {
            "run_id": str(run_id), "mold": case["mold"],
            "winner_lens": winner, "consistent": consistent,
            "retest_phase": classification["predicted"],
        })

        refreshed = store.get_case_by_id(conn, case["id"])
        return {
            "run_id": str(run_id),
            "case": _case_view(conn, refreshed),
            "retest_event_id": str(event["id"]) if event else None,
            "retest": classification,
            "consistent": consistent,
            "idempotent_replay": False,
        }
