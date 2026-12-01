from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.accounting.fiscal_period import FiscalPeriodCloseChecklistResponse


class FiscalPeriodCloseRunCreate(BaseModel):
    request_id: UUID


class FiscalPeriodCloseRunDecision(BaseModel):
    request_id: UUID
    approve: bool
    reason: str = Field(min_length=1, max_length=2000)
    acknowledge_review_items: bool = False


class FiscalPeriodCloseRunEventResponse(BaseModel):
    id: str
    sequence_number: int
    request_id: str
    event_type: Literal["CREATED", "APPROVED", "REJECTED", "STALE", "CLOSED"]
    reason: str
    actor_id: str
    acknowledge_review_items: bool
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class FiscalPeriodCloseRunResponse(BaseModel):
    id: str
    organization_id: str
    fiscal_period_id: str
    request_id: str
    checklist_version: str
    snapshot_sha256: str
    source_revision: int | None = None
    snapshot: FiscalPeriodCloseChecklistResponse
    created_by_user_id: str
    created_at: datetime
    status: Literal["PENDING", "APPROVED", "REJECTED", "STALE", "CLOSED"]
    is_current: bool
    current_snapshot_sha256: str | None = None
    events: list[FiscalPeriodCloseRunEventResponse] = Field(default_factory=list)
