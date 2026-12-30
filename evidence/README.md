# 如何验证 QualityFlow

| 想要核对的能力 | 输入与输出 | 结论边界 |
|---|---|---|
| [核心订单套件](../docs/orderproof.md) | 通过 HTTP 提交 `orderproof-api`，核对 55 个必跑节点、功能门禁、归档 JUnit | 在 Worker 实际执行。无浏览器、无外部订单系统 |
| [订单独立门禁](business/postgres-verdict.json) | [默认回归](business/OrderProof.xml) 和 [PostgreSQL](business/OrderProofPostgres.xml) 均已移除机器名与终端输出 | 离线重新判定已有测试报告。独立 CI 从空目录生成本次输入 |
| [真实工具实验](tool-lab/index.html) | [原始采集](tool-lab/recording.json) 和 [试验判定](tool-lab/summary.json) | 重新执行本机工具校验轨迹，回放时不再调用模型 |
| [两种回执丢失](../tests/browser/test_submission.py) | Chromium 在请求被服务端接受后让响应断开或返回 503 | 刷新后原输入可取回 Run，确认成功后可新建 |
| [队列失联恢复](../docs/queue-recovery.md) | 临时 PostgreSQL、Redis，阻塞、丢弃与并发重放消息 | 只限制领取前的补发，待发布阶段另行重试 |

两个工作流均按检出的提交运行。打开[验证分支的 Actions 列表](https://github.com/liuyaohui666/Quality-flow/actions?query=branch%3Averify%2Fqualityflow-orderproof-20261230)，核对提交、任务、各步状态和实际执行日志。不能用历史提交的成功状态代替本次结果。不会调用付费模型或可选的公网 Restful Booker 服务。

## 报告与判断

`python -m scripts.agent_lab.tool_lab` 复算归档，`python -m scripts.tool_report` 导出可以离线打开的逐题报告。历史记录给出拒绝发布的样例。只有在指定七天内新采集的完整数据并启用 `--enforce` 时，质量拒绝才以退出码 1 阻断，证据无效返回 2。候选检查流程见[实验协议](../docs/agent-lab.md)。

## 一次心跳测试偶发失败的定位

重复验收时，`test_heartbeat_exception_kills_process_tree_and_is_propagated` 曾读到空的进程号。测试子进程创建了 `pytest.pid`，尚未写完，心跳回调已经将“文件存在”当作可以终止进程的信号。在临时测试副本中把文件打开和写入之间的间隔加长 150 毫秒，旧逻辑再次触发空值异常。改成在同目录写完临时文件并关闭，再原子替换为最终文件名，同一故障实验通过。正式用例不依赖新增延时，仍验证原异常传播和进程树已退出。可用以下命令检查相关用例。

```console
python -m pytest -q tests/unit/test_pytest_runner.py tests/unit/test_subprocess_runner.py -k heartbeat
```

## 复验本机服务链路

已用 PostgreSQL 17.12 和 Windows Redis 3.0.504 启动全新的本机实例。使用临时目录、随机密码、动态回环端口，集成与 E2E 分开建库。脚本在结束时关闭自己启动的进程。Celery 采用单进程 solo 模式。本机旧版 Redis 与 Kombu 5.7.0 的队列绑定脚本不兼容。下面的开发环境使用已复验的兼容组合。旧版 Redis 只用于隔离的本地实验。已有 Docker 环境可沿用原项目 Redis 7 配置。

从 QualityFlow 目录运行，确认 PATH 上已有 `initdb`、`pg_ctl`、`createdb` 和 `redis-server`。请使用普通用户。

```powershell
python -m venv .venv
$py = ".\.venv\Scripts\python.exe"
& $py -m pip install ".[dev,browser]" "celery==5.5.3" "kombu==5.5.4"
& $py -m pip check
& $py -m ruff check .
& $py -m pytest tests/unit -q
& $py -m playwright install --only-shell chromium
& $py -m scripts.verify_local_stack --with-browser
```

[一键验证脚本](../scripts/verify_local_stack.py) 默认写 `reports/stack/integration.xml` 与 `reports/stack/e2e.xml`。可用 `--out` 另选目录，或用 `--stage integration`、`--stage e2e` 选择阶段。仅验证本地回环部署。若没有新建数据库的本机工具，仍可单独复算实验和业务门禁。不要直接用已有开发库执行集成测试，库内会执行测试数据清理。
