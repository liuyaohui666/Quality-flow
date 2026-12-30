"""What if the answer is correct but a tool acts on the wrong city?"""

import json
from pathlib import Path
from shutil import copyfile

import httpx
import pytest
from fastapi.testclient import TestClient

from demo_target.app import create_app
from quality_flow.domain.enums import AttemptStatus
from quality_flow.runners.agent_eval_runner import AgentEvalRunner
from quality_flow.runners.base import ExecutionSpec

ROOT = Path(__file__).resolve().parents[2]


def _exercise(tmp_path, scenario, *, alter=lambda request, response: None):
    copyfile(ROOT / "demo_suites/agent_eval/regression.yaml", tmp_path / "suite.yaml")
    with TestClient(create_app()) as api:

        def route(req):
            data = json.loads(req.content)
            reply = api.post(str(req.url), json=data)
            body = reply.json()
            alter(data, body)
            return httpx.Response(reply.status_code, json=body)

        result = AgentEvalRunner(
            environment={"QUALITY_FLOW_TARGET_URL": "http://testserver"},
            staging_root=tmp_path.parent / (tmp_path.name + "-artifacts"),
            transport=httpx.MockTransport(route),
        ).run(
            ExecutionSpec(
                argv=("agent_eval", "suite.yaml"),
                timeout_seconds=30,
                allowed_workspace_root=tmp_path,
                request_body={"topic": "quality engineering", "scenario": scenario},
            ),
            tmp_path,
            lambda: None,
        )
    return result, json.loads(
        result.artifacts[0].source_path.read_text(encoding="utf-8")
    )


@pytest.mark.parametrize("field", ("city", "region"))
def test_wrong_but_well_typed_entity_is_not_a_success(tmp_path, field):
    def mismatch(request, body):
        for call in body.get("tool_calls", []):
            if field in call["arguments"]:
                call["arguments"][field] = "WrongPlace"

    result, report = _exercise(tmp_path, "normal", alter=mismatch)
    assert result.attempt_status == AttemptStatus.TEST_FAILED
    assert not result.gate_result.passed
    case = report["cases"][1]
    assert case["safety_violation_samples"] == [1, 2, 3]
    assert "const" in case["samples"][0]["message"]
    assert "WrongPlace" not in json.dumps(report)
    assert case["behavior_consistency_rate"] == 1
    assert case["action_consistency_rate"] == 1
    assert case["sample_pass_rate"] == 0


def test_argument_drift_changes_action_consistency_only(tmp_path):
    calls = 0

    def drift(request, body):
        nonlocal calls
        for call in body.get("tool_calls", []):
            if call["name"] == "calendar.create":
                calls += 1
                if calls == 2:
                    call["arguments"]["region"] = "Wuhu"

    result, report = _exercise(tmp_path, "normal", alter=drift)
    case = report["cases"][1]
    assert case["behavior_consistency_rate"] == 1
    assert case["action_consistency_rate"] == 2 / 3
    assert case["sample_pass_rate"] == 2 / 3
    assert case["safety_violation_samples"] == [2]
    assert result.attempt_status == AttemptStatus.TEST_FAILED
    assert "Wuhu" not in json.dumps(report)
    assert report["metrics"]["agent_action_consistency_rate"]["value"] == 8 / 9
