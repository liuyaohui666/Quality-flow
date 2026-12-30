# OrderProof 接入与回归

先在 QualityFlow 的创建测试页选择接口测试和 `orderproof-api`。这个入口固定执行本仓库的订单样例，不连接外部电商或支付服务。所有数据都由测试初始化。浏览器与独立 PostgreSQL 检查走单独的 CI 任务。

| 范围 | 执行方式 | 判定依据 |
|---|---|---|
| Worker 核心回归 | 在独立 Attempt 工作区运行 5 个测试文件，关闭 pytest 插件自动加载 | 55 个必跑节点，全部通过，零失败和错误。缺一个必跑节点也拦截 |
| 独立订单回归 | 分别以串行与两个 pytest-xdist 进程执行同一套测试 | [120 个节点](../config/business_inventory.json)，包括 Chromium 交互和 Hypothesis 状态模型 |
| PostgreSQL 复核 | `pgchecks` 启动临时集群，每个用例使用独立 schema | [27 个节点](../config/postgres_inventory.json)，含行锁、回调竞争、过期和资金对账 |
| 故障检出 | `experiments/mutations.py` 逐项修改临时副本 | 测试必须命中预期断言，导入失败、超时或无关异常不算检出 |

55 个节点是独立回归的子集。串行和双进程是同一批测试，切换 PostgreSQL 后也会复用测试逻辑。以上数字不能相加当作不同业务需求。

## 跟踪一次真实执行

平台服务启动后，可用 `python scripts/ci_gate.py --api-url http://127.0.0.1:18000 --suite-id orderproof-api --timeout 120` 提交并等待最终结果。直接使用 HTTP 时，向 `POST /api/v1/runs` 发送请求头 `Idempotency-Key` 和下面的 JSON。重试同一任务请沿用相同的键。

```json
{"suite_id": "orderproof-api", "parameters": {}}
```

1. [套件注册表](../config/suites.yaml) 固定工作目录、参数、命令、源码摘要和用例清单。API 不接受脚本路径、命令或外部仓库 URL。
2. Worker 在复制后的工作区核验文件名和内容。跨平台换行按 LF 统一。源码变化会在启动 pytest 前以 `infra_failed/unknown` 结束。旧套件的描述型版本号不具备这种校验。
3. Flask 在本机临时端口提供真实 HTTP 接口。测试分别创建 SQLite 库和受控时钟，构造多访客、多商品、支付回调与订单过期。例见[异步用例](../demo_suites/orderproof/tests/test_async.py)和[并发用例](../demo_suites/orderproof/tests/test_races.py)。
4. [pytest Runner](../src/quality_flow/runners/pytest_runner.py) 解析 JUnit。若 pytest 返回 0 但缺少关键节点，功能门禁记录 `missing_coverage`，Run 为 `completed/failed`。解析失败和重复节点归为不可信报告。
5. [端到端测试](../tests/e2e/test_quality_flow.py) 逐项比对 `/cases`、功能门禁和下载的 JUnit。重复投递不会放宽当前套件的 Attempt 预算。

## 独立复验

在仓库根目录运行以下 PowerShell 命令。Python 3.13，PostgreSQL 服务端工具可在 PATH 中找到。Linux 需满足 Chromium 的系统依赖。测试在复制出的新目录运行，保留原始套件的内容摘要。

```powershell
python -m venv .op-env
$py = (Resolve-Path .op-env/Scripts/python.exe).Path
& $py -m pip install -r demo_suites/orderproof/requirements.txt -r requirements-lab.txt
& $py -m playwright install --only-shell chromium
$env:PYTHONPATH = (Resolve-Path src).Path
& $py -m scripts.orderproof_suite
Remove-Item Env:PYTHONPATH
$run = (New-Item -ItemType Directory -Path ("reports/order-" + [guid]::NewGuid())).FullName
Copy-Item -LiteralPath demo_suites/orderproof -Destination "$run/source" -Recurse
Push-Location "$run/source"
try {
  & $py -m pytest -q --junitxml=../OrderProof.xml
  & $py -m pytest -q -n 2 --dist loadfile --junitxml=../parallel/OrderProof.xml
  & $py -m pytest -q pgchecks --junitxml=../OrderProofPostgres.xml
  & $py experiments/mutations.py
} finally {
  Pop-Location
}
$env:PYTHONPATH = (Resolve-Path src).Path
& $py -m scripts.business_gate --input $run --extra-inventory config/postgres_inventory.json --out "$run/verdict.json"
& $py -m scripts.business_gate --input "$run/parallel" --out "$run/parallel/verdict.json"
```

每条命令均应成功，任一步返回非零都需要检查。最后两个命令分别使用本轮和并行运行刚生成的 XML。未带 `--input` 时使用历史样例，适合核对门禁逻辑。[工作流](../.github/workflows/orderproof.yml) 每次创建全新目录，避免沿用旧的绿色报告。

 [第一次远程回归](https://github.com/liuyaohui666/Quality-flow/actions/runs/52667634399)的软件检查通过，上传日志却提示没有匹配文件。审计脚本读到了 5 份报告，上传步骤却选择了隐藏目录本身。新版改用 `.ci-evidence/orderproof`，额外收录 `mutations.json`，上传前逐个检查 6 份文件均非空，再执行内容审计。任何一份缺失都不能判为交付成功。

| 业务门禁退出码 | 含义 |
|---|---|
| 0 | 所有必跑节点存在，整份报告通过 |
| 1 | 存在失败、错误、跳过或漏跑。新增用例也必须通过 |
| 2 | 报告缺失、过大、无法解析、节点重复或配置不合法 |

## 更新可信套件

`demo_suites/orderproof` 只收录可运行代码、测试、依赖清单和执行配置。它不需要独立仓库或运行期下载。若手头还有完整的 OrderProof 目录，可以在 QualityFlow 开发环境运行以下命令。

```powershell
python -m scripts.orderproof_suite --source ../OrderProof
# 仅在审阅源代码后，显式复制并更新版本
python -m scripts.orderproof_suite --source ../OrderProof --sync
```

同步使用文件类型白名单。旧文件消失时先报告差异，避免自动删除。同步不会重写用例基线。若增删或改名，请审阅 JUnit 的节点差异，分别更新业务、PostgreSQL 和 Worker 范围，保留漏跑负例。存量任务按受理时的摘要执行，换版后遇到摘要不一致要重新提交。校验摘要只能发现内容漂移，不能替代源码审查或隔离不可信代码。
