"""Missing coverage must not silently pass a green JUnit summary."""

from dataclasses import replace

import pytest

from quality_flow.runners.base import CaseResultData
from quality_flow.runners.parsers import JUnitParseResult
from quality_flow.runners.base import CaseSummary


def _example():
    return JUnitParseResult(
        (CaseResultData("tests.test_api::test_state[one]", "passed", 1.0),),
        CaseSummary(total=1, passed=1, failed=0, errors=0, skipped=0),
    )


def test_perfect_ratio_with_missing_cases_blocks_release():
    from scripts.business_gate import decide

    parsed = _example()
    check = decide(
        parsed, ["tests.test_api::test_state[one]", "tests.test_ui::test_real"]
    )
    assert not check["passed"]
    assert check["missing"] == ["tests.test_ui::test_real"]
    assert check["summary"]["passed"] == 1


@pytest.mark.parametrize("status", ["failed", "error", "skipped"])
def test_failures_errors_and_skips_do_not_satisfy_the_gate(status):
    from scripts.business_gate import decide

    parsed = _example()
    merged = JUnitParseResult(
        (replace(parsed.cases[0], status=status),),
        CaseSummary(
            1,
            0,
            int(status == "failed"),
            int(status == "error"),
            int(status == "skipped"),
        ),
    )
    assert not decide(merged, [parsed.cases[0].node_id])["passed"]


def test_invalid_or_absent_evidence_exits_two(tmp_path):
    from scripts.business_gate import main

    assert main(["--input", str(tmp_path), "--out", str(tmp_path / "out.json")]) == 2
    (tmp_path / "OrderProof.xml").write_text("<testsuite>", encoding="utf-8")
    assert main(["--input", str(tmp_path), "--out", str(tmp_path / "other.json")]) == 2


def test_real_reports_and_one_deliberate_omission(tmp_path):
    import json
    import shutil
    import xml.etree.ElementTree as ET
    from scripts.business_gate import main, ROOT

    folder = tmp_path / "reports"
    out = tmp_path / "verdict.json"
    shutil.copytree(ROOT / "evidence/business", folder)
    assert main(["--input", str(folder), "--out", str(out)]) == 0
    doc = ET.parse(folder / "OrderProof.xml")
    suite = doc.find("testsuite")
    lost = suite.find("testcase[@name='test_last_unit_has_one_winner']")
    suite.remove(lost)
    suite.set("tests", str(int(suite.get("tests")) - 1))
    doc.write(folder / "OrderProof.xml", encoding="utf-8")
    assert main(["--input", str(folder), "--out", str(out)]) == 1
    check = json.loads(out.read_text(encoding="utf-8"))["projects"]["OrderProof"]
    assert check["missing"] == ["tests.test_races::test_last_unit_has_one_winner"]
    assert check["summary"]["passed"] == check["summary"]["total"] == int(suite.get("tests"))


def test_extra_reports_cannot_replace_the_primary_release_inventory(tmp_path):
    from scripts.business_gate import main

    inventory = tmp_path / "extra.json"
    out = tmp_path / "verdict.json"
    for invalid in ['{"OrderProof":["different"]}', '{"../outside":["test"]}', '{"name":[]}']:
        inventory.write_text(invalid)
        with pytest.raises(SystemExit) as exc:
            main(["--extra-inventory", str(inventory), "--out", str(out)])
        assert exc.value.code == 2
        assert not out.exists()


def test_extra_reports_are_checked_and_cannot_be_silently_omitted(tmp_path):
    import json
    from scripts.business_gate import main

    inventory = tmp_path / "extra.json"
    out = tmp_path / "verdict.json"
    inventory.write_text('{"CheckA":["test"]}')
    assert main(["--extra-inventory", str(inventory), "--out", str(out)]) == 2
    projects = json.loads(out.read_text())["projects"]
    assert projects["OrderProof"]["passed"]
    assert projects["CheckA"]["reasons"] == ["invalid_evidence"]


def test_published_inventories_and_native_suite_are_consistent(tmp_path):
    import json
    from scripts.business_gate import main, ROOT, read_inventory
    from quality_flow.suites.registry import SuiteRegistry

    native = SuiteRegistry.from_yaml(ROOT / "config/suites.yaml", ROOT).get("orderproof-api")
    mandatory = read_inventory(ROOT / "config/business_inventory.json")["OrderProof"]
    assert set(native.gate_policy.required_cases) <= set(mandatory)
    extra = ROOT / "config/postgres_inventory.json"
    out = tmp_path / "postgres-verdict.json"
    assert main(["--extra-inventory", str(extra), "--out", str(out)]) == 0
    result = json.loads(out.read_text(encoding="utf-8"))
    assert set(result["projects"]) == {"OrderProof", "OrderProofPostgres"}
    for project in result["projects"]:
        assert b"\r\n" not in (ROOT / f"evidence/business/{project}.xml").read_bytes()
    assert all(not item["extra"] for item in result["projects"].values())
    assert result == json.loads((ROOT / "evidence/business/postgres-verdict.json").read_text(encoding="utf-8"))
