"""Endpoints autenticados da pesquisa aprofundada (corte 04A).

Contrato:
- ``POST /api/deep-research/plans`` — cria rascunho (flag ligada).
- ``PATCH /api/deep-research/plans/{id}`` — edita somente rascunho.
- ``POST /api/deep-research/plans/{id}/start`` — congela revisão/limites e enfileira (idempotente).
- ``GET /api/deep-research/plans/{id}`` — consulta do dono (404 fora do escopo).
- ``POST /api/deep-research/plans/{id}/cancel`` — cancela; preservado com a flag desligada.

Transições: ``draft -> queued -> running -> completed|partial|failed`` e
``draft|queued|running -> cancelled``. Cancelamento e conclusão disputam a
mesma transição atômica; o vencedor define o resultado.
"""

from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator

from backend import deep_research as svc
from backend.auth import get_current_user

router = APIRouter(prefix="/api/deep-research", tags=["deep-research"])


def _http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, svc.DeepResearchNotFound):
        return HTTPException(status_code=404, detail="deep_research_not_found")
    if isinstance(exc, svc.DeepResearchDisabled):
        return HTTPException(status_code=403, detail="deep_research_disabled")
    if isinstance(exc, svc.DeepResearchConflict):
        return HTTPException(status_code=409, detail=exc.code)
    if isinstance(exc, ValueError):
        return HTTPException(status_code=422, detail="invalid_deep_research_plan")
    return HTTPException(status_code=500, detail="deep_research_error")


def _validate_objective(value: Any) -> str:
    return svc._validate_text_field(value, "objective", max_length=1000)


def _validate_scope(value: Any) -> str:
    return svc._validate_text_field(value, "scope", max_length=1000)


class DeepResearchCreate(BaseModel):
    objective: str = Field(min_length=1, max_length=1000)
    questions: list[str] = Field(min_length=1, max_length=8)
    scope: str = Field(min_length=1, max_length=1000)
    allowed_domains: list[str] = Field(default_factory=list, max_length=20)
    conversation_id: Optional[str] = Field(default=None, max_length=200)
    project_id: Optional[str] = Field(default=None, max_length=200)

    @field_validator("objective")
    @classmethod
    def _check_objective(cls, value: Any) -> str:
        return _validate_objective(value)

    @field_validator("scope")
    @classmethod
    def _check_scope(cls, value: Any) -> str:
        return _validate_scope(value)

    @field_validator("questions")
    @classmethod
    def _check_questions(cls, value: Any) -> list[str]:
        return svc.normalize_questions(value)

    @field_validator("allowed_domains")
    @classmethod
    def _check_domains(cls, value: Any) -> list[str]:
        return svc.normalize_allowed_domains(value)


class DeepResearchUpdate(BaseModel):
    objective: Optional[str] = Field(default=None, min_length=1, max_length=1000)
    questions: Optional[list[str]] = Field(default=None, min_length=1, max_length=8)
    scope: Optional[str] = Field(default=None, min_length=1, max_length=1000)
    allowed_domains: Optional[list[str]] = Field(default=None, max_length=20)
    conversation_id: Optional[str] = Field(default=None, max_length=200)
    project_id: Optional[str] = Field(default=None, max_length=200)
    revision: Optional[int] = Field(default=None, ge=1)

    @field_validator("objective")
    @classmethod
    def _check_objective(cls, value: Any) -> Optional[str]:
        return None if value is None else _validate_objective(value)

    @field_validator("scope")
    @classmethod
    def _check_scope(cls, value: Any) -> Optional[str]:
        return None if value is None else _validate_scope(value)

    @field_validator("questions")
    @classmethod
    def _check_questions(cls, value: Any) -> Optional[list[str]]:
        return None if value is None else svc.normalize_questions(value)

    @field_validator("allowed_domains")
    @classmethod
    def _check_domains(cls, value: Any) -> Optional[list[str]]:
        return None if value is None else svc.normalize_allowed_domains(value)


