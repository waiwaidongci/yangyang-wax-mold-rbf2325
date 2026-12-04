"""HTTP surface for the two-lens dispute resolution workflow."""
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query

from src.enums import Role
from src.errors import Problem
from src.schemas.disputes import BlockClaimInput, ReferenceBackfillInput, RetestInput
from src.security import current_user
from src.services import disputes as workflow

run_router = APIRouter(prefix="/runs/{run_id}", tags=["Dispute workflow"])
case_router = APIRouter(prefix="/disputes", tags=["Dispute workflow"])

ACTOR_ROLES = {Role.ANALYST, Role.REVIEWER}


def require_workflow_actor(user=Depends(current_user)):
    if user["role"] not in ACTOR_ROLES:
        raise Problem(403, "forbidden",
                      "Dispute workflow updates require analyst or reviewer role.")
    return user


@run_router.get("/disputes")
def dispute_board(
    run_id: UUID,
    status: Annotated[str | None, Query(pattern="^(pending|waiting_block|scheduled|closed|mismatch)$")] = None,
    _user=Depends(current_user),
):
    return workflow.board(run_id, status)


@run_router.get("/dispute-plan")
def dispute_plan_preview(
    run_id: UUID,
    capacity: Annotated[int, Query(ge=0, le=500)],
    molds: Annotated[str | None, Query(max_length=2000)] = None,
    _user=Depends(current_user),
):
    mold_list = [m.strip() for m in molds.split(",") if m.strip()] if molds else None
    return workflow.preview_plan(run_id, capacity, mold_list)


@run_router.get("/disputes/{case_ref}")
def dispute_detail(run_id: UUID, case_ref: str, _user=Depends(current_user)):
    return workflow.case_detail(run_id, case_ref)


@run_router.post("/reference-photos", status_code=201)
def backfill_reference_photos(
    run_id: UUID,
    data: ReferenceBackfillInput,
    key: Annotated[str | None, Header(alias="Idempotency-Key", min_length=1, max_length=96)] = None,
    user=Depends(require_workflow_actor),
):
    return workflow.backfill_reference_photos(run_id, user, data, key)


@run_router.get("/reference-photos")
def list_reference_photos(
    run_id: UUID,
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
    offset: Annotated[int, Query(ge=0)] = 0,
    _user=Depends(current_user),
):
    return workflow.list_reference_photos(run_id, limit, offset)


@run_router.get("/calibration")
def calibration_status(run_id: UUID, _user=Depends(current_user)):
    return workflow.calibration_status(run_id)


@run_router.post("/camera-blocks/claims", status_code=201)
def claim_camera_blocks(
    run_id: UUID,
    data: BlockClaimInput,
    key: Annotated[str | None, Header(alias="Idempotency-Key", min_length=1, max_length=96)] = None,
    user=Depends(require_workflow_actor),
):
    return workflow.claim_blocks(run_id, user, data, key)


@run_router.get("/camera-blocks/claims")
def list_block_claims(run_id: UUID, _user=Depends(current_user)):
    return workflow.ledger(run_id)


@run_router.get("/camera-blocks/ledger")
def block_ledger(run_id: UUID, _user=Depends(current_user)):
    return workflow.ledger(run_id)


@run_router.post("/disputes/{case_ref}/retest")
def submit_case_retest(
    run_id: UUID,
    case_ref: str,
    data: RetestInput,
    key: Annotated[str | None, Header(alias="Idempotency-Key", min_length=1, max_length=96)] = None,
    user=Depends(require_workflow_actor),
):
    return workflow.submit_retest(run_id, case_ref, user, data, key)


@case_router.post("/{case_id}/retest")
def submit_case_retest_by_id(
    case_id: UUID,
    data: RetestInput,
    key: Annotated[str | None, Header(alias="Idempotency-Key", min_length=1, max_length=96)] = None,
    user=Depends(require_workflow_actor),
):
    # Resolve the run from the case so the service can share one code path.
    from src.database import pool
    from src.models import disputes as store
    with pool.connection() as conn:
        case = store.get_case_by_id(conn, case_id)
        run_id = case["run_id"]
    return workflow.submit_retest(run_id, str(case_id), user, data, key)
