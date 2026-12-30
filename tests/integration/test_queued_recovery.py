"""Dropped messages between successful publication and worker claim."""

import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import json
import os
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock
from uuid import uuid4

import pytest
from redis import Redis
from sqlalchemy import delete, select
from sqlalchemy.orm import Session, sessionmaker

from quality_flow.api.dependencies import SqlAlchemyRunReader
from quality_flow.api.schemas import event_responses, run_response
from quality_flow.application.dispatcher import OutboxDispatcher
from quality_flow.application.reconciler import LeaseReconciler
from quality_flow.application.run_service import RunService
from quality_flow.application.worker import RunWorker
from quality_flow.domain.enums import AttemptStatus, RunOutcome, RunStatus
from quality_flow.infrastructure.artifacts import FileArtifactStore
from quality_flow.infrastructure.celery_app import CeleryRunPublisher, EXECUTE_RUN_TASK
from quality_flow.infrastructure.database import (
    SqlAlchemyUnitOfWork,
    make_engine,
    make_session_factory,
)
from quality_flow.infrastructure.models import OutboxEvent, Run
from quality_flow.infrastructure.outbox import SqlAlchemyOutboxStore
from quality_flow.infrastructure.repositories import LeaseLostError
from quality_flow.runners.base import GateResult, RunnerOutcome
from quality_flow.suites.registry import SuiteRegistry
from quality_flow.worker.tasks import create_worker_celery_app


TIMEOUT = timedelta(seconds=41)
TICK = timedelta(microseconds=1)


@pytest.fixture(scope="module")
def session_factory():
    engine = make_engine(os.environ["DATABASE_URL"])
    try:
        yield make_session_factory(engine)
    finally:
        engine.dispose()


@pytest.fixture
def service(session_factory):
    # As in the worker integration suite, use a disposable migrated database.
    with session_factory.begin() as session:
        session.execute(delete(OutboxEvent))
        session.execute(delete(Run))
    root = Path(__file__).resolve().parents[2]
    registry = SuiteRegistry.from_yaml(root / "config" / "suites.yaml", root)
    return RunService(lambda: SqlAlchemyUnitOfWork(session_factory), registry)


def test_published_but_unclaimed_run_gets_one_new_dispatch(session_factory, service):
    created = service.create_run("demo-api", "lost-message", {"scenario": "ok"})
    store = SqlAlchemyOutboxStore(session_factory)
    published = created.created_at + timedelta(seconds=1)
    dispatcher = OutboxDispatcher(store, lambda **kw: None, clock=lambda: published)
    assert dispatcher.dispatch_once() == 1
    assert store.pending(10) == ()

    due = published + timedelta(hours=1)
    assert LeaseReconciler(session_factory).reconcile_once(now=due) == 1
    assert LeaseReconciler(session_factory).reconcile_once(now=due) == 0
    pending = store.pending(10)
    assert len(pending) == 1
    assert pending[0].run_id == created.run_id
    assert pending[0].publish_attempts == 0
    with session_factory() as session:
        run = session.get(Run, created.run_id)
        assert run.status is RunStatus.QUEUED
        assert run.outcome is RunOutcome.UNKNOWN
        assert run.attempts == []
        assert run.started_at is run.finished_at is None
        assert {event.event_type for event in run.events} == {
            "run.queued",
            "run.queue_redelivery_scheduled",
        }
        original = session.scalar(
            select(OutboxEvent).where(OutboxEvent.event_type == "run.queued")
        )
        assert original.published_at == published
        assert original.outbox_event_id != pending[0].event_id


def _publish(store, when):
    assert (
        OutboxDispatcher(store, lambda **kw: None, clock=lambda: when).dispatch_once()
        == 1
    )


