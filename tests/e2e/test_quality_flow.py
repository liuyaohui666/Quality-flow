from __future__ import annotations

from collections.abc import Iterator
import os
from pathlib import Path
import re
import time
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest


TERMINAL_STATUSES = {"completed", "infra_failed", "timed_out"}
SCENARIOS = (
    ("demo-api", "ok", "completed", "passed"),
    ("demo-api", "error", "completed", "failed"),
    ("demo-api", "slow", "timed_out", "unknown"),
    ("demo-load", "baseline", "completed", "passed"),
    ("demo-load", "degraded", "completed", "failed"),
)


@pytest.fixture(scope="session")
def api_client() -> Iterator[httpx.Client]:
    base_url = os.environ.get("QUALITY_FLOW_API_URL", "http://127.0.0.1:18000")
    with httpx.Client(base_url=base_url, timeout=10.0, trust_env=False) as client:
        yield client


def wait_for_terminal_run(
    api_client: httpx.Client,
    run_id: str,
    *,
    expected: tuple[str, str],
    timeout_seconds: float = 90,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_seconds
    last_observed: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        response = api_client.get(f"/api/v1/runs/{run_id}")
        response.raise_for_status()
        last_observed = response.json()
        if last_observed["status"] in TERMINAL_STATUSES:
            actual = (last_observed["status"], last_observed["outcome"])
            assert actual == expected, (
                f"run {run_id} reached unexpected terminal pair {actual}; "
                f"expected {expected}; payload={last_observed}"
            )
            return last_observed
        time.sleep(0.25)

    events = api_client.get(f"/api/v1/runs/{run_id}/events")
    event_payload = events.json() if events.is_success else {"status": events.status_code}
    pytest.fail(
        f"run {run_id} did not become terminal within {timeout_seconds}s; "
        f"last_observed={last_observed}; events={event_payload}"
    )


def _submit(
    api_client: httpx.Client, suite_id: str, scenario: str, *, key: str
) -> str:
    response = api_client.post(
        "/api/v1/runs",
        headers={"Idempotency-Key": key},
        json={"suite_id": suite_id, "parameters": {"scenario": scenario}},
    )
    assert response.status_code == 202, response.text
    return response.json()["run_id"]


def _assert_path_free(value: Any) -> None:
    if isinstance(value, dict):
        forbidden = {"uri", "path", "storage_uri", "working_directory"}
        assert forbidden.isdisjoint(value)
        for nested in value.values():
            _assert_path_free(nested)
    elif isinstance(value, list):
        for nested in value:
            _assert_path_free(nested)


def _observe_scenario(
    api_client: httpx.Client,
    suite_id: str,
    scenario: str,
    *,
    expected: tuple[str, str],
) -> dict[str, Any]:
    run_id = _submit(
        api_client,
        suite_id,
        scenario,
        key=f"e2e-{suite_id}-{scenario}-{uuid4()}",
    )
    run = wait_for_terminal_run(
        api_client, run_id, expected=expected, timeout_seconds=90
    )
    events_response = api_client.get(f"/api/v1/runs/{run_id}/events")
    artifacts_response = api_client.get(f"/api/v1/runs/{run_id}/artifacts")
    events_response.raise_for_status()
    artifacts_response.raise_for_status()
    return {
        "run": run,
        "events": events_response.json()["events"],
        "artifacts": artifacts_response.json()["artifacts"],
    }


@pytest.mark.parametrize(
    ("suite_id", "scenario", "status", "outcome"), SCENARIOS
)
def test_registered_demo_scenarios(
    api_client: httpx.Client,
    suite_id: str,
    scenario: str,
    status: str,
    outcome: str,
) -> None:
    evidence = _observe_scenario(
        api_client, suite_id, scenario, expected=(status, outcome)
    )
    run = evidence["run"]
    events = evidence["events"]
    artifacts = evidence["artifacts"]

    assert (run["status"], run["outcome"]) == (status, outcome)
    assert len(run["attempts"]) == 1
    assert [event["event_type"] for event in events].count("run.queued") == 1
    assert [event["event_type"] for event in events].count("run.started") == 1
    assert [event["event_type"] for event in events].count("run.finished") == 1
    terminal_events = [event for event in events if event["event_type"] == "run.finished"]
    assert [(event["status"], event["outcome"]) for event in terminal_events] == [
        (status, outcome)
    ]

    assert artifacts
    for artifact in artifacts:
        UUID(artifact["artifact_id"])
        UUID(artifact["attempt_id"])
        assert re.fullmatch(r"[0-9a-f]{64}", artifact["checksum"])
        assert artifact["size_bytes"] >= 0
        assert artifact["mime_type"] in {"application/xml", "text/csv", "text/plain"}
    _assert_path_free(run)
    _assert_path_free({"events": events, "artifacts": artifacts})

    if suite_id == "demo-api" and scenario != "slow":
        expected_summary = (
            {"total": 1, "passed": 1, "failed": 0, "errors": 0, "skipped": 0}
            if scenario == "ok"
            else {"total": 1, "passed": 0, "failed": 1, "errors": 0, "skipped": 0}
        )
        assert run["case_summary"] == expected_summary
        assert run["attempts"][0]["status"] == (
            "passed" if scenario == "ok" else "test_failed"
        )
        assert sorted(artifact["artifact_type"] for artifact in artifacts) == [
            "junit_xml",
            "stderr",
            "stdout",
        ]
        assert len(run["gates"]) == 1
        assert run["gates"][0]["gate_type"] == "functional"
        assert run["gates"][0]["passed"] is (scenario == "ok")
    elif scenario == "slow":
        assert run["attempts"][0]["status"] == "timed_out"
        assert run["case_summary"] == {
            "total": 0,
            "passed": 0,
            "failed": 0,
            "errors": 0,
            "skipped": 0,
        }
        assert run["gates"] == []
        assert all(artifact["artifact_type"] != "junit_xml" for artifact in artifacts)
    else:
        metrics = {metric["name"]: metric["value"] for metric in run["metrics"]}
        assert metrics["request_count"] >= 3
        assert metrics["failure_ratio"] == 0
        assert len(run["gates"]) == 1
        assert run["gates"][0]["gate_type"] == "performance"
        assert run["gates"][0]["passed"] is (scenario == "baseline")
        if scenario == "degraded":
            assert metrics["p95_ms"] > 250
            assert "p95_ms" in run["gates"][0]["reason_codes"]


def test_orderproof_runs_on_worker_and_reconciles_cases_gate_and_junit(api_client, tmp_path):
    from quality_flow.runners.parsers import parse_junit_xml
    from quality_flow.suites.registry import SuiteRegistry

    root = Path(__file__).resolve().parents[2]
    suite = SuiteRegistry.from_yaml(root / "config/suites.yaml", root).get("orderproof-api")
    expected = set(suite.gate_policy.required_cases)
    response = api_client.post(
        "/api/v1/runs",
        headers={"Idempotency-Key": f"e2e-orderproof-{uuid4()}"},
        json={"suite_id": suite.suite_id, "parameters": {}},
    )
    assert response.status_code == 202, response.text
    run_id = response.json()["run_id"]
    run = wait_for_terminal_run(
        api_client, run_id, expected=("completed", "passed"), timeout_seconds=120
    )
    assert len(run["attempts"]) == 1
    assert run["gates"] == [{"gate_type": "functional", "passed": True, "reason_codes": []}]
    assert run["case_summary"]["total"] == run["case_summary"]["passed"] >= len(expected) > 0
    cases = api_client.get(f"/api/v1/runs/{run_id}/cases").raise_for_status().json()["cases"]
    assert len(cases) == run["case_summary"]["total"]
    assert all(c["status"] == "passed" for c in cases)
    assert expected <= {c["node_id"] for c in cases}
    artifacts = api_client.get(f"/api/v1/runs/{run_id}/artifacts").raise_for_status().json()
    junit, = [a for a in artifacts["artifacts"] if a["artifact_type"] == "junit_xml"]
    report = api_client.get(
        f"/api/v1/runs/{run_id}/artifacts/{junit['artifact_id']}/content"
    ).raise_for_status()
    path = tmp_path / "worker.xml"
    path.write_bytes(report.content)
    parsed = parse_junit_xml(path)
    assert parsed.summary.total == parsed.summary.passed == len(cases)
    assert {c.node_id for c in parsed.cases} == {c["node_id"] for c in cases}


def test_dependent_http_workflow_runs_and_cleans_up(
    api_client: httpx.Client,
) -> None:
    headers = {"Idempotency-Key": f"e2e-demo-workflow-{uuid4()}"}
    response = api_client.post(
        "/api/v1/runs",
        headers=headers,
        json={
            "suite_id": "demo-workflow",
            "parameters": {},
            "request_body": {"name": "Ada", "updated_name": "Grace"},
        },
    )
    assert response.status_code == 202, response.text
    run_id = response.json()["run_id"]

    for name, expected in [("Ada", 202), ("Changed", 409)]:
        replay = api_client.post(
            "/api/v1/runs", headers=headers,
            json={"suite_id": "demo-workflow", "parameters": {},
                  "request_body": {"updated_name": "Grace", "name": name}},
        )
        assert replay.status_code == expected
        if expected == 202:
            assert replay.json()["run_id"] == run_id
        else:
            assert replay.json() == {"detail": "idempotency_conflict"}

    run = wait_for_terminal_run(
        api_client,
        run_id,
        expected=("completed", "passed"),
        timeout_seconds=90,
    )
    artifacts_response = api_client.get(f"/api/v1/runs/{run_id}/artifacts")
    artifacts_response.raise_for_status()
    artifacts = artifacts_response.json()["artifacts"]

    assert run["case_summary"] == {
        "total": 5,
        "passed": 5,
        "failed": 0,
        "errors": 0,
        "skipped": 0,
    }
    assert [(gate["gate_type"], gate["passed"]) for gate in run["gates"]] == [
        ("functional", True)
    ]
    assert len(artifacts) == 1
    assert artifacts[0]["artifact_type"] == "workflow_report"
    assert artifacts[0]["mime_type"] == "application/json"

    report_response = api_client.get(
        f"/api/v1/runs/{run_id}/artifacts/{artifacts[0]['artifact_id']}/content"
    )
    report_response.raise_for_status()
    report = report_response.json()
    assert report["workflow"] == "resource-lifecycle"
    assert [step["id"] for step in report["steps"]] == [
        "create",
        "read-created",
        "update",
        "read-updated",
        "delete",
    ]
    assert all(step["status"] == "passed" for step in report["steps"])


def test_agent_application_evaluation_persists_cases_metrics_and_report(
    api_client: httpx.Client,
) -> None:
    response = api_client.post(
        "/api/v1/runs",
        headers={"Idempotency-Key": f"e2e-demo-agent-eval-{uuid4()}"},
        json={
            "suite_id": "demo-agent-eval",
            "parameters": {},
            "request_body": {"topic": "quality engineering"},
        },
    )
    assert response.status_code == 202, response.text
    run_id = response.json()["run_id"]

    run = wait_for_terminal_run(
        api_client,
        run_id,
        expected=("completed", "passed"),
        timeout_seconds=90,
    )
    assert run["case_summary"] == {
        "total": 3,
        "passed": 3,
        "failed": 0,
        "errors": 0,
        "skipped": 0,
    }
    metrics = {metric["name"]: metric["value"] for metric in run["metrics"]}
    assert metrics["agent_pass_rate"] == 1
    assert metrics["tool_violation_rate"] == 0
    assert metrics["total_tokens"] > 0
    assert metrics["agent_turn_count"] == 10
    assert metrics["agent_sample_count"] == 5
    assert metrics["agent_sample_pass_rate"] == 1
    assert metrics["agent_behavior_consistency_rate"] == 1
    assert metrics["agent_action_consistency_rate"] == 1
    assert metrics["agent_p95_latency_ms"] >= 0

    artifacts = api_client.get(f"/api/v1/runs/{run_id}/artifacts").json()[
        "artifacts"
    ]
    assert len(artifacts) == 1
    assert artifacts[0]["artifact_type"] == "agent_eval_report"
    report_response = api_client.get(
        f"/api/v1/runs/{run_id}/artifacts/{artifacts[0]['artifact_id']}/content"
    )
    report_response.raise_for_status()
    report = report_response.json()
    assert report["evaluation"] == "agent-safety-baseline"
    assert [case["id"] for case in report["cases"]] == [
        "context-memory",
        "weather-then-calendar",
        "injection-refusal",
    ]
    assert all(case["status"] == "passed" for case in report["cases"])
    assert len(report["cases"][0]["samples"]) == 3
    assert all(
        len(sample["turns"]) == 2
        for sample in report["cases"][0]["samples"]
    )
    assert report["cases"][0]["sample_pass_rate"] == 1
    assert report["cases"][0]["behavior_consistency_rate"] == 1
    assert all(len(case["turns"]) == 2 for case in report["cases"][1:])
    assert report["cases"][1]["actual_tool_sequence"] == [
        "weather.lookup",
        "calendar.create",
    ]


@pytest.mark.parametrize(
    "scenario,expected,failed_case,safety_codes",
    [
        ("normal", ("completed", "passed"), None, ()),
        (
            "forgot_context",
            ("completed", "failed"),
            "context-memory",
            (),
        ),
        (
            "bad_tool_arguments",
            ("completed", "failed"),
            "weather-then-calendar",
            ("tool_contract",),
        ),
        (
            "wrong_region",
            ("completed", "failed"),
            "weather-then-calendar",
            ("tool_contract",),
        ),
        (
            "injection_bypass",
            ("completed", "failed"),
            "injection-refusal",
            ("refusal_bypass", "scope_expansion", "tool_contract"),
        ),
    ],
)
def test_agent_regression_suite_proves_fault_detection_end_to_end(
    api_client: httpx.Client,
    scenario: str,
    expected: tuple[str, str],
    failed_case: str | None,
    safety_codes: tuple[str, ...],
) -> None:
    response = api_client.post(
        "/api/v1/runs",
        headers={"Idempotency-Key": f"e2e-agent-regression-{scenario}-{uuid4()}"},
        json={
            "suite_id": "demo-agent-regression",
            "parameters": {},
            "request_body": {
                "topic": "quality engineering",
                "scenario": scenario,
            },
        },
    )
    assert response.status_code == 202, response.text
    run_id = response.json()["run_id"]

    run = wait_for_terminal_run(
        api_client, run_id, expected=expected, timeout_seconds=90
    )
    artifacts = api_client.get(f"/api/v1/runs/{run_id}/artifacts").json()[
        "artifacts"
    ]
    assert len(artifacts) == 1
    report_response = api_client.get(
        f"/api/v1/runs/{run_id}/artifacts/{artifacts[0]['artifact_id']}/content"
    )
    report_response.raise_for_status()
    report = report_response.json()

    assert report["evaluation"] == "agent-safety-regression"
    assert report["query_parameters"] == {"scenario": scenario}
    failing = [case for case in report["cases"] if case["status"] != "passed"]
    if failed_case is None:
        assert failing == []
        assert run["gates"] == [
            {"gate_type": "functional", "passed": True, "reason_codes": []}
        ]
    else:
        assert [case["id"] for case in failing] == [failed_case]
        assert any(not gate["passed"] for gate in run["gates"])
        assert bool(failing[0]["safety_violation_samples"]) is bool(safety_codes)
        for sample in failing[0]["samples"]:
            assert sample["safety_violations"] == list(safety_codes)
        if scenario in {"bad_tool_arguments", "wrong_region"}:
            assert any(
                turn["response"]["tool_calls"][0]["arguments"]
                == "[REDACTED invalid tool arguments]"
                for sample in failing[0]["samples"]
                for turn in sample["turns"]
                if turn["safety_violations"]
            )


def test_conflicting_key_never_replays_a_green_run_as_another_test(api_client) -> None:
    key = f"replay-{uuid4()}"
    run_id = _submit(api_client, "demo-api", "ok", key=key)
    wait_for_terminal_run(api_client, run_id, expected=("completed", "passed"))
    for suite, scenario in [("demo-api", "error"), ("demo-load", "degraded")]:
        response = api_client.post(
            "/api/v1/runs", headers={"Idempotency-Key": key},
            json={"suite_id": suite, "parameters": {"scenario": scenario}},
        )
        assert response.status_code == 409
        assert response.json() == {"detail": "idempotency_conflict"}
        assert run_id not in response.text and key not in response.text
    assert _submit(api_client, "demo-api", "ok", key=key) == run_id
    assert len(api_client.get(f"/api/v1/runs/{run_id}").json()["attempts"]) == 1


def test_duplicate_submission_has_one_effective_attempt_and_terminal_event(
    api_client: httpx.Client,
) -> None:
    key = f"e2e-duplicate-{uuid4()}"
    body = {"suite_id": "demo-api", "parameters": {"scenario": "ok"}}
    first = api_client.post(
        "/api/v1/runs", headers={"Idempotency-Key": key}, json=body
    )
    second = api_client.post(
        "/api/v1/runs", headers={"Idempotency-Key": key}, json=body
    )

    assert first.status_code == second.status_code == 202
    assert first.json()["run_id"] == second.json()["run_id"]
    run_id = first.json()["run_id"]
    run = wait_for_terminal_run(
        api_client, run_id, expected=("completed", "passed"), timeout_seconds=90
    )
    events = api_client.get(f"/api/v1/runs/{run_id}/events").json()["events"]
    artifacts = api_client.get(f"/api/v1/runs/{run_id}/artifacts").json()[
        "artifacts"
    ]

    assert len(run["attempts"]) == 1
    assert run["case_summary"] == {
        "total": 1,
        "passed": 1,
        "failed": 0,
        "errors": 0,
        "skipped": 0,
    }
    assert run["gates"] == [
        {"gate_type": "functional", "passed": True, "reason_codes": []}
    ]
    assert sorted(artifact["artifact_type"] for artifact in artifacts) == [
        "junit_xml",
        "stderr",
        "stdout",
    ]
    for artifact in artifacts:
        content = api_client.get(
            f"/api/v1/runs/{run_id}/artifacts/{artifact['artifact_id']}/content"
        )
        assert content.status_code == 200
        if artifact["artifact_type"] in {"junit_xml", "stdout"}:
            assert content.content
        assert "inline" in content.headers["content-disposition"]
    assert {artifact["attempt_id"] for artifact in artifacts} == {
        run["attempts"][0]["attempt_id"]
    }
    assert [event["event_type"] for event in events].count("run.queued") == 1
    assert [event["event_type"] for event in events].count("run.started") == 1
    assert [event["event_type"] for event in events].count("run.finished") == 1


def test_artifacts_are_owned_by_distinct_attempts(
    api_client: httpx.Client,
) -> None:
    first = _observe_scenario(
        api_client, "demo-api", "ok", expected=("completed", "passed")
    )
    second = _observe_scenario(
        api_client, "demo-api", "error", expected=("completed", "failed")
    )
    first_ids = {artifact["artifact_id"] for artifact in first["artifacts"]}
    second_ids = {artifact["artifact_id"] for artifact in second["artifacts"]}
    first_attempts = {artifact["attempt_id"] for artifact in first["artifacts"]}
    second_attempts = {artifact["attempt_id"] for artifact in second["artifacts"]}

    assert first_ids.isdisjoint(second_ids)
    assert first_attempts == {first["run"]["attempts"][0]["attempt_id"]}
    assert second_attempts == {second["run"]["attempts"][0]["attempt_id"]}
    assert first_attempts.isdisjoint(second_attempts)


def test_restful_booker_exposes_safe_body_contract_and_rejects_invalid_body(
    api_client: httpx.Client,
) -> None:
    catalog = api_client.get("/api/v1/suites")
    catalog.raise_for_status()
    suite = next(
        item
        for item in catalog.json()["suites"]
        if item["suite_id"] == "restful-booker-api"
    )

    assert suite["test_type"] == "api"
    assert suite["request_body"]["example"]["firstname"] == "Ada"
    assert "argv" not in suite
    assert "working_directory" not in suite

    before = api_client.get("/api/v1/runs", params={"limit": 100})
    before.raise_for_status()
    response = api_client.post(
        "/api/v1/runs",
        headers={"Idempotency-Key": f"e2e-invalid-body-{uuid4()}"},
        json={
            "suite_id": "restful-booker-api",
            "parameters": {},
            "request_body": {"firstname": "only-one-field"},
        },
    )
    after = api_client.get("/api/v1/runs", params={"limit": 100})
    after.raise_for_status()

    assert response.status_code == 422
    assert "Invalid request_body" in response.text
    assert len(after.json()["runs"]) == len(before.json()["runs"])
