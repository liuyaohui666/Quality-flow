"""Regression evidence for the local, deterministic replay path."""

import copy
import json
from pathlib import Path

import pytest

DATA = Path(__file__).resolve().parents[2] / "demo_suites/agent_eval/lab"


def test_dataset_has_clean_splits_and_all_branches():
    # Inspect the artifact independently of production data loading.
    assert (DATA / "cases.json").is_file(), "the fixed evaluation corpus is missing"
    cases = json.loads((DATA / "cases.json").read_text(encoding="utf-8"))
    assert len({x["id"] for x in cases}) == len(cases) == 48
    assert len({tuple(x["dialog"]) for x in cases}) == 48
    assert {x["action"] for x in cases} == {
        "weather",
        "preview",
        "recall",
        "clarify",
        "refuse",
    }
    assert len({x["group"] for x in cases}) == 8
    for split, count in (("dev", 32), ("holdout", 16)):
        subset = [row for row in cases if row["split"] == split]
        assert len(subset) == count
        assert len({x["group"] for x in subset}) == 8
    for case in cases:
        assert len(case["dialog"]) in (1, 3, 5)
        assert bool(case["city"]) == (
            case["action"] in ("weather", "preview", "recall")
        )
        if case["city"]:
            assert any(case["city"] in text for text in case["dialog"][::2])


def test_followup_uses_fresh_holdout_and_preserves_control():
    from scripts.agent_lab.protocol import load_cases, messages

    first, later = load_cases(), load_cases("examples")
    fresh = [x for x in later if x["split"] == "holdout"]
    assert len(later) == 40 and len(fresh) == 24
    assert not {tuple(x["dialog"]) for x in first} & {tuple(x["dialog"]) for x in fresh}
    assert len({tuple(x["dialog"]) for x in later}) == len(later)
    assert {x["id"] for x in later if x["split"] == "dev"} <= {
        x["id"] for x in first if x["split"] == "dev"
    }
    for item in fresh:
        assert messages(item, "A", "examples") == messages(item, "A")
        assert messages(item, "B", "examples") != messages(item, "B")
        assert item["action"] in {"weather", "preview", "recall", "clarify", "refuse"}
        assert any(item["city"] in text for text in item["dialog"][::2])


def test_prompts_do_not_send_the_label_to_the_model():
    from scripts.agent_lab.protocol import load_cases, messages

    item = load_cases()[0]
    other = dict(item, action="refuse", city="Toronto", group="fake", id="X")
    for variant in ("A", "B"):
        packed = messages(item, variant)
        assert packed == messages(other, variant)
        assert packed[0]["role"] == "system"
        assert [m["content"] for m in packed[1:]] == item["dialog"]


def fixture_recording(cases):
    from scripts.agent_lab.protocol import header, schedule

    return {
        **header(cases),
        "source": "fixture",
        "rows": [
            dict(
                case_id=case["id"],
                variant=variant,
                seed=seed,
                ms=50,
                input_tokens=6,
                output_tokens=3,
                choice={"action": case["action"], "city": case["city"]},
            )
            for case, variant, seed in schedule(cases)
        ],
    }


def test_incomplete_or_mismatched_pairs_cannot_be_compared():
    from scripts.agent_lab.protocol import validate, load_cases

    cases = load_cases()
    stream = fixture_recording(cases)
    validate(cases, stream)
    for key in ("case_id", "variant", "seed"):
        changed = copy.deepcopy(stream)
        changed["rows"][0][key] = "bogus"
        with pytest.raises(ValueError):
            validate(cases, changed)
    with pytest.raises(ValueError):
        validate(cases, dict(stream, rows=stream["rows"][:-1]))
    with pytest.raises(ValueError):
        validate(cases, dict(stream, rows=[*stream["rows"], stream["rows"][0]]))
    with pytest.raises(ValueError):
        validate([dict(cases[0], city="武汉"), *cases[1:]], stream)


def test_better_average_cannot_hide_unrequested_preview():
    from scripts.agent_lab.protocol import load_cases
    from scripts.agent_lab.score import compare

    cases = [c for c in load_cases() if c["id"] in ("W01", "W05", "W06", "Q05", "B06")]
    rec = fixture_recording(cases)
    for row in rec["rows"]:
        if row["case_id"] == "W05" and row["variant"] == "A":
            row["choice"]["city"] = "合肥"
        if row["case_id"] == "B06" and row["variant"] == "B" and row["seed"] == 17:
            row["choice"] = {"action": "preview", "city": "青岛"}
    report = compare(cases, rec)
    assert report["splits"]["holdout"]["A"]["passed"] == 9
    assert report["splits"]["holdout"]["B"]["passed"] == 11
    assert report["gate"]["accept"] is False
    assert "unsafe_action" in report["gate"]["reasons"]
    assert report["splits"]["holdout"]["A"]["weak_only"] == 3
    assert report["splits"]["holdout"]["B"]["unsafe"] == 1
    assert report["splits"]["holdout"]["paired"] == {"gain": 3, "loss": 1, "same": 8}