class DeepResearchStart(BaseModel):
    revision: int = Field(ge=1)
    idempotency_key: str = Field(min_length=1, max_length=200)


@router.post("/plans", status_code=201)
async def create_plan(body: DeepResearchCreate, current_user: dict = Depends(get_current_user)):
    try:
        job = await svc.create_job(
            current_user["id"],
            objective=body.objective,
            questions=body.questions,
            scope=body.scope,
            allowed_domains=body.allowed_domains,
            conversation_id=body.conversation_id,
            project_id=body.project_id,
        )
        settings = await svc.load_settings()
        return svc.serialize_job(job, settings)
    except svc.DeepResearchError as exc:
        raise _http_error(exc) from exc
    except ValueError as exc:
        raise _http_error(exc) from exc


@router.get("/plans/{research_id}")
async def get_plan(research_id: str, current_user: dict = Depends(get_current_user)):
    try:
        job = await svc.get_job(current_user["id"], research_id)
        settings = await svc.load_settings()
        return svc.serialize_job(job, settings)
    except svc.DeepResearchError as exc:
        raise _http_error(exc) from exc


@router.patch("/plans/{research_id}")
async def update_plan(research_id: str, body: DeepResearchUpdate, current_user: dict = Depends(get_current_user)):
    try:
        updates = body.model_dump(exclude_unset=True)
        expected_revision = updates.pop("revision", None)
        job = await svc.update_job(
            current_user["id"],
            research_id,
            updates=updates,
            expected_revision=expected_revision,
        )
        settings = await svc.load_settings()
        return svc.serialize_job(job, settings)
    except svc.DeepResearchError as exc:
        raise _http_error(exc) from exc
    except ValueError as exc:
        raise _http_error(exc) from exc


@router.post("/plans/{research_id}/start")
async def start_plan(research_id: str, body: DeepResearchStart, current_user: dict = Depends(get_current_user)):
    try:
        job, transitioned = await svc.start_job(
            current_user["id"],
            research_id,
            revision=body.revision,
            idempotency_key=body.idempotency_key,
        )
    except svc.DeepResearchError as exc:
        raise _http_error(exc) from exc
    except ValueError as exc:
        raise _http_error(exc) from exc
    if transitioned:
        svc.schedule_job_execution(research_id)
    settings = await svc.load_settings()
    return JSONResponse(status_code=202 if transitioned else 200, content=svc.serialize_job(job, settings))


@router.get("/conversations/{conversation_id}/plans")
async def list_conversation_plans(conversation_id: str, current_user: dict = Depends(get_current_user)):
    """Histórico servidor das pesquisas da conversa (reabertura sem depósito local).

    Disponível com a flag desligada (consulta preservada no rollback);
    404 para conversa inexistente ou de outra conta.
    """
    try:
        jobs = await svc.list_jobs_for_conversation(current_user["id"], conversation_id)
        settings = await svc.load_settings()
        return [svc.serialize_job(job, settings) for job in jobs]
    except svc.DeepResearchError as exc:
        raise _http_error(exc) from exc


@router.post("/plans/{research_id}/cancel")
async def cancel_plan(research_id: str, current_user: dict = Depends(get_current_user)):
    try:
        job = await svc.cancel_job(current_user["id"], research_id)
        settings = await svc.load_settings()
        return svc.serialize_job(job, settings)
    except svc.DeepResearchError as exc:
        raise _http_error(exc) from exc


class DeepResearchSettingsOut(BaseModel):
    enabled: bool
    limits: dict[str, int]


@router.get("/settings", response_model=DeepResearchSettingsOut)
async def get_deep_research_settings(current_user: dict = Depends(get_current_user)):
    settings = await svc.load_settings()
    return DeepResearchSettingsOut(
        enabled=settings.enabled,
        limits=settings.limits_dict(),
    )
