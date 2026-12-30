"""Run submission and read-only lifecycle endpoints."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException, Query, Request, status
from fastapi.responses import FileResponse

from quality_flow.api.dependencies import ApiDependencies
from quality_flow.api.schemas import (
    ArtifactsResponse,
    CasesResponse,
    EventsResponse,
    RunCreateRequest,
    RunResponse,
    RunsResponse,
    artifact_responses,
    case_responses,
    event_responses,
    run_summary_response,
    run_response,
)
from quality_flow.application.run_service import IdempotencyConflict
from quality_flow.domain.enums import RunStatus
from quality_flow.infrastructure.artifacts import ArtifactStoreError
from quality_flow.suites.registry import InvalidSuiteParameter, UnknownSuiteError


router = APIRouter(prefix="/api/v1/runs", tags=["runs"])


def _dependencies(request: Request) -> ApiDependencies:
    return request.app.state.dependencies


def _read_run(run_id: UUID, dependencies: ApiDependencies):
    run = dependencies.run_reader.get_run(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="run not found")
    return run


@router.post(
    "", response_model=RunResponse, status_code=status.HTTP_202_ACCEPTED,
    responses={409: {"description": "The key belongs to a different test intent."}},
)
def create_run(
    body: RunCreateRequest,
    request: Request,
    idempotency_key: Annotated[
        str | None, Header(alias="Idempotency-Key", max_length=255)
    ] = None,
) -> RunResponse:
    if idempotency_key is None or not idempotency_key.strip():
        raise HTTPException(status_code=422, detail="Idempotency-Key must be non-empty")
    dependencies = _dependencies(request)
    try:
        created = dependencies.run_service.create_run(
            body.suite_id,
            idempotency_key,
            body.parameters,
            request_body=body.request_body,
        )
    except UnknownSuiteError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except IdempotencyConflict as error:
        raise HTTPException(status_code=409, detail="idempotency_conflict") from error
    except (InvalidSuiteParameter, ValueError) as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    run = dependencies.run_reader.get_run(created.run_id)
    if run is None:
        raise HTTPException(status_code=503, detail="persisted run is unavailable")
    return run_response(run)


@router.get("", response_model=RunsResponse)
def get_runs(
    request: Request,
    limit: int = Query(default=50, ge=1, le=100),
    status_filter: RunStatus | None = Query(default=None, alias="status"),
    suite_id: str | None = Query(default=None, min_length=1, max_length=255),
) -> RunsResponse:
    dependencies = _dependencies(request)
    return RunsResponse(
        runs=[
            run_summary_response(run)
            for run in dependencies.run_reader.list_runs(
                limit, status_filter, suite_id
            )
        ]
    )


@router.get("/{run_id}", response_model=RunResponse)
def get_run(run_id: UUID, request: Request) -> RunResponse:
    return run_response(_read_run(run_id, _dependencies(request)))


@router.get("/{run_id}/cases", response_model=CasesResponse)
def get_cases(run_id: UUID, request: Request) -> CasesResponse:
    return CasesResponse(
        cases=case_responses(_read_run(run_id, _dependencies(request)))
    )


@router.get("/{run_id}/events", response_model=EventsResponse)
def get_events(run_id: UUID, request: Request) -> EventsResponse:
    return EventsResponse(events=event_responses(_read_run(run_id, _dependencies(request))))


@router.get("/{run_id}/artifacts", response_model=ArtifactsResponse)
def get_artifacts(run_id: UUID, request: Request) -> ArtifactsResponse:
    return ArtifactsResponse(
        artifacts=artifact_responses(_read_run(run_id, _dependencies(request)))
    )


_ARTIFACT_FILENAMES = {
    "stdout": "stdout.log",
    "stderr": "stderr.log",
    "junit_xml": "junit.xml",
    "locust_stats": "locust_stats.csv",
    "workflow_report": "workflow-report.json",
    "agent_eval_report": "agent-eval-report.json",
}


@router.get("/{run_id}/artifacts/{artifact_id}/content")
def get_artifact_content(
    run_id: UUID,
    artifact_id: UUID,
    request: Request,
    download: bool = False,
) -> FileResponse:
    dependencies = _dependencies(request)
    run = _read_run(run_id, dependencies)
    artifact = next(
        (
            candidate
            for candidate in getattr(run, "artifacts", [])
            if candidate.artifact_id == artifact_id
        ),
        None,
    )
    if artifact is None or dependencies.artifact_store is None:
        raise HTTPException(status_code=404, detail="artifact not found")
    try:
        path = dependencies.artifact_store.resolve(artifact.uri)
    except (ArtifactStoreError, OSError):
        raise HTTPException(status_code=404, detail="artifact not found") from None
    return FileResponse(
        path,
        media_type=artifact.artifact_metadata.get("mime_type")
        or "application/octet-stream",
        filename=_ARTIFACT_FILENAMES.get(artifact.artifact_type, "artifact.bin"),
        content_disposition_type="attachment" if download else "inline",
    )
