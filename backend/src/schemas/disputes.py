"""Request models for the two-lens dispute workflow."""
from pydantic import BaseModel, ConfigDict, Field

from src.domain.contract import Observation


class ReferencePhotoInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)

    # Client-chosen evidence key; defaults to a generated uuid.  Unique per run.
    id: str | None = Field(default=None, min_length=1, max_length=48,
                           pattern=r"^[A-Za-z0-9._-]+$")
    lens: str = Field(min_length=1, max_length=32, pattern=r"^[A-Za-z0-9._-]+$")
    shift_name: str = Field(min_length=1, max_length=32, pattern=r"^[A-Za-z0-9._-]+$")
    phase: str = Field(min_length=1, max_length=32, pattern=r"^[A-Za-z0-9._-]+$")
    lip_c: float = Field(ge=10, le=85)
    base_c: float = Field(ge=10, le=85)
    pocket_c: float = Field(ge=10, le=85)
    reference_c: float = Field(ge=10, le=85)
    # Links the two lenses' shots of one simultaneous reference capture.
    pair_id: str | None = Field(default=None, min_length=1, max_length=64,
                                pattern=r"^[A-Za-z0-9._-]+$")
    coupon_id: str | None = Field(default=None, min_length=1, max_length=64,
                                  pattern=r"^[A-Za-z0-9._-]+$")


class ReferenceBackfillInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    photos: list[ReferencePhotoInput] = Field(min_length=1, max_length=500)
    note: str | None = Field(default=None, min_length=1, max_length=600)


class BlockClaimInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    # Shift block budget.  Required for the first claim of a run; later claims
    # reuse the registered budget and may omit it.
    capacity: int | None = Field(default=None, ge=0, le=500)
    # Optional subset of case molds to schedule (default: every schedulable
    # dispute under the current calibration).
    molds: list[str] | None = Field(default=None, max_length=500)
    note: str | None = Field(default=None, min_length=1, max_length=600)


class RetestInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)

    # Must equal the case's chosen (more accurate) lens when provided.
    lens: str | None = Field(default=None, min_length=1, max_length=32,
                             pattern=r"^[A-Za-z0-9._-]+$")
    retest_id: str | None = Field(default=None, min_length=1, max_length=48,
                                  pattern=r"^[A-Za-z0-9._-]+$")
    lip_c: float = Field(ge=10, le=85)
    base_c: float = Field(ge=10, le=85)
    pocket_c: float = Field(ge=10, le=85)
    reference_c: float = Field(ge=10, le=85)
    note: str | None = Field(default=None, min_length=1, max_length=600)


# Re-exported so route modules can reuse the canonical observation contract.
__all__ = [
    "Observation",
    "ReferencePhotoInput",
    "ReferenceBackfillInput",
    "BlockClaimInput",
    "RetestInput",
]
