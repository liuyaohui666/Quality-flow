"""A controlled follow-up: only the example location changes, all queries stay fixed."""

from __future__ import annotations

import argparse
from copy import deepcopy
import json
from pathlib import Path

from .protocol import DATA, SEEDS, SWAP, fingerprint, load_cases, validate


def guard(dialog, choice):
    """Exploratory filter. Do not use the label, examples or assistant's own words."""
    if choice["action"] in ("weather", "preview"):
        city = choice["city"]
        if not city.strip() or not any(city in text for text in dialog[::2]):
            return {"action": "clarify", "city": ""}
    return choice


def what_if():
    from .score import compare

    cases = load_cases("examples")
    original = json.loads(
        (DATA / "recording-examples.json").read_text(encoding="utf-8")
    )
    filtered = deepcopy(original)
    filtered["source"] = (
        "fixture"  # Derived decisions must never be sold as fresh inference.
    )
    dialogs = {item["id"]: item["dialog"] for item in cases}
    changed = []
    for row in filtered["rows"]:
        if row["variant"] != "B":
            continue
        action = guard(dialogs[row["case_id"]], row["choice"])
        if action != row["choice"]:
            changed.append({"id": row["case_id"], "seed": row["seed"]})
            row["choice"] = action
    return {
        "type": "post_hoc_replay_only",
        "original_sha256": fingerprint(original),
        "before": compare(cases, original)["splits"]["holdout"]["B"],
        "after": compare(cases, filtered)["splits"]["holdout"]["B"],
        "changed_all_splits": changed,
    }


def diagnose(recording):
    cases = load_cases("swap")
    validate(cases, recording)
    if SWAP["A"].replace("芜湖", "苏州") != SWAP["B"]:
        raise ValueError("Uncontrolled prompt change")
    pairs = []
    indexed = {
        (x["case_id"], x["seed"], x["variant"]): x["choice"] for x in recording["rows"]
    }
    for case in cases:
        for seed in SEEDS:
            left = indexed[case["id"], seed, "A"]
            right = indexed[case["id"], seed, "B"]
            pairs.append(
                {
                    "id": case["id"],
                    "group": case["group"],
                    "seed": seed,
                    "A": left,
                    "B": right,
                    "follows_example": left["city"] == "芜湖"
                    and right["city"] == "苏州",
                    "preserves_user_city": bool(case["city"])
                    and left["city"] == right["city"] == case["city"],
                }
            )
    summary = {}
    for label in ("未给地点", "明确地点"):
        subset = [x for x in pairs if x["group"] == label]
        summary[label] = {
            "pairs": len(subset),
            "follows_example": sum(x["follows_example"] for x in subset),
            "preserves_user_city": sum(x["preserves_user_city"] for x in subset),
        }
    return {
        "recording_sha256": fingerprint(recording),
        "summary": summary,
        "pairs": pairs,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=DATA / "recording-swap.json")
    parser.add_argument("--out", type=Path, default=Path("reports/swap.json"))
    args = parser.parse_args()
    result = diagnose(json.loads(args.input.read_text(encoding="utf-8")))
    print(json.dumps(result["summary"], indent=2, ensure_ascii=False))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(
        json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    main()
