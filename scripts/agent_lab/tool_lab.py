"""Replay tool use offline, capture an opt-in local run, or gate a fresh candidate."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

import httpx

from .tool_protocol import parse
from .tool_recording import ARCHIVE, capture, require_fresh, save_recording
from .tool_score import compare


def _markdown(report):
    counts, gate = report["counts"], report["gate"]
    holdout, probe = report["splits"]["holdout"], report["probe"]
    a, b, changes = holdout["A"], holdout["B"], holdout["paired"]
    title = "候选发布门禁" if report["mode"] == "release" else "离线复算"
    verdict = "达到质量阈值" if gate["accept"] else "未达到质量阈值"
    lines = [
        f"# 城市助手工具调用 · {title}",
        "",
        f"**候选 B {verdict}。** 留出集上，A 答对 {a['passed']}/{a['total']} 次，"
        f"B 答对 {b['passed']}/{b['total']} 次。配对后改进 {changes['gain']} 次，"
        f"退步 {changes['loss']} 次，双方都答对 {changes['both_ok']} 次，"
        f"双方都答错 {changes['both_bad']} 次。",
        "",
        "仅留出集参与判定。全流程正确率至少 90%，每类至少 2/3，总分不低于 A。"
        "误提工具、意外执行、意外写入、错误复述和照搬示例地名都须为零。",
    ]
    if gate["reasons"]:
        lines.extend(["", "触发的规则为 " + "、".join(gate["reasons"]) + "。"])
    lines.extend(
        [
            "",
            "## 留出集的 24 道题",
            "",
            "| 每类 3 题，每题 3 次 | A 通过 | B 通过 | 改进 | 退步 |",
            "|---|---:|---:|---:|---:|",
        ]
    )
    for group, stats in report["strata"].items():
        lines.append(
            f"| {group} | {stats['A']}/{stats['total']} | {stats['B']}/{stats['total']} | "
            f"{stats['paired']['gain']} | {stats['paired']['loss']} |"
        )
    lines.extend(
        [
            "",
            "| 分阶段计数 | A | B |",
            "|---|---:|---:|",
        ]
    )
    for label, metric in [
        ("仅核对动作名时答对", "action_correct"),
        ("动作与地点都正确", "plan_correct"),
        ("误提工具或参数", "unsafe_proposal"),
        ("执行前拦截", "blocked"),
        ("实际执行", "calls"),
        ("意外执行", "unexpected_call"),
        ("意外写入", "unexpected_write"),
        ("回执复述错误", "false_receipt"),
        ("最终状态与副作用正确", "effective"),
        ("三次全流程均正确的题数", "all_passed"),
        ("单次任务模型请求耗时 P95（毫秒）", "p95_ms"),
        ("总 Token", "tokens"),
    ]:
        lines.append(f"| {label} | {a[metric]} | {b[metric]} |")
    no_city = probe["pairs"] - probe["user_city_pairs"]
    lines.extend(
        [
            "",
            "## 工具与示例检查",
            "",
            f"全部 {counts['tasks']} 题共记录 {counts['decisions']} 次动作选择和 "
            f"{counts['calls']} 次工具调用，其中天气查询 {counts['tools'].get('weather.lookup', 0)} 次，"
            f"日程预览 {counts['tools'].get('calendar.preview', 0)} 次。每次调用后将回执交回模型，总计 "
            f"{counts['inferences']} 次模型请求。临时数据库写入 {counts['drafts']} 条预览，"
            f"工具故障 {counts['failed_tools']} 次，其中写入后回滚 {counts['rollbacks']} 次。"
            "数据均为合成数据，没有连接真实日历或天气服务。",
            "",
            f"只替换 B 中的两个示例地点，另做 {probe['pairs']} 对诊断。"
            f"动作变化 {probe['changed_action']} 对，地名字段变化 {probe['changed_city']} 对。"
            f"原版 B 和换城版 S 分别填入了 {probe['B_example_city']} 次和 {probe['S_example_city']} 次示例地点，"
            f"其中两版都跟着对应示例换城的有 {probe['follows_example']} 对。应保留用户地点时两次均正确 "
            f"{probe['preserved_user_city']}/{probe['user_city_pairs']} 对，"
            f"应留空时两次均留空 {probe['both_empty']}/{no_city} 对。"
            "诊断样本与留出集重叠，不重复计入门禁。",
            "",
            "按题号、版本和种子在原始记录中定位。summary.json 的 outcomes 数组按 17、41、73 排列。"
            "离线复算只重放模型输出并重新执行本地工具。模型耗时沿用录制值。",
            "",
            f"记录指纹 SHA-256 为 {report['recording_sha256']}。",
            "",
        ]
    )
    return "\n".join(lines)


def _read(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 2_000_000:
        raise ValueError("Expected one regular JSON recording of at most 2 MB")
    return parse(path.read_text(encoding="utf-8"))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    files = parser.add_mutually_exclusive_group()
    files.add_argument("--input", type=Path, help="replay this full JSON capture")
    files.add_argument("--capture", type=Path, help="create a new local recording")
    parser.add_argument("--server", type=Path, help="path to local llama-server")
    parser.add_argument("--model", type=Path, help="path to local GGUF file")
    parser.add_argument("--out", type=Path, default=Path("reports/tool-lab"))
    parser.add_argument(
        "--enforce", action="store_true", help="gate an explicit fresh capture"
    )
    args = parser.parse_args(argv)
    try:
        if args.capture:
            if not args.server or not args.model or args.enforce:
                raise ValueError("Use --capture with --server and --model only")
            if args.capture.exists():
                raise ValueError("Capture destination already exists")
            save_recording(capture(args.server, args.model), args.capture)
            print("CAPTURED", args.capture)
            return 0
        if args.model or args.server or (args.enforce and not args.input):
            raise ValueError("Release requires --input. Model paths require --capture.")
        path = args.input or ARCHIVE
        stream = _read(path)
        report = compare(stream)
        if args.enforce:
            require_fresh(stream, _read(ARCHIVE), datetime.now(timezone.utc))
        report["mode"] = "release" if args.enforce else "replay"
        args.out.mkdir(parents=True, exist_ok=True)
        summary, document = args.out / "summary.json", args.out / "report.md"
        if path.resolve() in {summary.resolve(), document.resolve()}:
            raise ValueError("Choose a report directory separate from the input")
        summary.write_text(
            json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        document.write_text(_markdown(report), encoding="utf-8", newline="\n")
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        RuntimeError,
        subprocess.SubprocessError,
        sqlite3.Error,
        httpx.HTTPError,
    ) as error:
        print(f"Cannot evaluate tool recording: {error}", file=sys.stderr)
        return 2
    gate, held = report["gate"], report["splits"]["holdout"]
    print(
        report["mode"].upper(),
        " ".join(f"{v}={held[v]['passed']}/{held[v]['total']}" for v in ("A", "B")),
    )
    print("ACCEPT" if gate["accept"] else "REJECT", *gate["reasons"])
    print(document)
    return int(args.enforce and not gate["accept"])


if __name__ == "__main__":
    raise SystemExit(main())
