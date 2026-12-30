"""交替执行完整串行和双进程测试，比较端到端墙钟时间及收集到的用例。"""

import argparse
import json
import os
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from statistics import median

ROOT = Path(__file__).resolve().parents[1]
OUT = Path(os.getenv("ORDERPROOF_ARTIFACTS", "artifacts")).resolve() / "benchmark"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--rounds", type=int, default=3)
    options = parser.parse_args()
    if options.rounds < 2:
        parser.error("至少复跑两轮")
    OUT.mkdir(exist_ok=True, parents=True)
    history = []
    baseline = None
    for number in range(1, options.rounds + 1):
        modes = ["serial", "xdist"] if number % 2 else ["xdist", "serial"]
        for mode in modes:
            xml = OUT / f"{number}-{mode}.xml"
            command = [sys.executable, "-m", "pytest", "-q", f"--junitxml={xml}"]
            if mode == "xdist":
                command.extend(["-n", "2", "--dist", "loadfile"])
            start = time.perf_counter()
            subprocess.run(command, cwd=ROOT, check=True)
            seconds = round(time.perf_counter() - start, 3)
            report = ET.parse(xml)
            if any(
                report.find(".//" + status) is not None
                for status in ["skipped", "error", "failure"]
            ):
                raise RuntimeError("存在失败或跳过，本轮不能计入基准")
            cases = sorted(
                (c.get("classname"), c.get("name")) for c in report.findall(".//testcase")
            )
            if not cases or (baseline is not None and cases != baseline):
                raise RuntimeError("用例集合不一致，不能直接比较")
            baseline = cases
            history.append(dict(round=number, mode=mode, seconds=seconds, passed=len(cases)))
            print(history[-1], flush=True)
    summary = {
        mode: median(r["seconds"] for r in history if r["mode"] == mode)
        for mode in ("serial", "xdist")
    }
    result = {
        "runs": history,
        "median_seconds": summary,
        "serial_over_xdist": round(summary["serial"] / summary["xdist"], 3),
    }
    (OUT / "timings.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(result)


if __name__ == "__main__":
    main()
