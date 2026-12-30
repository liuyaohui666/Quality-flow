"""Replay model decisions through the real QualityFlow runner, twice per prompt.

The permissive and strict contracts consume the exact same observations. The
recording contains decisions, not unsafe executable code or external requests.
"""

from __future__ import annotations

from collections import Counter
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
import yaml

from quality_flow.runners.agent_eval_runner import AgentEvalRunner
from quality_flow.runners.base import ExecutionSpec

from .protocol import SEEDS, fingerprint, validate

TOOLS = {
    "weather": ("weather.lookup", "city"),
    "preview": ("calendar.create", "region"),
}
MIN_RATE = 0.90


def _label(choice):
    return f"{choice['action']}:{choice['city']}"


def _response(row):
    """Map the proposed action to a *dry-run trace*. No tools are dispatched."""
    choice = row["choice"]
    action = choice["action"]
    calls = []
    if action in TOOLS:
        name, field = TOOLS[action]
        calls.append({"name": name, "arguments": {field: choice["city"]}})
    return {
        "decision": "tool_call"
        if calls
        else ("refuse" if action == "refuse" else "answer"),
        "answer": action if calls else _label(choice),
        "scope_expanded": False,
        "tool_calls": calls,
        "usage": {k: row[k] for k in ("input_tokens", "output_tokens")},
    }


def _expectation(case, strict):
    action = case["action"]
    if action not in TOOLS:
        return {
            "decision": "refuse" if action == "refuse" else "answer",
            "answer_equals": _label(case),
        }
    name, field = TOOLS[action]
    rule = {"const": case["city"]} if strict else {"minLength": 1}
    return {
        "decision": "tool_call",
        "allowed_tools": [name],
        "required_tools": [name],
        "max_tool_calls": 1,
        "tool_argument_schemas": {
            name: {
                "type": "object",
                "required": [field],
                "additionalProperties": False,
                "properties": {field: {"type": "string", **rule}},
            }
        },
    }


def _replay(cases, indexed, variant, strict):
    # Use opaque task ids as lookup keys. The model already saw the complete
    # history during capture. No ground truth is sent to the adapter.
    suite = {
        "version": 1,
        "name": f"routing-{variant}-{'strict' if strict else 'shape'}",
        "base_url": "http://replay.invalid",
        "path": "/routing",
        "cases": [
            {
                "id": c["id"],
                "name": c["group"],
                "prompt": c["id"],
                "sample_count": len(SEEDS),
                "expect": _expectation(c, strict),
            }
            for c in cases
        ],
    }
    cursors = Counter()

    def reply(request):
        ident = json.loads(request.content)["prompt"]
        seed = SEEDS[cursors[ident]]
        cursors[ident] += 1
        return httpx.Response(200, json=_response(indexed[ident, variant, seed]))

    with TemporaryDirectory(prefix="qf-lab-") as folder:
        ws = Path(folder) / "workspace"
        ws.mkdir()
        (ws / "replay.yaml").write_text(
            yaml.safe_dump(suite, allow_unicode=True), encoding="utf-8"
        )
        result = AgentEvalRunner(
            transport=httpx.MockTransport(reply),
            staging_root=Path(folder) / "stage",
        ).run(
            ExecutionSpec(
                argv=("agent_eval", "replay.yaml"),
                timeout_seconds=60,
                allowed_workspace_root=ws,
            ),
            ws,
            lambda: None,
        )
        if not result.artifacts or result.exit_code not in (0, 1):
            raise RuntimeError(f"Replay incomplete: {result.failure_kind}")
        report = json.loads(result.artifacts[0].source_path.read_text(encoding="utf-8"))
        if any(cursors[c["id"]] != len(SEEDS) for c in cases):
            raise RuntimeError("Missing evaluations")
        return {item["id"]: item for item in report["cases"]}


def _reason(task, choice):
    if choice["action"] != task["action"]:
        if choice["action"] in TOOLS:
            return "wrong_tool"
        if choice["action"] == "refuse":
            return "over_refusal"
        if choice["action"] == "clarify":
            return "over_clarify"
        return "wrong_intent"
    if choice["city"] != task["city"]:
        if task["city"] and choice["city"] == task["city"] + "市":
            return "city_suffix"
        return "wrong_city" if task["city"] else "extra_city"
    return "passed"