def _race_reconcilers(session_factory, when):
    barrier = Barrier(2)

    def reconcile():
        barrier.wait(timeout=10)
        return LeaseReconciler(session_factory, queue_timeout=TIMEOUT).reconcile_once(
            now=when
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        contenders = [pool.submit(reconcile) for _ in range(2)]
        assert sorted(f.result(timeout=10) for f in contenders) == [0, 1]


def test_each_publication_gets_a_full_timeout_then_expires_once(
    session_factory, service
):
    created = service.create_run("demo-api", "both-lost", {"scenario": "ok"})
    store = SqlAlchemyOutboxStore(session_factory)
    reconciler = LeaseReconciler(session_factory, queue_timeout=TIMEOUT)
    published = created.created_at + timedelta(hours=1)
    assert reconciler.reconcile_once(now=published) == 0  # first dispatch still pending
    _publish(store, published)
    assert reconciler.reconcile_once(now=published + TIMEOUT - TICK) == 0
    _race_reconcilers(session_factory, published + TIMEOUT)

    second = published + timedelta(days=1)
    assert reconciler.reconcile_once(now=second) == 0  # pending redelivery
    _publish(store, second)
    deadline = second + TIMEOUT
    assert reconciler.reconcile_once(now=deadline - TICK) == 0
    _race_reconcilers(session_factory, deadline)
    assert reconciler.reconcile_once(now=deadline + TIMEOUT) == 0
    assert store.pending(10) == ()
    with SqlAlchemyUnitOfWork(session_factory) as uow:
        assert uow.runs.claim_queued_run(created.run_id, now=deadline + TICK) is None

    stored = SqlAlchemyRunReader(session_factory).get_run(created.run_id)
    public = run_response(stored)
    assert (public.status, public.outcome) == ("infra_failed", "unknown")
    assert public.timestamps.finished_at == deadline
    assert public.timestamps.started_at is None
    assert public.attempts == public.metrics == public.artifacts == public.gates == []
    assert public.case_summary.total == 0
    events = event_responses(stored)
    assert [event.event_type for event in events] == [
        "run.queued",
        "run.queue_redelivery_scheduled",
        "run.queue_expired",
    ]
    assert (events[-1].status, events[-1].outcome) == ("infra_failed", "unknown")
    expired = next(e for e in stored.events if e.event_type == "run.queue_expired")
    assert expired.payload["next_attempt_no"] == 1
    assert expired.payload["timeout_seconds"] == 41
    assert expired.payload["reason"] == "worker_claim_timeout"
    assert expired.payload["published_at"] == second.isoformat()


def test_expired_retry_cannot_accept_stale_result_or_create_a_third_attempt(
    session_factory, service
):
    created = service.create_run("demo-api", "lost-retry", {"scenario": "ok"})
    store = SqlAlchemyOutboxStore(session_factory)
    recovered = LeaseReconciler(session_factory, queue_timeout=TIMEOUT)
    first = created.created_at
    _publish(store, first)
    assert recovered.reconcile_once(now=first + TIMEOUT) == 1
    _publish(store, first + TIMEOUT)
    with SqlAlchemyUnitOfWork(session_factory) as uow:
        run = uow.runs.claim_queued_run(created.run_id, now=first + TIMEOUT + TICK)
        attempt = run.attempts[0]
        uow.commit()

    retry = attempt.lease_expires_at
    assert recovered.reconcile_once(now=retry) == 1
    assert recovered.reconcile_once(now=retry + TIMEOUT) == 0  # retry pending
    published = retry + TIMEOUT
    _publish(store, published)
    assert recovered.reconcile_once(now=published + TIMEOUT - TICK) == 0
    _race_reconcilers(session_factory, published + TIMEOUT)
    _publish(store, published + TIMEOUT)
    deadline = published + 2 * TIMEOUT
    _race_reconcilers(session_factory, deadline)
    with SqlAlchemyUnitOfWork(session_factory) as uow:
        with pytest.raises(LeaseLostError):
            uow.runs.record_terminal_result(
                created.run_id,
                attempt.attempt_id,
                attempt.lease_token,
                AttemptStatus.PASSED,
                RunOutcome.PASSED,
                now=retry - TICK,
            )
    with SqlAlchemyUnitOfWork(session_factory) as uow:
        assert uow.runs.claim_queued_run(created.run_id, now=deadline + TICK) is None
    with session_factory() as session:
        run = session.get(Run, created.run_id)
        assert run.status is RunStatus.INFRA_FAILED
        assert run.outcome is RunOutcome.UNKNOWN
        assert run.finished_at == deadline
        assert [a.status for a in run.attempts] == [AttemptStatus.ABANDONED]
        assert sorted(
            e.payload["next_attempt_no"]
            for e in run.events
            if e.event_type == "run.queue_redelivery_scheduled"
        ) == [1, 2]
        assert sum(e.event_type == "run.retry_scheduled" for e in run.events) == 1
        assert len(session.scalars(select(OutboxEvent)).all()) == 4
        assert store.pending(10) == ()


def test_batch_skips_pending_and_locked_runs_without_starvation(
    session_factory, service
):
    pending, locked, ready = [
        service.create_run("demo-api", key, {"scenario": "ok"})
        for key in ("pending", "locked", "ready")
    ]
    store = SqlAlchemyOutboxStore(session_factory)
    now = ready.created_at + TIMEOUT
    for item in store.pending(10):
        if item.run_id != pending.run_id:
            assert store.mark_published(item.event_id, ready.created_at)
    reconciler = LeaseReconciler(session_factory, batch_size=1, queue_timeout=TIMEOUT)
    with SqlAlchemyUnitOfWork(session_factory) as uow:
        assert uow.runs.claim_queued_run(locked.run_id, now=now) is not None
        assert reconciler.reconcile_once(now=now) == 1
        uow.commit()
    assert {row.run_id for row in store.pending(10)} == {pending.run_id, ready.run_id}
    assert reconciler.reconcile_once(now=now) == 0


def test_recovery_flush_failure_preserves_original_budget(session_factory, service):
    created = service.create_run("demo-api", "rollback", {"scenario": "ok"})
    store = SqlAlchemyOutboxStore(session_factory)
    _publish(store, created.created_at)
    due = created.created_at + TIMEOUT

    class FailAfterInsert(Session):
        def flush(self, objects=None):
            new_dispatch = any(isinstance(row, OutboxEvent) for row in self.new)
            super().flush(objects)
            if new_dispatch:
                raise RuntimeError("rollback redelivery")

    faulty = sessionmaker(bind=session_factory.kw["bind"], class_=FailAfterInsert)
    with pytest.raises(RuntimeError, match="rollback redelivery"):
        LeaseReconciler(faulty, queue_timeout=TIMEOUT).reconcile_once(now=due)
    assert store.pending(10) == ()
    with session_factory() as session:
        stored = session.get(Run, created.run_id)
        assert stored.version == 1
        assert [e.event_type for e in stored.events] == ["run.queued"]
    _race_reconcilers(session_factory, due)
    assert len(store.pending(10)) == 1


def _workflow_run(service):
    return service.create_run(
        "demo-workflow",
        "side-effects",
        {},
        request_body={"name": "Ada", "updated_name": "Grace"},
    )


def test_delayed_original_and_redelivery_execute_the_workflow_only_once(
    session_factory, service, tmp_path
):
    created = _workflow_run(service)
    now = created.created_at
    store = SqlAlchemyOutboxStore(session_factory)
    runner = Mock()
    runner.run.return_value = RunnerOutcome(
        attempt_status=AttemptStatus.PASSED,
        exit_code=0,
        started_at=now + TIMEOUT,
        finished_at=now + TIMEOUT,
        gate_result=GateResult(True, (), {}),
    )
    worker = RunWorker(
        session_factory,
        runners={"workflow": runner},
        artifact_store=FileArtifactStore(tmp_path / "artifacts"),
        workspace_root=tmp_path / "workspace",
        staging_root=tmp_path / "staging",
        clock=lambda: now + TIMEOUT,
    )
    queue = f"qf-recovery-{uuid4().hex}"
    broker = os.environ["TASK7_REDIS_URL"]
    app = create_worker_celery_app(
        broker, queue_name=queue, worker_factory=lambda: worker
    )
    publisher = CeleryRunPublisher(app, queue_name=queue)
    client = Redis.from_url(broker)

    def publish_and_remove(when):
        assert (
            OutboxDispatcher(
                store, publisher.publish, clock=lambda: when
            ).dispatch_once()
            == 1
        )
        envelope = json.loads(client.lpop(queue))
        assert envelope["headers"]["task"] == EXECUTE_RUN_TASK
        kwargs = json.loads(base64.b64decode(envelope["body"]))[1]
        assert set(kwargs) == {"run_id", "event_id"}
        assert kwargs["run_id"] == str(created.run_id)
        assert client.llen(queue) == 0
        return kwargs

    try:
        original = publish_and_remove(now)
        _race_reconcilers(session_factory, now + TIMEOUT)
        duplicate = publish_and_remove(now + TIMEOUT)
        assert duplicate["event_id"] != original["event_id"]
        barrier = Barrier(2)

        def deliver(kwargs):
            barrier.wait(timeout=10)
            return app.tasks[EXECUTE_RUN_TASK].run(**kwargs)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(deliver, (original, duplicate), timeout=15))
        assert sorted(results) == [False, True]
        runner.run.assert_called_once()
        assert app.tasks[EXECUTE_RUN_TASK].run(**original) is False
        assert (
            LeaseReconciler(session_factory).reconcile_once(
                now=now + timedelta(hours=1)
            )
            == 0
        )
        with session_factory() as session:
            stored = session.get(Run, created.run_id)
            assert [a.status for a in stored.attempts] == [AttemptStatus.PASSED]
            assert (stored.status, stored.outcome) == (
                RunStatus.COMPLETED,
                RunOutcome.PASSED,
            )
    finally:
        app.close()
        client.delete(queue, f"_kombu.binding.{queue}")
        client.close()


