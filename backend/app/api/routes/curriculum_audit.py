from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal, NotRequired, TypedDict
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from app.api.dependencies import (
    enforce_user_rate_limit,
    enforce_workspace_read_rate_limit,
    ensure_demo_seeded,
    get_app_settings,
    get_phase1_store,
)
from app.core.auth import AuthenticatedUser
from app.core.config import Settings
from app.core.errors import AppError
from app.repositories.protocols import AuditStatus, Phase1Store
from app.services.curriculum_audit import CurriculumAuditService

router = APIRouter(prefix="/workspaces/{workspace_id}", tags=["curriculum audit"])


class CreateAuditPayload(BaseModel):
    syllabus_source_id: UUID
    comparison_source_ids: list[UUID]


class AuditAccepted(BaseModel):
    audit_id: UUID
    status: Literal["processing"] = "processing"


class AuditCitation(TypedDict):
    source_id: UUID
    source_name: str
    doc_type: Literal["notes", "pyq"]
    evidence_kind: NotRequired[Literal["question", "mention", "explanation"]]
    page_start: int
    page_end: int
    chunk_id: UUID
    excerpt: str
    extraction_method: NotRequired[Literal["embedded", "ocr"]]


class AuditTopic(BaseModel):
    module: str | None
    topic: str
    status: Literal["covered", "weak", "missing"]
    coverage_score: float = Field(ge=0, le=1)
    citations: list[AuditCitation]


class AuditSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    workspace_id: UUID
    syllabus_source_id: UUID
    status: AuditStatus
    error_code: str | None
    created_at: datetime
    updated_at: datetime
    topic_count: int


class AuditList(BaseModel):
    items: list[AuditSummary]


class Audit(BaseModel):
    id: UUID
    workspace_id: UUID
    syllabus_source_id: UUID
    comparison_source_ids: list[UUID]
    status: AuditStatus
    error_code: str | None
    created_at: datetime
    updated_at: datetime
    error_message: str | None
    topics: list[AuditTopic]


def get_audit_service(request: Request) -> CurriculumAuditService:
    return request.app.state.curriculum_audit_service


async def get_audit_reader(
    workspace_id: UUID,
    user: Annotated[AuthenticatedUser | None, Depends(enforce_workspace_read_rate_limit)],
    settings: Annotated[Settings, Depends(get_app_settings)],
) -> str | None:
    if user is None and workspace_id != UUID(settings.demo_workspace_id):
        raise AppError(
            status_code=401, code="AUTH_REQUIRED", message="Missing Authorization bearer token.",
        )
    return user.owner_id if user else None


@router.post("/curriculum-audit", status_code=202, dependencies=[Depends(ensure_demo_seeded)])
async def create_audit(
    workspace_id: UUID,
    payload: CreateAuditPayload,
    background_tasks: BackgroundTasks,
    user: Annotated[AuthenticatedUser, Depends(enforce_user_rate_limit)],
    service: Annotated[CurriculumAuditService, Depends(get_audit_service)],
) -> AuditAccepted:
    audit = await service.start_audit(
        workspace_id, user.owner_id, syllabus_source_id=payload.syllabus_source_id,
        comparison_source_ids=payload.comparison_source_ids, background_tasks=background_tasks,
    )
    return AuditAccepted(audit_id=audit.id)


@router.get(
    "/curriculum-audit/{audit_id}", dependencies=[Depends(ensure_demo_seeded)],
    responses={202: {"model": Audit, "description": "Audit processing"}},
)
async def get_audit(
    workspace_id: UUID,
    audit_id: UUID,
    response: Response,
    owner_id: Annotated[str | None, Depends(get_audit_reader)],
    store: Annotated[Phase1Store, Depends(get_phase1_store)],
) -> Audit:
    audit = await store.get_curriculum_audit(workspace_id, audit_id, owner_id)
    if audit is None:
        raise AppError(
            status_code=404, code="AUDIT_NOT_FOUND", message="Curriculum audit was not found.",
        )
    if audit.status == "processing":
        response.status_code = 202
    return Audit(
        id=audit.id, workspace_id=audit.workspace_id, syllabus_source_id=audit.syllabus_source_id,
        comparison_source_ids=audit.comparison_source_ids, status=audit.status,
        error_code=audit.error_code, error_message=audit.error_message,
        created_at=audit.created_at, updated_at=audit.updated_at,
        topics=[
            AuditTopic.model_validate(topic)
            for topic in audit.result_json.get("topics", []) if audit.status == "ready"
        ],
    )


@router.get("/curriculum-audits", dependencies=[Depends(ensure_demo_seeded)])
async def list_audits(
    workspace_id: UUID,
    owner_id: Annotated[str | None, Depends(get_audit_reader)],
    store: Annotated[Phase1Store, Depends(get_phase1_store)],
) -> AuditList:
    if await store.get_workspace(workspace_id, owner_id) is None:
        raise AppError(
            status_code=404, code="WORKSPACE_NOT_FOUND", message="Workspace was not found.",
        )
    audits = await store.list_curriculum_audits(workspace_id, owner_id)
    return AuditList(items=[AuditSummary.model_validate(audit) for audit in audits])