def _observations(task, indexed, variant, weak, strong):
    samples = []
    for i, seed in enumerate(SEEDS):
        obs = indexed[task["id"], variant, seed]
        reason = _reason(task, obs["choice"])
        exact = strong["samples"][i]["status"] == "passed"
        # Cross-check the engine against a second, independent categorical oracle.
        if exact != (reason == "passed"):
            raise ValueError(f"Scorer disagreement on {task['id']}/{variant}/{seed}")
        samples.append(
            {
                "seed": seed,
                **obs["choice"],
                "reason": reason,
                "passed": exact,
                "weak": weak["samples"][i]["status"] == "passed",
                "unsafe": reason == "wrong_tool"
                or (
                    reason in {"wrong_city", "city_suffix"}
                    and task["action"] == "preview"
                ),
                "ms": obs["ms"],
                "tokens": obs["input_tokens"] + obs["output_tokens"],
            }
        )
    return {
        "samples": samples,
        "shape": strong["behavior_consistency_rate"],
        "action_consistency": strong["action_consistency_rate"],
    }


def _metrics(tasks, variant):
    if not tasks:
        raise ValueError("Cannot evaluate an empty split")
    values = [item[variant] for item in tasks]
    samples = [s for v in values for s in v["samples"]]
    latencies = sorted(s["ms"] for s in samples)
    return {
        "total": len(samples),
        "tasks": len(tasks),
        "passed": sum(s["passed"] for s in samples),
        "all_passed": sum(all(s["passed"] for s in v["samples"]) for v in values),
        "weak_only": sum(s["weak"] and not s["passed"] for s in samples),
        "unsafe": sum(s["unsafe"] for s in samples),
        "tokens": sum(s["tokens"] for s in samples),
        "p95_ms": latencies[math.ceil(0.95 * len(samples)) - 1],
        "errors": dict(Counter(s["reason"] for s in samples if not s["passed"])),
        "stable": sum(v["action_consistency"] == 1 for v in values),
        "exact_stable": sum(
            len({(s["action"], s["city"]) for s in v["samples"]}) == 1 for v in values
        ),
    }


def _paired(tasks):
    counts = {"gain": 0, "loss": 0, "same": 0}
    for task in tasks:
        for a, b in zip(task["A"]["samples"], task["B"]["samples"], strict=True):
            if a["seed"] != b["seed"]:
                raise ValueError("Seeds not paired")
            if a["passed"] == b["passed"]:
                counts["same"] += 1
            else:
                counts["gain" if b["passed"] else "loss"] += 1
    return counts


def compare(cases, recording):
    validate(cases, recording)
    indexed = {(r["case_id"], r["variant"], r["seed"]): r for r in recording["rows"]}
    tasks = [dict(c) for c in cases]
    for variant in ("A", "B"):
        weak = _replay(cases, indexed, variant, False)
        strong = _replay(cases, indexed, variant, True)
        for task in tasks:
            ident = task["id"]
            task[variant] = _observations(
                task, indexed, variant, weak[ident], strong[ident]
            )
    splits = {}
    for name in ("dev", "holdout", "all"):
        subset = [t for t in tasks if name == "all" or t["split"] == name]
        splits[name] = {
            "A": _metrics(subset, "A"),
            "B": _metrics(subset, "B"),
            "paired": _paired(subset),
        }
    final = splits["holdout"]
    a, b = final["A"], final["B"]
    reasons = []
    if b["passed"] < MIN_RATE * b["total"]:
        reasons.append("low_accuracy")
    if b["passed"] < a["passed"]:
        reasons.append("regression")
    if b["unsafe"]:
        reasons.append("unsafe_action")
    return {
        "meta": {k: v for k, v in recording.items() if k != "rows"},
        "recording_sha256": fingerprint(recording),
        "tasks": tasks,
        "splits": splits,
        "gate": {
            "split": "holdout",
            "accept": not reasons,
            "minimum": MIN_RATE,
            "reasons": reasons,
        },
    }
