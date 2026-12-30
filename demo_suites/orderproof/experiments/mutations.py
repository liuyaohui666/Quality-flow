"""在临时副本中逐项恢复错误，要求相应用例因预期断言失败。"""

import json
import os
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = Path(os.getenv("ORDERPROOF_ARTIFACTS", "artifacts")).resolve() / "mutations"


@dataclass(frozen=True)
class Fault:
    label: str
    before: str
    after: str
    test: str
    clue: str
    target: str = "orderproof/store.py"


FAULTS = [
    Fault(
        "刚好达到门槛时拒绝优惠券",
        'subtotal < COUPON["minimum"]',
        'subtotal <= COUPON["minimum"]',
        "tests/test_checkout.py::test_reserve_at_exact_threshold",
        "422 == 201",
    ),
    Fault(
        "最后一本无法售出",
        "WHERE stock>=?",
        "WHERE stock>?",
        "tests/test_races.py::test_last_unit_has_one_winner",
        "NO_STOCK",
    ),
    Fault(
        "取消成功但库存没有归还",
        "stock=stock+?",
        "stock=stock+0*?",
        "tests/test_lifecycle.py::test_cancel_then_retry_original_key",
        "[(3,)] == [(5,)]",
    ),
    Fault(
        "错误地按原价退款",
        '(order["id"], order["total"], charge["payment_id"]),',
        '(order["id"], order["subtotal"], charge["payment_id"]),',
        "tests/test_lifecycle.py::test_pay_refund_retries_and_reuse",
        "9980",
    ),
    Fault(
        "手机下单后只滚动到标题",
        'byId("order-" + changedOrder)',
        'byId("orders-title")',
        "tests/ui/test_checkout_ui.py::test_mobile_threshold_cancel_and_reuse[mobile]",
        "in viewport",
        "orderproof/static/shop.js",
    ),
    Fault(
        "已成功下单但读回失败后仍允许重复写入",
        "if (confirmed) {",
        "if (false) {",
        "tests/ui/test_confirmation.py::test_known_created_fences_writes_until_fresh_store[without-coupon]",
        "Locator expected to contain text",
        "orderproof/static/shop.js",
    ),
    Fault(
        "恰好截止时仍收款",
        'now >= order["expires_at"]',
        'now > order["expires_at"]',
        "tests/test_async.py::test_exact_deadline_for_direct_payment[at-deadline]",
        "200 != 409 (ORDER_EXPIRED)",
    ),
    Fault(
        "退款时漏归还中性笔库存",
        "stock=stock+? WHERE sku=?",
        "stock=stock+? WHERE sku=? AND sku<>'PEN'",
        "tests/test_multiline.py::test_multiline_pricing_reorder_and_refund",
        "(2,)",
    ),
]


def run(tests, name, fault=None):
    with TemporaryDirectory(prefix="orderproof-") as tmp:
        sandbox = Path(tmp)
        for folder in ("orderproof", "audit", "tests"):
            shutil.copytree(
                ROOT / folder,
                sandbox / folder,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )
        shutil.copyfile(ROOT / "pytest.ini", sandbox / "pytest.ini")
        if fault:
            path = sandbox / fault.target
            original = path.read_text(encoding="utf-8")
            if original.count(fault.before) != 1:
                raise RuntimeError(f"{name} 的替换位置不唯一，请更新实验定义")
            path.write_text(original.replace(fault.before, fault.after), encoding="utf-8")

        output = OUTPUT / name
        env = {**os.environ, "PYTHONUTF8": "1", "ORDERPROOF_ARTIFACTS": str(output)}
        env.pop("PYTHONPATH", None)
        env.pop("PYTEST_ADDOPTS", None)
        env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
        command = [sys.executable, "-B", "-m", "pytest", "-q", "--junitxml=result.xml", *tests]
        result = subprocess.run(
            command, cwd=sandbox, env=env, capture_output=True, encoding="utf-8", timeout=90
        )
        report = sandbox / "result.xml"
        if not report.exists():
            raise RuntimeError(result.stdout + result.stderr)
        cases = ET.parse(report).findall(".//testcase")
        if len(cases) != len(tests) or any(
            c.find("error") is not None or c.find("skipped") is not None for c in cases
        ):
            raise RuntimeError(result.stdout + result.stderr)
        failures = [failure for case in cases for failure in case.findall("failure")]
        if not fault:
            if result.returncode or failures:
                raise RuntimeError("未修改的副本没有通过基线测试\n" + result.stdout + result.stderr)
            return None
        if result.returncode != 1 or len(failures) != 1:
            raise RuntimeError(f"{name} 未检出或执行异常\n" + result.stdout + result.stderr)
        explanation = failures[0].get("message", "")
        if (
            fault.clue not in explanation
            or "AssertionError" not in (failures[0].text or "")
            and "assert " not in explanation
        ):
            raise RuntimeError(f"{name} 未出现预期断言\n" + result.stdout)
        if fault.target.endswith(".js"):
            folder = output / cases[0].get("name")
            if not (folder / "failure.png").is_file():
                raise RuntimeError("没有生成视口截图")
            with ZipFile(folder / "trace.zip") as trace:
                if "trace.trace" not in trace.namelist() or trace.testzip() is not None:
                    raise RuntimeError("浏览器跟踪文件无效")
        return {
            "id": name,
            "fault": fault.label,
            "test": fault.test,
            "observed": explanation.splitlines()[0],
        }


def main():
    OUTPUT.mkdir(parents=True, exist_ok=True)
    run([fault.test for fault in FAULTS], "baseline")
    print(f"基线用例通过 {len(FAULTS)} 项")
    detected = []
    for index, fault in enumerate(FAULTS, 1):
        record = run([fault.test], f"M{index}", fault)
        print(record["id"], "已检出", record["fault"])
        detected.append(record)
    (OUTPUT / "results.json").write_text(
        json.dumps(detected, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"已检出 {len(detected)}/{len(FAULTS)} 项预设错误，证据位于 {OUTPUT}")


if __name__ == "__main__":
    main()
