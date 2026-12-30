"""Long-running dispatcher and reconciler process entry points."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
import logging
import os
from pathlib import Path
import signal
from threading import Event

from quality_flow.application.dispatcher import OutboxDispatcher
from quality_flow.application.reconciler import (
    DEFAULT_QUEUE_TIMEOUT_SECONDS,
    LeaseReconciler,
)
from quality_flow.infrastructure.celery_app import CeleryRunPublisher, create_celery_app
from quality_flow.infrastructure.database import make_engine, make_session_factory
from quality_flow.infrastructure.outbox import SqlAlchemyOutboxStore


LOGGER = logging.getLogger(__name__)
PollAction = Callable[[], int]


def touch_heartbeat(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()


def poll_until_stopped(
    action: PollAction,
    *,
    stop: Event,
    interval_seconds: float,
    on_success: Callable[[], None] | None = None,
) -> None:
    """Poll a short transaction boundary until SIGTERM/SIGINT requests shutdown."""
    if interval_seconds <= 0:
        raise ValueError("poll interval must be positive")
    while not stop.is_set():
        try:
            action()
            if on_success is not None:
                on_success()
        except Exception:
            LOGGER.exception("poll failed; authoritative state remains in PostgreSQL")
        stop.wait(interval_seconds)


def _install_shutdown_handlers(stop: Event) -> None:
    def request_shutdown(_signum: int, _frame: object) -> None:
        stop.set()

    signal.signal(signal.SIGTERM, request_shutdown)
    signal.signal(signal.SIGINT, request_shutdown)


def run_dispatcher() -> None:
    database_url = os.environ.get(
        "DATABASE_URL",
        "postgresql+psycopg://quality_flow@localhost:5432/quality_flow",
    )
    redis_url = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
    queue_name = os.environ.get("QUALITY_FLOW_QUEUE", "quality-flow")
    interval = float(os.environ.get("QUALITY_FLOW_DISPATCH_INTERVAL_SECONDS", "0.5"))
    engine = make_engine(database_url)
    session_factory = make_session_factory(engine)
    celery_app = create_celery_app(redis_url, queue_name=queue_name)
    publisher = CeleryRunPublisher(celery_app, queue_name=queue_name)
    dispatcher = OutboxDispatcher(
        SqlAlchemyOutboxStore(session_factory), publisher.publish
    )
    stop = Event()
    heartbeat_path = Path(
        os.environ.get("QUALITY_FLOW_HEALTH_ROOT", "/runtime/health")
    ) / "dispatcher"
    _install_shutdown_handlers(stop)
    try:
        poll_until_stopped(
            dispatcher.dispatch_once,
            stop=stop,
            interval_seconds=interval,
            on_success=lambda: touch_heartbeat(heartbeat_path),
        )
    finally:
        celery_app.close()
        engine.dispose()


def _queue_timeout() -> timedelta:
    key = "QUALITY_FLOW_QUEUE_TIMEOUT_SECONDS"
    try:
        seconds = int(os.environ.get(key, DEFAULT_QUEUE_TIMEOUT_SECONDS))
        timeout = timedelta(seconds=seconds)
        # The reconciler must be able to subtract the timeout from UTC now.
        available = datetime.now(UTC) - datetime.min.replace(tzinfo=UTC)
        if timedelta(0) < timeout <= available:
            return timeout
    except (ValueError, OverflowError):
        pass
    raise ValueError(f"{key} must be a positive integer number of seconds")


def run_reconciler() -> None:
    database_url = os.environ.get(
        "DATABASE_URL",
        "postgresql+psycopg://quality_flow@localhost:5432/quality_flow",
    )
    interval = float(os.environ.get("QUALITY_FLOW_RECONCILE_INTERVAL_SECONDS", "2"))
    lease_seconds = float(os.environ.get("QUALITY_FLOW_LEASE_SECONDS", "30"))
    queue_timeout = _queue_timeout()
    engine = make_engine(database_url)
    try:
        session_factory = make_session_factory(engine)
        reconciler = LeaseReconciler(session_factory, queue_timeout=queue_timeout)
        stop = Event()
        heartbeat_path = Path(
            os.environ.get("QUALITY_FLOW_HEALTH_ROOT", "/runtime/health")
        ) / "reconciler"
        _install_shutdown_handlers(stop)
        poll_until_stopped(
            reconciler.reconcile_once,
            stop=stop,
            interval_seconds=min(interval, max(0.1, lease_seconds / 2)),
            on_success=lambda: touch_heartbeat(heartbeat_path),
        )
    finally:
        engine.dispose()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=("dispatcher", "reconciler"))
    args = parser.parse_args(argv)
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
    if args.role == "dispatcher":
        run_dispatcher()
    else:
        run_reconciler()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
