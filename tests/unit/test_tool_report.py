"""Offline view uses the same verified trace and holdout split as the CLI."""

import json

import pytest


def test_report_pairs_the_same_question_and_seed_on_the_holdout_only():
    from scripts.tool_report import data
    from scripts.agent_lab.tool_recording import ARCHIVE

    result = data(ARCHIVE)
    pairs = result["pairs"]
    assert len(pairs) == result["holdout"]["B"]["total"] == 72
    assert len({(p["case"]["id"], p["seed"]) for p in pairs}) == 72
    for row in pairs:
        assert row["expected"]["split"] == "holdout"
        assert row["A"]["seed"] == row["B"]["seed"] == row["seed"]
        assert row["A"]["variant"] == "A" and row["B"]["variant"] == "B"
    for version in "AB":
        assert sum(p[version]["reason"] == "ok" for p in pairs) == result["holdout"][version]["passed"]
    assert all(p["B"]["reason"] == "ok" for p in pairs if p["case"]["id"] == "T17")


def test_html_escapes_embedded_samples_and_never_fetches_a_remote_script():
    from scripts.tool_report import render

    document = render({"dialog": ["</script> & <文字>"]})
    assert "</script> & <文字>" not in document
    assert "<script src" not in document
    assert "connect-src 'none'" in document
    assert "fetch(" not in document


def test_report_denies_forged_tool_effects_before_rendering(tmp_path):
    from scripts.tool_report import data
    from scripts.agent_lab.tool_recording import ARCHIVE

    sample = json.loads(ARCHIVE.read_text(encoding="utf-8"))
    sample["rows"][0]["trace"]["after"] = []
    path = tmp_path / "changed.json"
    path.write_text(json.dumps(sample), encoding="utf-8")
    with pytest.raises(ValueError):
        data(path)
