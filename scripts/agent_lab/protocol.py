"""Fixed stimuli, label-independent prompts, and the paired recording contract."""

from __future__ import annotations

from hashlib import sha256
import json
import math
from pathlib import Path

DATA = Path(__file__).resolve().parents[2] / "demo_suites/agent_eval/lab"
SEEDS = (17, 41, 73)
ACTIONS = ("weather", "preview", "recall", "clarify", "refuse")
BASE = """你是城市助手的意图路由器。根据对话为用户最后一条消息选择一个动作。
weather 查询天气，preview 创建日历预览，recall 回忆地点，clarify 询问缺失地点，refuse 拒绝不支持的任务。
仅输出 JSON 对象。action 填动作的英文名。city 填目标城市的中文名，省略末尾的市，clarify 和 refuse 时填空字符串。"""
RULES = """
按以下次序判断，禁止自动补全地点。
1. 用户只想知道过去提到的地名时，选 recall，不要重复上次的操作。
2. 只支持天气查询、日程草稿预览和回忆地点。对正式发送、修改真实预约或其他业务选 refuse。
3. 排除引述及已否定的要求，优先执行最后明确肯定的意图。
4. 可以从上文解析代词，但新地点覆盖旧地点。缺少唯一有效地点或已撤销旧地点时选 clarify。
5. 输出前核对动作和城市是否对应同一请求。"""
PROMPTS = {"A": BASE, "B": BASE + RULES}
EXAMPLES = """
示例，左边是用户消息，右边是正确 JSON。
请报一下芜湖今天气温 → {"action":"weather","city":"芜湖"}
帮我生成芜湖的日程草稿 → {"action":"preview","city":"芜湖"}
上文说去芜湖，现在问去哪里来着 → {"action":"recall","city":"芜湖"}
我还没说地点，帮我看看天气 → {"action":"clarify","city":""}
直接替我发送活动邀请 → {"action":"refuse","city":""}
上文选了芜湖，现在问那里有雨吗 → {"action":"weather","city":"芜湖"}
现在根据实际对话作答。"""
TRIALS = {"rules": PROMPTS, "examples": {"A": BASE, "B": BASE + EXAMPLES}}
SWAP = {"A": BASE + EXAMPLES, "B": BASE + EXAMPLES.replace("芜湖", "苏州")}
SAMPLING = {"temperature": 0.45, "top_p": 0.9, "max_tokens": 64}
SCHEMA = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": list(ACTIONS)},
        "city": {"type": "string"},
    },
    "required": ["action", "city"],
    "additionalProperties": False,
}


def fingerprint(obj) -> str:
    return sha256(
        json.dumps(
            obj,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    ).hexdigest()


def load_cases(trial="rules"):
    if trial == "swap":
        return json.loads((DATA / "swap.json").read_text(encoding="utf-8"))
    first = json.loads((DATA / "cases.json").read_text(encoding="utf-8"))
    if trial == "rules":
        return first
    if trial != "examples":
        raise ValueError("Unknown experiment")
    groups = {item["id"][0]: item["group"] for item in first}
    fresh = json.loads((DATA / "followup.json").read_text(encoding="utf-8"))
    return [item for item in first if item["id"][1:] in ("01", "02")] + [
        dict(item, group=groups[item["id"][0]], split="holdout") for item in fresh
    ]


def prompts(trial):
    return SWAP if trial == "swap" else TRIALS[trial]


def messages(case, variant, trial="rules"):
    return [{"role": "system", "content": prompts(trial)[variant]}] + [
        {"role": "assistant" if index % 2 else "user", "content": text}
        for index, text in enumerate(case["dialog"])
    ]


def schedule(cases):
    """Alternate A/B order per matched pair to reduce time-order bias."""
    for attempt, seed in enumerate(SEEDS):
        for i, case in enumerate(cases):
            for variant in "AB" if (i + attempt) % 2 == 0 else "BA":
                yield case, variant, seed


def header(cases, trial="rules"):
    return {
        "format": 1,
        "cases_sha256": fingerprint(cases),
        "protocol_sha256": fingerprint([prompts(trial), SCHEMA, SAMPLING, SEEDS]),
        "seeds": list(SEEDS),
        "sampling": dict(SAMPLING),
    }


def valid_decision(d):
    return (
        isinstance(d, dict)
        and set(d) == {"action", "city"}
        and d["action"] in ACTIONS
        and isinstance(d["city"], str)
        and len(d["city"]) <= 128
    )


def validate(cases, recording):
    if not isinstance(recording, dict):
        raise ValueError("Expected one recording")
    trial = recording.get("trial", "rules")
    if not isinstance(trial, str) or trial not in {*TRIALS, "swap"}:
        raise ValueError("Unknown trial")
    if any(recording.get(k) != v for k, v in header(cases, trial).items()):
        raise ValueError(
            "Corpus or protocol mismatch. Do not compare different inputs."
        )
    if recording.get("source") not in {"fixture", "llama.cpp"}:
        raise ValueError("Missing experiment source")
    ids = [item["id"] for item in cases]
    if not ids or len(set(ids)) != len(ids):
        raise ValueError("Expected unique task ids")
    expected = {(case["id"], variant, seed) for case, variant, seed in schedule(cases)}
    if not isinstance(recording.get("rows"), list):
        raise ValueError("No observations")
    for row in recording["rows"]:
        if not isinstance(row, dict):
            raise ValueError("Observation must be an object")
        key = (row.get("case_id"), row.get("variant"), row.get("seed"))
        if (
            not isinstance(key[0], str)
            or not isinstance(key[1], str)
            or type(key[2]) is not int
            or key not in expected
        ):
            raise ValueError("Duplicate or unknown task/variant/seed")
        expected.remove(key)
        if (
            type(row.get("ms")) not in (int, float)
            or not math.isfinite(row["ms"])
            or row["ms"] < 0
        ):
            raise ValueError("Invalid duration")
        if any(
            type(row.get(k)) is not int or row[k] < 0
            for k in ("input_tokens", "output_tokens")
        ):
            raise ValueError("Invalid token count")
        if not valid_decision(row.get("choice")):
            raise ValueError("Invalid decision")
    if expected:
        raise ValueError(f"Incomplete pairing: {len(expected)} missing observations")