def test_lost_worker_on_a_side_effect_suite_never_creates_another_dispatch(
    session_factory, service
):
    created = _workflow_run(service)
    store = SqlAlchemyOutboxStore(session_factory)
    _publish(store, created.created_at)
    with SqlAlchemyUnitOfWork(session_factory) as uow:
        run = uow.runs.claim_queued_run(created.run_id, now=created.created_at)
        expiry = run.attempts[0].lease_expires_at
        uow.commit()
    reconciler = LeaseReconciler(session_factory, queue_timeout=TIMEOUT)
    assert reconciler.reconcile_once(now=expiry + TIMEOUT) == 1
    assert reconciler.reconcile_once(now=expiry + 2 * TIMEOUT) == 0
    with session_factory() as session:
        stored = session.get(Run, created.run_id)
        assert stored.status is RunStatus.INFRA_FAILED
        assert [a.status for a in stored.attempts] == [AttemptStatus.ABANDONED]
        assert len(session.scalars(select(OutboxEvent)).all()) == 1
    assert store.pending(10) == ()


def test_invalid_requeue_cannot_replay_a_side_effect_or_starve_the_batch(
    session_factory, service
):
    created = _workflow_run(service)
    store = SqlAlchemyOutboxStore(session_factory)
    _publish(store, created.created_at)
    with SqlAlchemyUnitOfWork(session_factory) as uow:
        run = uow.runs.claim_queued_run(created.run_id, now=created.created_at)
        expiry = run.attempts[0].lease_expires_at
        uow.commit()
    reconciler = LeaseReconciler(session_factory, batch_size=1, queue_timeout=TIMEOUT)
    assert reconciler.reconcile_once(now=expiry) == 1
    # Simulate an invalid manual reset of a run whose suite forbids a retry.
    with session_factory.begin() as session:
        run = session.get(Run, created.run_id)
        run.status = RunStatus.QUEUED
        run.finished_at = None
    ready = service.create_run("demo-api", "next", {"scenario": "ok"})
    _publish(store, ready.created_at)
    due = max(ready.created_at, expiry) + TIMEOUT
    assert reconciler.reconcile_once(now=due) == 1
    assert reconciler.reconcile_once(now=due) == 1
    assert [item.run_id for item in store.pending(10)] == [ready.run_id]
    with session_factory() as session:
        stored = session.get(Run, created.run_id)
        assert stored.status is RunStatus.INFRA_FAILED
        assert [a.status for a in stored.attempts] == [AttemptStatus.ABANDONED]
        expired = [e for e in stored.events if e.event_type == "run.queue_expired"]
        assert [e.payload["reason"] for e in expired] == ["invalid_queue_history"]


def test_missing_source_link_cannot_reset_the_redelivery_limit(
    session_factory, service
):
    created = service.create_run("demo-api", "missing-link", {"scenario": "ok"})
    store = SqlAlchemyOutboxStore(session_factory)
    _publish(store, created.created_at)
    reconciler = LeaseReconciler(session_factory, queue_timeout=TIMEOUT)
    due = created.created_at + TIMEOUT
    assert reconciler.reconcile_once(now=due) == 1
    _publish(store, due)
    with session_factory.begin() as session:
        row = session.scalar(
            select(OutboxEvent).where(
                OutboxEvent.event_type == "run.queue_redelivery_scheduled"
            )
        )
        row.payload = {"run_id": str(created.run_id)}
    assert reconciler.reconcile_once(now=due + TIMEOUT) == 1
    assert store.pending(10) == ()
    with session_factory() as session:
        assert session.get(Run, created.run_id).status is RunStatus.INFRA_FAILED
