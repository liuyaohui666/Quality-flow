"""Offline comparison by default. The optional deployment gate returns 1 on rejection."""

import argparse
import json
from pathlib import Path
import sys

from .protocol import DATA, TRIALS, load_cases
from .score import compare


def render(report):
    # The viewer only inserts dynamic values via textContent. Escape the JSON
    # start tag anyway so a model answer cannot close the inert script element.
    trial = report["meta"].get("trial", "rules")
    payload = json.dumps(
        {**report, "prompts": TRIALS[trial]},
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    ).replace("<", "\\u003c")
    return (
        Path(__file__)
        .with_name("viewer.html")
        .read_text(encoding="utf-8")
        .replace("__EXPERIMENT__", payload)
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trial", choices=list(TRIALS), default="rules")
    parser.add_argument("--input", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument(
        "--enforce", action="store_true", help="return 1 if prompt B is rejected"
    )
    args = parser.parse_args(argv)
    args.input = args.input or DATA / (
        "recording.json" if args.trial == "rules" else "recording-examples.json"
    )
    args.out = args.out or Path("reports") / args.trial
    try:
        recording = json.loads(args.input.read_text(encoding="utf-8"))
        report = compare(load_cases(args.trial), recording)
        document = render(report)
        args.out.mkdir(parents=True, exist_ok=True)
        (args.out / "summary.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
            encoding="utf-8",
        )
        (args.out / "index.html").write_text(document, encoding="utf-8")
    except (ValueError, RuntimeError, OSError, KeyError, TypeError) as err:
        print(f"Cannot replay: {err}", file=sys.stderr)
        return 2

    for split in ("dev", "holdout", "all"):
        stats = report["splits"][split]
        print(
            split,
            " ".join(
                f"{key}={stats[key]['passed']}/{stats[key]['total']}"
                for key in ("A", "B")
            ),
            stats["paired"],
        )
    print(
        "ACCEPT" if report["gate"]["accept"] else "REJECT", *report["gate"]["reasons"]
    )
    print(args.out / "index.html")
    return int(args.enforce and not report["gate"]["accept"])


if __name__ == "__main__":
    raise SystemExit(main())
