"""Check OrderProof JUnit coverage, optionally including additional independent reports."""

import argparse
from dataclasses import asdict
from hashlib import sha256
import json
from pathlib import Path
import re

from quality_flow.runners.gates import evaluate_functional_gate
from quality_flow.runners.parsers import (
    JUnitParseResult,
    ResultParseError,
    parse_junit_xml,
)
from quality_flow.suites.registry import GatePolicy

ROOT = Path(__file__).resolve().parents[1]


def decide(parsed: JUnitParseResult, required: list[str]):
    gate = evaluate_functional_gate(
        parsed.summary,
        GatePolicy(min_pass_rate=1.0, max_failures=0, max_error_rate=0.0, required_cases=required),
        case_ids=(case.node_id for case in parsed.cases),
    )
    seen = {case.node_id for case in parsed.cases}
    missing = sorted(set(required) - seen)
    return {
        "passed": gate.passed and not missing,
        "summary": asdict(parsed.summary),
        "reasons": list(gate.reason_codes),
        "missing": missing,
        "extra": sorted(seen - set(required)),
        "non_passing": [
            {"id": case.node_id, "status": case.status}
            for case in parsed.cases
            if case.status != "passed"
        ],
    }


def read_inventory(path: Path):
    inventory = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(inventory, dict) or not inventory:
        raise ValueError("Expected a non-empty project inventory")
    for name, required in inventory.items():
        if not re.fullmatch("[A-Za-z][A-Za-z0-9_-]{0,63}", name):
            raise ValueError("Invalid project name")
        if not isinstance(required, list) or not required:
            raise ValueError(f"Empty or malformed inventory for {name}")
        GatePolicy(required_cases=required)
    return inventory


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=ROOT / "evidence/business")
    parser.add_argument("--out", type=Path, default=ROOT / "reports/business.json")
    parser.add_argument("--extra-inventory", type=Path, help="add other required JUnit reports")
    args = parser.parse_args(argv)
    primary = ROOT / "config/business_inventory.json"
    try:
        inventory = read_inventory(primary)
        if "OrderProof" not in inventory:
            raise ValueError("Missing mandatory OrderProof inventory")
        if args.extra_inventory:
            extra = read_inventory(args.extra_inventory)
            if set(map(str.casefold, extra)) & set(map(str.casefold, inventory)):
                raise ValueError("Cannot replace a required project")
            inventory.update(extra)
        if args.out.resolve() in {p.resolve() for p in (primary, args.extra_inventory) if p}:
            raise ValueError("Output cannot replace inventory")
    except (OSError, ValueError) as err:
        parser.error(str(err))
    status = 0
    reports = {}
    for name, required in inventory.items():
        path = args.input / (name + ".xml")
        try:
            if args.out.resolve() == path.resolve():
                parser.error("Output cannot replace an input report")
            if not path.is_file() or path.stat().st_size > 10 * 1024 * 1024:
                raise ValueError("Missing or oversized report")
            result = decide(parse_junit_xml(path), required)
            result["sha256"] = sha256(path.read_bytes()).hexdigest()
        except (OSError, ResultParseError, ValueError, KeyError) as err:
            result = {
                "passed": False,
                "reasons": ["invalid_evidence"],
                "message": str(err),
            }
            status = 2
        reports[name] = result
        if not result["passed"]:
            status = max(1, status)
        print(name, "PASS" if result["passed"] else "BLOCK", *result["reasons"])
    output = {"passed": status == 0, "exit_code": status, "projects": reports}
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(
        json.dumps(output, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n"
    )
    return status


if __name__ == "__main__":
    raise SystemExit(main())
