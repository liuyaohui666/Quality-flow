from datetime import timedelta
from unittest.mock import Mock

import pytest

from quality_flow import runtime
from quality_flow.application.reconciler import LeaseReconciler


@pytest.mark.parametrize(("value", "seconds"), [(None, 300), ("41", 41)])
def test_reconciler_runtime_wires_queue_timeout(monkeypatch, value, seconds):
    key = "QUALITY_FLOW_QUEUE_TIMEOUT_SECONDS"
    if value is None:
        monkeypatch.delenv(key, raising=False)
    else:
        monkeypatch.setenv(key, value)
    engine = Mock()
    factory = Mock()
    reconciler = Mock()
    poll = Mock()
    monkeypatch.setattr(runtime, "make_engine", Mock(return_value=engine))
    monkeypatch.setattr(runtime, "make_session_factory", Mock(return_value=factory))
    monkeypatch.setattr(runtime, "LeaseReconciler", reconciler)
    monkeypatch.setattr(runtime, "_install_shutdown_handlers", Mock())
    monkeypatch.setattr(runtime, "poll_until_stopped", poll)

    runtime.run_reconciler()

    reconciler.assert_called_once_with(
        factory, queue_timeout=timedelta(seconds=seconds)
    )
    assert poll.call_args.args == (reconciler.return_value.reconcile_once,)
    engine.dispose.assert_called_once()


@pytest.mark.parametrize("seconds", [0, -1])
def test_non_positive_queue_timeout_is_rejected(seconds):
    with pytest.raises(ValueError, match="queue timeout"):
        LeaseReconciler(Mock(), queue_timeout=timedelta(seconds=seconds))


@pytest.mark.parametrize("value", ["0", "-2", "1.5", "invalid", str(10**12), "9" * 30])
def test_invalid_queue_timeout_fails_before_polling(monkeypatch, value):
    monkeypatch.setenv("QUALITY_FLOW_QUEUE_TIMEOUT_SECONDS", value)
    engine = Mock()
    monkeypatch.setattr(runtime, "make_engine", engine)
    monkeypatch.setattr(runtime, "poll_until_stopped", Mock())
    monkeypatch.setattr(runtime, "_install_shutdown_handlers", Mock())
    with pytest.raises(ValueError, match="QUALITY_FLOW_QUEUE_TIMEOUT_SECONDS"):
        runtime.run_reconciler()
    engine.assert_not_called()