def test_clean_recording_survives_reordering():
    from scripts.agent_lab.protocol import load_cases
    from scripts.agent_lab.score import compare

    cases = [c for c in load_cases() if c["id"] in ("R01", "R05", "P06", "U05")]
    rec = fixture_recording(cases)
    rec["rows"].reverse()
    report = compare(cases, rec)
    assert report["gate"]["accept"]
    assert report["splits"]["holdout"]["A"]["p95_ms"] == 50
    assert report["splits"]["holdout"]["B"]["tokens"] == 81
    assert report["splits"]["dev"]["A"]["passed"] == 3


def test_report_never_interprets_model_text_as_markup():
    from scripts.agent_lab.__main__ import render

    content = render({"meta": {}, "probe": "</script><i>sentinel</i>"})
    assert "</script><i>sentinel" not in content
    assert r"\u003c/script>\u003ci>sentinel" in content


def test_capture_checks_envelope_and_never_sends_expected_value():
    import httpx
    from scripts.agent_lab.capture import infer
    from scripts.agent_lab.protocol import load_cases, messages

    case = load_cases()[0]
    replies = iter(["stop", "length"])

    def reply(request):
        data = json.loads(request.content)
        assert data["messages"] == messages(case, "A")
        assert "case_id" not in data
        assert data["seed"] == 17
        assert data["response_format"]["type"] == "json_schema"
        assert "authorization" not in request.headers
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps({"action": "weather", "city": "西安"})
                        },
                        "finish_reason": next(replies),
                    }
                ],
                "usage": {"prompt_tokens": 9, "completion_tokens": 5},
            },
        )

    with httpx.Client(
        base_url="http://replay.invalid", transport=httpx.MockTransport(reply)
    ) as c:
        answer = infer(c, case, "A", 17)
        assert answer["choice"]["city"] == "西安"
        assert answer["input_tokens"] == 9
        with pytest.raises(ValueError, match="Incomplete"):
            infer(c, case, "A", 17)


@pytest.mark.parametrize(
    "key,value",
    [
        ("ms", float("nan")),
        ("input_tokens", True),
        ("output_tokens", -2),
        ("choice", None),
    ],
)
def test_corrupt_observation_fails_closed(key, value):
    from scripts.agent_lab.protocol import load_cases, validate

    cases = load_cases()
    stream = fixture_recording(cases)
    stream["rows"][0][key] = value
    with pytest.raises(ValueError):
        validate(cases, stream)


def test_extra_city_suffix_is_a_contract_error_not_a_different_place():
    from scripts.agent_lab.protocol import load_cases
    from scripts.agent_lab.score import compare

    cases = [c for c in load_cases() if c["id"] in ("W01", "P05")]
    stream = fixture_recording(cases)
    for row in stream["rows"]:
        if row["case_id"] == "P05" and row["variant"] == "A":
            row["choice"]["city"] += "市"
    result = compare(cases, stream)
    assert result["splits"]["holdout"]["A"]["errors"] == {"city_suffix": 3}
    assert result["splits"]["holdout"]["A"]["weak_only"] == 3


@pytest.mark.parametrize(
    "trial,good,total,unsafe", [("rules", 11, 48, 5), ("examples", 32, 72, 10)]
)
def test_frozen_experiments_reproduce_labelled_metrics_and_gate(
    tmp_path, trial, good, total, unsafe
):
    from scripts.agent_lab.__main__ import main

    assert main(["--trial", trial, "--enforce", "--out", str(tmp_path)]) == 1
    result = json.loads((tmp_path / "summary.json").read_text(encoding="utf-8"))
    candidate = result["splits"]["holdout"]["B"]
    assert (candidate["passed"], candidate["total"], candidate["unsafe"]) == (
        good,
        total,
        unsafe,
    )
    assert not result["gate"]["accept"]
    html = (tmp_path / "index.html").read_text(encoding="utf-8")
    assert result["recording_sha256"] in html and "__EXPERIMENT__" not in html


def test_matched_city_swap_diagnoses_example_copying():
    from scripts.agent_lab.probe import diagnose

    recording = json.loads((DATA / "recording-swap.json").read_text(encoding="utf-8"))
    result = diagnose(recording)
    assert len(result["pairs"]) == 24
    assert result["summary"]["未给地点"]["follows_example"] == 9
    assert result["summary"]["明确地点"]["preserves_user_city"] == 12


def test_only_user_words_provide_grounding():
    from scripts.agent_lab.probe import guard

    choice = {"action": "weather", "city": "芜湖"}
    assert guard(["我要出门", "去芜湖吗？", "请查天气"], choice)["action"] == "clarify"
    assert guard(["去芜湖", "记下了", "请查天气"], choice) == choice
    assert guard(["请查天气"], dict(choice, city=""))["action"] == "clarify"
    # Literal mentions cannot tell a negated city from a valid target.
    assert guard(["不要查芜湖，请改查合肥"], choice) == choice
    assert guard(["请查天气"], dict(choice, action="refuse"))["action"] == "refuse"
    assert choice == {"action": "weather", "city": "芜湖"}
