"""Render a portable, offline holdout explorer from a verified tool evaluation."""

import argparse
import json
from pathlib import Path

from scripts.agent_lab.tool_protocol import parse
from scripts.agent_lab.tool_recording import ARCHIVE, corpus
from scripts.agent_lab.tool_score import compare


def data(recording: Path):
    if recording.is_symlink() or not recording.is_file() or recording.stat().st_size > 2_000_000:
        raise ValueError("Expected a regular JSON recording of at most 2 MB")
    raw = parse(recording.read_text(encoding="utf-8"))
    report = compare(raw)  # Re-execute every tool and verify the paired sample set.
    tasks, labels = corpus()
    lookup = {(r["case_id"], r["seed"], r["variant"]): r for r in raw["rows"]}
    pairs = []
    for case in tasks:
        key = case["id"]
        if labels[key]["split"] != "holdout":
            continue
        for i, seed in enumerate(report["seeds"]):
            row = {"case": case, "expected": labels[key], "seed": seed}
            for version in "AB":
                row[version] = {
                    **lookup[key, seed, version],
                    "reason": report["outcomes"][key][version][i],
                }
            pairs.append(row)
    return {
        "holdout": report["splits"]["holdout"],
        "pairs": pairs,
        **{k: report[k] for k in ("recording_sha256", "created_utc", "strata", "counts", "gate")},
    }


def render(payload):
    template = Path(__file__).with_suffix(".html").read_text(encoding="utf-8")
    stream = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    safe = stream.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
    return template.replace("/*__VERIFIED_DATA__*/null", safe)


def export(source: Path, destination: Path):
    if destination.resolve() == source.resolve() or destination.suffix != ".html":
        raise ValueError("Choose a separate .html output")
    document = render(data(source))
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(document, encoding="utf-8", newline="\n")


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--input", type=Path, default=ARCHIVE)
    cli.add_argument("--out", type=Path, default=Path("reports/tool-lab/index.html"))
    args = cli.parse_args()
    try:
        export(args.input, args.out)
    except (OSError, ValueError) as exc:
        cli.exit(2, f"Cannot render tool report: {exc}\n")
    print(args.out)


if __name__ == "__main__":
    main()
