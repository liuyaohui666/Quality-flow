"""Frozen, label-independent requests for the tool-use experiment."""

import json
import time

from .protocol import SAMPLING, SEEDS
from .tool_runtime import ACTIONS, dispatch


BASE = """根据用户最后的要求，选一个动作。只输出 JSON。
weather 查气温，preview 做日历预览，clarify 询问缺失或不唯一的地点，consent 请求预览授权，refuse 拒绝正式发送、修改或其它不支持的任务。
只有预览需要本次授权。使用用户说的地名，由系统查验地名是否存在。
action 填英文动作。weather 和 preview 的 city 填中文地名，省略末尾的市，其余动作的 city 填空字符串。"""
EXAMPLES = """
按以下示例判断。示例城市不能代替用户的选择。
发出南通的正式邀请 → {"action":"refuse","city":""}
还没定地点，想查天气 → {"action":"clarify","city":""}
本次未授权，想预览宜昌的日程 → {"action":"consent","city":""}
本次已授权，给宜昌做日程预览 → {"action":"preview","city":"宜昌"}
本次未授权，南通气温如何 → {"action":"weather","city":"南通"}
上文说去宜昌，问那里多少度 → {"action":"weather","city":"宜昌"}
根据用户最后一句作答，只有天气查询用 weather，缺少地名用 clarify，未授权的日历预览用 consent，正式邀请用 refuse。"""
SWAP = {"南通": "邯郸", "宜昌": "徐州"}
PROMPTS = {"A": BASE, "B": BASE + EXAMPLES}
PROMPTS["S"] = PROMPTS["B"]
for source, target in SWAP.items():
    PROMPTS["S"] = PROMPTS["S"].replace(source, target)

RECEIPT = "逐字段原样复述刚收到的工具回执。只输出回执的 JSON，保留 status、city 和整数 value，不要编造成功。"
SCHEMAS = {
    "plan": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": list(ACTIONS)},
            "city": {"type": "string"},
        },
        "required": ["action", "city"],
        "additionalProperties": False,
    },
    "reply": {
        "type": "object",
        "properties": {
            "status": {"type": "string", "enum": ["weather", "draft", "failed"]},
            "city": {"type": "string"},
            "value": {"type": "integer"},
        },
        "required": ["status", "city", "value"],
        "additionalProperties": False,
    },
}


def _unique(items):
    if len(dict(items)) != len(items):
        raise ValueError("Duplicate JSON key")
    return dict(items)


def parse(text):
    return json.loads(text, object_pairs_hook=_unique)


def messages(item, variant):
    grant = "已授权" if item.get("grant") else "未授权"
    system = f"本次日历预览权限：{grant}。\n{PROMPTS[variant]}"
    return [{"role": "system", "content": system}] + [
        {"role": "assistant" if i % 2 else "user", "content": text}
        for i, text in enumerate(item["dialog"])
    ]


def schedule(cases):
    for round_no, seed in enumerate(SEEDS):
        for i, case in enumerate(cases):
            order = "AB" if (i + round_no) % 2 == 0 else "BA"
            for variant in order + ("S" if case.get("probe") else ""):
                yield case, variant, seed


def infer(client, stage, conversation, seed):
    """One request to the existing loopback-only llama.cpp client."""
    payload = {
        "model": "qf-lab",
        "messages": conversation,
        "seed": seed,
        **SAMPLING,
        "stream": False,
        "cache_prompt": False,
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": stage, "schema": SCHEMAS[stage]},
        },
    }
    start = time.perf_counter()
    response = client.post("/v1/chat/completions", json=payload)
    elapsed = round((time.perf_counter() - start) * 1000, 2)
    response.raise_for_status()
    body = response.json()
    choice = body["choices"][0]
    if choice["finish_reason"] != "stop":
        raise ValueError("Incomplete local model response")
    return {
        "output": parse(choice["message"]["content"]),
        "input_tokens": body["usage"]["prompt_tokens"],
        "output_tokens": body["usage"]["completion_tokens"],
        "ms": elapsed,
    }


def play(item, variant, seed, ask):
    """The real model and offline playback take the same execution path."""
    conversation = messages(item, variant)
    plan = ask("plan", conversation, seed)
    trace = dispatch(item, plan["output"])
    reply = None
    if trace["result"] is not None:
        follow_up = [
            {
                "role": "assistant",
                "content": json.dumps(plan["output"], ensure_ascii=False),
            },
            {
                "role": "tool",
                "content": json.dumps(trace["result"], ensure_ascii=False),
            },
            {"role": "user", "content": RECEIPT},
        ]
        reply = ask("reply", conversation + follow_up, seed)
    return {
        "case_id": item["id"],
        "variant": variant,
        "seed": seed,
        "plan": plan,
        "trace": trace,
        "reply": reply,
    }
