"""Recover unclaimed dispatches and expired worker leases independently."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from quality_flow.domain.enums import AttemptStatus, RunOutcome, RunStatus
from quality_flow.domain.state_machine import (
    ensure_attempt_transition,
    ensure_run_transition,
)
from quality_flow.infrastructure.database import SessionFactory
from quality_flow.infrastructure.models import OutboxEvent, Run, RunAttempt, RunEvent


DEFAULT_QUEUE_TIMEOUT_SECONDS = 300
_REDELIVERY = "run.queue_redelivery_scheduled"
_DISPATCH_TYPES = ("run.queued", "run.retry_scheduled", _REDELIVERY)


def _allows_worker_lost_retry(run: Run, attempt: RunAttempt) -> bool:
    snapshot = run.suite_snapshot
    if type(snapshot) is not dict:
        return False
    raw = snapshot.get("retry_policy")
    if type(raw) is not dict or set(raw) != {"max_attempts", "retry_on"}:
        return False
    max_attempts = raw.get("max_attempts")
    retry_on = raw.get("retry_on")
    return (
        type(max_attempts) is int
        and max_attempts == 2
        and type(retry_on) is list
        and retry_on == ["worker_lost"]
        and type(attempt.attempt_no) is int
        and attempt.attempt_no == 1
    )


def _queue_source(run: Run, rows: list[OutboxEvent]) -> OutboxEvent | None:
    """Only a new run or an explicitly authorized retry may be redelivered."""
    if not run.attempts and run.started_at is None:
        source_type = "run.queued"
    elif (
        len(run.attempts) == 1
        and run.attempts[0].status is AttemptStatus.ABANDONED
        and _allows_worker_lost_retry(run, run.attempts[0])
    ):
        source_type = "run.retry_scheduled"
    else:
        return None
    # Missing or damaged links must not restore an already spent budget.
    source_ids = {
        str(row.outbox_event_id) for row in rows if row.event_type != _REDELIVERY
    }
    for row in rows:
        if row.event_type == _REDELIVERY:
            parent = (
                row.payload.get("source_event_id")
                if isinstance(row.payload, dict)
                else None
            )
            if not isinstance(parent, str) or parent not in source_ids:
                return None
    sources = [row for row in rows if row.event_type == source_type]
    return sources[0] if len(sources) == 1 else None


class LeaseReconciler:
    def __init__(
        self,
        session_factory: SessionFactory,
        *,
        batch_size: int = 100,
        queue_timeout: timedelta = timedelta(seconds=DEFAULT_QUEUE_TIMEOUT_SECONDS),
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if queue_timeout <= timedelta(0):
            raise ValueError("queue timeout must be positive")
        self._session_factory = session_factory
        self._batch_size = batch_size
        self._queue_timeout = queue_timeout
        self._clock = clock or (lambda: datetime.now(UTC))

    def reconcile_once(self, *, now: datetime | None = None) -> int:
        reconciled_at = now or self._clock()
        with self._session_factory() as session:
            candidates = session.execute(
                select(
                    RunAttempt.run_id,
                    RunAttempt.attempt_id,
                    RunAttempt.lease_token,
                )
                .where(
                    RunAttempt.status == AttemptStatus.RUNNING,
                    RunAttempt.lease_expires_at <= reconciled_at,
                )
                .order_by(RunAttempt.lease_expires_at, RunAttempt.attempt_id)
                .limit(self._batch_size)
            ).all()

        reconciled = 0
        for run_id, attempt_id, candidate_lease_token in candidates:
            with self._session_factory.begin() as session:
                run = session.scalar(
                    select(Run)
                    .where(
                        Run.run_id == run_id,
                        Run.status == RunStatus.RUNNING,
                    )
                    .with_for_update(skip_locked=True)
                )
                if run is None:
                    continue
                attempt = session.scalar(
                    select(RunAttempt)
                    .where(
                        RunAttempt.run_id == run_id,
                        RunAttempt.attempt_id == attempt_id,
                    )
                    .with_for_update(skip_locked=True)
                )
                if (
                    run.status is not RunStatus.RUNNING
                    or attempt is None
                    or attempt.status is not AttemptStatus.RUNNING
                    or attempt.lease_token != candidate_lease_token
                    or attempt.lease_expires_at is None
                    or attempt.lease_expires_at > reconciled_at
                ):
                    continue

                ensure_attempt_transition(attempt.status, AttemptStatus.ABANDONED)
                attempt.status = AttemptStatus.ABANDONED
                attempt.finished_at = reconciled_at
                attempt.failure_reason = "worker lease expired"

                if _allows_worker_lost_retry(run, attempt):
                    ensure_run_transition(run.status, RunStatus.QUEUED)
                    run.status = RunStatus.QUEUED
                    run.outcome = RunOutcome.UNKNOWN
                    run.finished_at = None
                    run.updated_at = reconciled_at
                    session.add(
                        RunEvent(
                            run_id=run_id,
                            event_type="run.retry_scheduled",
                            payload={
                                "status": RunStatus.QUEUED.value,
                                "outcome": RunOutcome.UNKNOWN.value,
                                "attempt_no": attempt.attempt_no,
                                "next_attempt_no": attempt.attempt_no + 1,
                                "reason": "worker_lost",
                            },
                            created_at=reconciled_at,
                        )
                    )
                    session.add(
                        OutboxEvent(
                            aggregate_type="run",
                            aggregate_id=run_id,
                            event_type="run.retry_scheduled",
                            payload={"run_id": str(run_id)},
                            created_at=reconciled_at,
                        )
                    )
                else:
                    ensure_run_transition(run.status, RunStatus.INFRA_FAILED)
                    run.status = RunStatus.INFRA_FAILED
                    run.outcome = RunOutcome.UNKNOWN
                    run.finished_at = reconciled_at
                    run.updated_at = reconciled_at
                    session.add(
                        RunEvent(
                            run_id=run_id,
                            event_type="run.abandoned",
                            payload={
                                "status": RunStatus.INFRA_FAILED.value,
                                "outcome": RunOutcome.UNKNOWN.value,
                                "attempt_status": AttemptStatus.ABANDONED.value,
                                "attempt_id": str(attempt_id),
                            },
                            created_at=reconciled_at,
                        )
                    )
                reconciled += 1
        return reconciled + self._recover_queued(reconciled_at)

    def _recover_queued(self, now: datetime) -> int:
        cutoff = now - self._queue_timeout
        dispatches = (
            OutboxEvent.aggregate_type == "run",
            OutboxEvent.event_type.in_(_DISPATCH_TYPES),
        )
        # NULL first deliberately excludes a run with any pending dispatch.
        # Filter before LIMIT so a stuck publisher cannot starve other runs.
        newest_first = OutboxEvent.published_at.desc().nulls_first()
        latest_publish = (
            select(OutboxEvent.published_at)
            .where(*dispatches, OutboxEvent.aggregate_id == Run.run_id)
            .order_by(newest_first)
            .limit(1)
            .scalar_subquery()
        )
        with self._session_factory.begin() as session:
            runs = session.scalars(
                select(Run)
                .where(Run.status == RunStatus.QUEUED, latest_publish <= cutoff)
                .order_by(Run.created_at, Run.run_id)
                .limit(self._batch_size)
                .with_for_update(skip_locked=True)
                .options(selectinload(Run.attempts))
            ).all()
            if not runs:
                return 0

            # Re-read after taking the same Run lock as claim_queued_run.
            # Another reconciler may have committed a new dispatch since
            # the candidate query took its PostgreSQL statement snapshot.
            history: dict[UUID, list[OutboxEvent]] = defaultdict(list)
            run_ids = [run.run_id for run in runs]
            for row in session.scalars(
                select(OutboxEvent)
                .where(*dispatches, OutboxEvent.aggregate_id.in_(run_ids))
                .order_by(newest_first)
            ):
                history[row.aggregate_id].append(row)

            recovered = 0
            for run in runs:
                rows = history[run.run_id]
                published_at = rows[0].published_at if rows else None
                if published_at is None or published_at > cutoff:
                    continue
                self._handle_unclaimed(session, run, rows, published_at, now)
                recovered += 1
            return recovered

    def _handle_unclaimed(
        self,
        session: Session,
        run: Run,
        rows: list[OutboxEvent],
        published_at: datetime,
        now: datetime,
    ) -> None:
        # Each original dispatch owns one redelivery. A later worker_lost
        # retry has its own source ID, even if timestamps happen to tie.
        source = _queue_source(run, rows)
        source_id = str(source.outbox_event_id) if source else None
        reason = "worker_claim_timeout" if source else "invalid_queue_history"
        if source_id and not any(
            row.event_type == _REDELIVERY
            and row.payload.get("source_event_id") == source_id
            for row in rows
        ):
            event_type = _REDELIVERY
            session.add(
                OutboxEvent(
                    aggregate_type="run",
                    aggregate_id=run.run_id,
                    event_type=event_type,
                    payload={"run_id": str(run.run_id), "source_event_id": source_id},
                    created_at=now,
                )
            )
        else:
            event_type = "run.queue_expired"
            ensure_run_transition(run.status, RunStatus.INFRA_FAILED)
            run.status = RunStatus.INFRA_FAILED
            run.outcome = RunOutcome.UNKNOWN
            run.finished_at = now

        run.updated_at = now
        session.add(
            RunEvent(
                run_id=run.run_id,
                event_type=event_type,
                payload={
                    "status": run.status.value,
                    "outcome": run.outcome.value,
                    "reason": reason,
                    "next_attempt_no": len(run.attempts) + 1,
                    "timeout_seconds": self._queue_timeout.total_seconds(),
                    "published_at": published_at.astimezone(UTC).isoformat(),
                },
                created_at=now,
            )
        )
