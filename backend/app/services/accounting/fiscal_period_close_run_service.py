from __future__ import annotations

import hashlib
import json

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.audit_context import AuditContext
from app.core.enums.accounting import FiscalPeriodStatus
from app.models.accounting.fiscal_period import FiscalPeriod
from app.models.accounting.fiscal_period_close_run import (
    FiscalPeriodCloseRun,
    FiscalPeriodCloseRunEvent,
)
from app.repositories.audit.audit_log_repository import AuditLogRepository
from app.schemas.accounting.fiscal_period import FiscalPeriodCloseChecklistResponse
from app.schemas.accounting.fiscal_period_close_run import (
    FiscalPeriodCloseRunCreate,
    FiscalPeriodCloseRunDecision,
    FiscalPeriodCloseRunEventResponse,
    FiscalPeriodCloseRunResponse,
)
from app.services.accounting.fiscal_period_service import FiscalPeriodService


class FiscalPeriodCloseRunService:
    """Persist and independently approve an immutable close-checklist snapshot.

    An approval is necessary but not sufficient: close_period locks the period,
    re-captures the full checklist, verifies the approved digest and appends a
    CLOSED event in the same transaction as the status transition.
    """

    CHECKLIST_VERSION = "period-close-checklist/v1"

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.period_service = FiscalPeriodService(session)
        self.audit_repository = AuditLogRepository(session)

    @staticmethod
    def _canonical_snapshot(snapshot: dict[str, object]) -> tuple[str, str]:
        canonical = json.dumps(
            snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        return canonical, hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    async def _capture(
        self, organization_id: str, period_id: str
    ) -> tuple[FiscalPeriodCloseChecklistResponse, str, str]:
        raw = await self.period_service.close_checklist(organization_id, period_id)
        checklist = FiscalPeriodCloseChecklistResponse.model_validate(raw)
        canonical, digest = self._canonical_snapshot(
            checklist.model_dump(mode="json")
        )
        return checklist, canonical, digest

    @staticmethod
    def _status(events: list[FiscalPeriodCloseRunEvent]) -> str:
        if not events:
            raise RuntimeError("A close run must have its database-created CREATED event")
        return {
            "CREATED": "PENDING",
            "APPROVED": "APPROVED",
            "REJECTED": "REJECTED",
            "STALE": "STALE",
            "CLOSED": "CLOSED",
        }[events[-1].event_type]

    async def create(
        self,
        organization_id: str,
        period_id: str,
        actor_id: str,
        data: FiscalPeriodCloseRunCreate,
    ) -> FiscalPeriodCloseRunResponse:
        period = await self.session.scalar(
            select(FiscalPeriod)
            .where(
                FiscalPeriod.organization_id == organization_id,
                FiscalPeriod.id == period_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if period is None:
            raise HTTPException(status_code=404, detail="Fiscal period not found")

        existing = await self.session.scalar(
            select(FiscalPeriodCloseRun).where(
                FiscalPeriodCloseRun.organization_id == organization_id,
                FiscalPeriodCloseRun.fiscal_period_id == period_id,
                FiscalPeriodCloseRun.request_id == str(data.request_id),
            )
        )
        if existing is not None:
            if existing.created_by_user_id != actor_id:
                raise HTTPException(
                    status_code=409,
                    detail="Close-run request identifier is already owned by another creator",
                )
            return await self.get(organization_id, period_id, existing.id)
        if period.status != FiscalPeriodStatus.OPEN:
            raise HTTPException(
                status_code=409,
                detail="A close run can only be captured for an OPEN fiscal period",
            )

        _, canonical, digest = await self._capture(organization_id, period_id)
        run = FiscalPeriodCloseRun(
            organization_id=organization_id,
            fiscal_period_id=period_id,
            request_id=str(data.request_id),
            checklist_version=self.CHECKLIST_VERSION,
            snapshot_json=canonical,
            snapshot_sha256=digest,
            source_revision=period.source_revision,
            created_by_user_id=actor_id,
        )
        self.session.add(run)
        await self.session.flush()
        await self.session.refresh(run, attribute_names=["source_revision"])

        await self.audit_repository.append(
            AuditContext(
                organization_id=organization_id,
                actor_id=actor_id,
                action="FISCAL_PERIOD_CLOSE_RUN_CREATED",
                request_id=str(data.request_id),
            ),
            entity_type="fiscal_period_close_run",
            entity_id=run.id,
            payload={
                "fiscal_period_id": period_id,
                "checklist_version": self.CHECKLIST_VERSION,
                "snapshot_sha256": digest,
                "source_revision": run.source_revision,
                "event": "CREATED",
            },
        )
        await self.session.commit()
        return await self.get(organization_id, period_id, run.id)

    async def get(
        self, organization_id: str, period_id: str, run_id: str
    ) -> FiscalPeriodCloseRunResponse:
        run = await self.session.scalar(
            select(FiscalPeriodCloseRun).where(
                FiscalPeriodCloseRun.organization_id == organization_id,
                FiscalPeriodCloseRun.fiscal_period_id == period_id,
                FiscalPeriodCloseRun.id == run_id,
            )
        )
        if run is None:
            raise HTTPException(status_code=404, detail="Fiscal period close run not found")

        period = await self.session.scalar(
            select(FiscalPeriod)
            .where(
                FiscalPeriod.organization_id == organization_id,
                FiscalPeriod.id == period_id,
            )
            .execution_options(populate_existing=True)
        )
        events = list(
            (
                await self.session.scalars(
                    select(FiscalPeriodCloseRunEvent)
                    .where(
                        FiscalPeriodCloseRunEvent.organization_id == organization_id,
                        FiscalPeriodCloseRunEvent.close_run_id == run_id,
                    )
                    .order_by(FiscalPeriodCloseRunEvent.sequence_number)
                )
            ).all()
        )
        latest_type = events[-1].event_type if events else None
        latest_period_run_id = await self.session.scalar(
            select(FiscalPeriodCloseRun.id)
            .where(
                FiscalPeriodCloseRun.organization_id == organization_id,
                FiscalPeriodCloseRun.fiscal_period_id == period_id,
            )
            .order_by(FiscalPeriodCloseRun.sequence_number.desc())
            .limit(1)
        )
        current_digest = None
        if (
            period is not None
            and period.status == FiscalPeriodStatus.CLOSED
            and latest_type == "CLOSED"
            and latest_period_run_id == run.id
            and run.source_revision is not None
            and run.source_revision == period.source_revision
        ):
            # The immutable CLOSED event records that this exact snapshot was
            # used for the successful status transition. Only the latest run
            # remains current after a later reopen/re-close cycle.
            current_digest = run.snapshot_sha256
        elif period is not None and period.status == FiscalPeriodStatus.OPEN:
            try:
                _, _, current_digest = await self._capture(organization_id, period_id)
            except HTTPException as exc:
                if exc.status_code != 409:
                    raise

        if period is not None and period.status == FiscalPeriodStatus.CLOSED:
            is_current = (
                latest_type == "CLOSED"
                and latest_period_run_id == run.id
                and run.source_revision is not None
                and run.source_revision == period.source_revision
            )
        elif period is not None and period.status == FiscalPeriodStatus.OPEN:
            is_current = (
                current_digest == run.snapshot_sha256
                and run.source_revision is not None
                and run.source_revision == period.source_revision
                and latest_type not in {"STALE", "CLOSED"}
            )
        else:
            is_current = False
        snapshot = FiscalPeriodCloseChecklistResponse.model_validate(
            json.loads(run.snapshot_json)
        )
        return FiscalPeriodCloseRunResponse(
            id=run.id,
            organization_id=run.organization_id,
            fiscal_period_id=run.fiscal_period_id,
            request_id=run.request_id,
            checklist_version=run.checklist_version,
            snapshot_sha256=run.snapshot_sha256,
            source_revision=run.source_revision,
            snapshot=snapshot,
            created_by_user_id=run.created_by_user_id,
            created_at=run.created_at,
            status=self._status(events),
            is_current=is_current,
            current_snapshot_sha256=current_digest,
            events=[
                FiscalPeriodCloseRunEventResponse.model_validate(event)
                for event in events
            ],
        )

    async def _append_decision(
        self,
        *,
        organization_id: str,
        run: FiscalPeriodCloseRun,
        actor_id: str,
        request_id: str,
        event_type: str,
        reason: str,
        acknowledge_review_items: bool,
        audit_payload: dict[str, object],
    ) -> None:
        self.session.add(
            FiscalPeriodCloseRunEvent(
                organization_id=organization_id,
                close_run_id=run.id,
                sequence_number=2,
                request_id=request_id,
                event_type=event_type,
                reason=reason,
                actor_id=actor_id,
                acknowledge_review_items=acknowledge_review_items,
            )
        )
        await self.session.flush()
        await self.audit_repository.append(
            AuditContext(
                organization_id=organization_id,
                actor_id=actor_id,
                action=f"FISCAL_PERIOD_CLOSE_RUN_{event_type}",
                request_id=request_id,
            ),
            entity_type="fiscal_period_close_run",
            entity_id=run.id,
            payload={
                "fiscal_period_id": run.fiscal_period_id,
                "snapshot_sha256": run.snapshot_sha256,
                "source_revision": run.source_revision,
                "event": event_type,
                "reason": reason,
                "acknowledge_review_items": acknowledge_review_items,
                **audit_payload,
            },
        )

    async def decide(
        self,
        organization_id: str,
        period_id: str,
        run_id: str,
        actor_id: str,
        data: FiscalPeriodCloseRunDecision,
    ) -> FiscalPeriodCloseRunResponse:
        reason = data.reason.strip()
        if not reason:
            raise HTTPException(status_code=422, detail="Decision reason must not be blank")

        period = await self.session.scalar(
            select(FiscalPeriod)
            .where(
                FiscalPeriod.organization_id == organization_id,
                FiscalPeriod.id == period_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if period is None:
            raise HTTPException(status_code=404, detail="Fiscal period not found")
        run = await self.session.scalar(
            select(FiscalPeriodCloseRun)
            .where(
                FiscalPeriodCloseRun.organization_id == organization_id,
                FiscalPeriodCloseRun.fiscal_period_id == period_id,
                FiscalPeriodCloseRun.id == run_id,
            )
            .with_for_update()
        )
        if run is None:
            raise HTTPException(status_code=404, detail="Fiscal period close run not found")
        if actor_id == run.created_by_user_id:
            raise HTTPException(
                status_code=403,
                detail="The close-run creator cannot approve or reject their own snapshot",
            )

        existing = await self.session.scalar(
            select(FiscalPeriodCloseRunEvent).where(
                FiscalPeriodCloseRunEvent.organization_id == organization_id,
                FiscalPeriodCloseRunEvent.close_run_id == run_id,
                FiscalPeriodCloseRunEvent.request_id == str(data.request_id),
            )
        )
        expected_type = "APPROVED" if data.approve else "REJECTED"
        allowed_retry_types = {expected_type, "STALE"} if data.approve else {expected_type}
        if existing is not None:
            if (
                existing.event_type in allowed_retry_types
                and existing.actor_id == actor_id
                and existing.reason == reason
                and existing.acknowledge_review_items == data.acknowledge_review_items
            ):
                return await self.get(organization_id, period_id, run_id)
            raise HTTPException(
                status_code=409,
                detail="Decision request identifier was already used with a different payload",
            )

        latest = await self.session.scalar(
            select(FiscalPeriodCloseRunEvent)
            .where(
                FiscalPeriodCloseRunEvent.organization_id == organization_id,
                FiscalPeriodCloseRunEvent.close_run_id == run_id,
            )
            .order_by(FiscalPeriodCloseRunEvent.sequence_number.desc())
            .limit(1)
        )
        if latest is None or latest.event_type != "CREATED":
            raise HTTPException(status_code=409, detail="This close run already has a terminal decision")

        if data.approve:
            if period.status != FiscalPeriodStatus.OPEN:
                await self._append_decision(
                    organization_id=organization_id,
                    run=run,
                    actor_id=actor_id,
                    request_id=str(data.request_id),
                    event_type="STALE",
                    reason=reason,
                    acknowledge_review_items=data.acknowledge_review_items,
                    audit_payload={"stale_reason": "FISCAL_PERIOD_NOT_OPEN"},
                )
                await self.session.commit()
                raise HTTPException(
                    status_code=409,
                    detail="The fiscal period is no longer OPEN; the close-run snapshot is stale",
                )

            if (
                run.source_revision is None
                or run.source_revision != period.source_revision
            ):
                await self._append_decision(
                    organization_id=organization_id,
                    run=run,
                    actor_id=actor_id,
                    request_id=str(data.request_id),
                    event_type="STALE",
                    reason=reason,
                    acknowledge_review_items=data.acknowledge_review_items,
                    audit_payload={
                        "stale_reason": "SOURCE_REVISION_CHANGED",
                        "captured_source_revision": run.source_revision,
                        "current_source_revision": period.source_revision,
                    },
                )
                await self.session.commit()
                raise HTTPException(
                    status_code=409,
                    detail="Financial source data changed after snapshot capture; create a new close run",
                )

            current, _, current_digest = await self._capture(organization_id, period_id)
            if current_digest != run.snapshot_sha256:
                await self._append_decision(
                    organization_id=organization_id,
                    run=run,
                    actor_id=actor_id,
                    request_id=str(data.request_id),
                    event_type="STALE",
                    reason=reason,
                    acknowledge_review_items=data.acknowledge_review_items,
                    audit_payload={
                        "stale_reason": "CHECKLIST_CHANGED",
                        "current_snapshot_sha256": current_digest,
                    },
                )
                await self.session.commit()
                raise HTTPException(
                    status_code=409,
                    detail="The close checklist changed after snapshot capture; create a new close run",
                )

            if not current.ledger_gate_passed:
                raise HTTPException(
                    status_code=409,
                    detail="The general-ledger hard close gate is not passed",
                )
            if current.review_required and not data.acknowledge_review_items:
                raise HTTPException(
                    status_code=409,
                    detail="Review exceptions require explicit acknowledgement by the approver",
                )
            event_type = "APPROVED"
        else:
            event_type = "REJECTED"

        await self._append_decision(
            organization_id=organization_id,
            run=run,
            actor_id=actor_id,
            request_id=str(data.request_id),
            event_type=event_type,
            reason=reason,
            acknowledge_review_items=data.acknowledge_review_items,
            audit_payload={"current_snapshot_sha256": run.snapshot_sha256},
        )
        await self.session.commit()
        return await self.get(organization_id, period_id, run_id)
