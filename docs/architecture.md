# QualityFlow V1 架构与可靠性边界

## 1. 定位

QualityFlow 是单机、模块化控制面加独立执行进程的持续测试演示系统。它只运行版本库中预注册的可信套件，目标是把可靠受理、异步执行、失败分类、质量门禁和证据归档做成可验证闭环。

它不是测试管理 UI、通用任务平台、生产调度系统，也不是恶意代码安全沙箱。

## 2. 进程与权威状态

```mermaid
sequenceDiagram
    participant C as API/CI Client
    participant A as FastAPI
    participant P as PostgreSQL
    participant D as Dispatcher
    participant R as Redis/Celery
    participant W as Worker
    participant X as pytest/Locust/Workflow/Agent Eval
    participant S as ArtifactStore
    participant L as Reconciler

    C->>A: POST /api/v1/runs + Idempotency-Key
    A->>P: Run + run.queued + Outbox (one transaction)
    A-->>C: 202 + run_id
    D->>P: claim pending Outbox
    D->>R: event_id + run_id
    D->>P: mark published
    R->>W: at-least-once delivery
    W->>P: conditional Run claim + Attempt lease
    W->>X: fixed argv in copied attempt workspace
    X-->>W: RunnerOutcome + staged files
    W->>S: copy/checksum artifacts
    W->>P: result aggregate + terminal event (one transaction)
    L->>P: fence expired lease; retry once or terminate
```

PostgreSQL 是唯一权威状态源。Redis/Celery 只传递标识符，不拥有 Run 或 Attempt 状态。Redis 丢失一条尚未确认的消息时，PostgreSQL 中未发布的 Outbox 仍可重投。

## 3. 启动顺序与健康

Compose 启动顺序：

1. PostgreSQL 和 Redis 各自通过健康检查；
2. `migrate` 执行 `alembic upgrade head` 并以 0 退出；
3. API、Dispatcher、Worker、Reconciler 才启动；Worker 还等待 Demo Target ready；
4. API `/health/live` 仅证明进程存活；`/health/ready` 同步检查 PostgreSQL、有限超时的 Redis ping 和非空 Registry；
5. Dispatcher 健康需要最近一次数据库轮询心跳加有限 Redis ping；Worker 需要有限 Celery node ping；Reconciler 需要最近一次数据库轮询心跳。

只有 API 发布到宿主 `127.0.0.1:18000`。PostgreSQL、Redis 和 Demo Target 仅通过 Compose DNS 访问。

## 4. 受理与逻辑幂等

`POST /api/v1/runs` 必须携带 `Idempotency-Key`。服务先读取 Registry 并生成不可变的 suite/gate 快照，再在同一事务中创建：

- Run（初始 `queued/unknown`）；
- `run.queued` 事件；
- 待发布 Outbox。

数据库对幂等键建立唯一约束。两个并发事务都认为键不存在时，只有一个 INSERT 能提交。失败方回滚后在新事务快照中读取赢家。首次读到已有记录和并发冲突回读，均要比较套件 ID、源码版本、解析后的参数和业务 JSON。对象字段顺序不影响结果，数组顺序、值类型、显式空值与缺省语义按解析后的内容比较。有效的异参请求返回 409，响应不回显原请求。无效输入在比较前已被拒绝。

控制台把规范化请求的摘要和未确认的随机键存在当前标签页的 sessionStorage。服务端受理但响应丢失时，即使刷新页面，同一份输入仍可查回原 Run。确认受理后清掉该键。存储不可用时退回页面内存，关闭标签页或换设备无法自动找回。摘要不等同于加密，生产环境仍需要鉴权和数据隔离。

## 5. Outbox 与重复投递

**已发布、尚未领取** 的窗口由独立的排队超时处理。扫描先跳过有待发消息的 Run，用行锁和再次读取的发布历史决定是否补发。每次合法入队最多补发一次，超时不创建虚假 Attempt。补发后再次达到阈值则记录 `run.queue_expired`，终态为 `infra_failed/unknown`。这与下面的 Worker 租约失效各自计数。默认阈值为 300 秒，详见[恢复时序和诊断示例](queue-recovery.md)。

Dispatcher 先在 PostgreSQL 记录发布尝试，再向 Celery 发布 `event_id` 和 `run_id`。只有发布调用返回后才标记完成。

如果消息实际已发出、但数据库标记提交失败，Outbox 会再次投递。这是 at-least-once，不是 exactly-once。Worker 只在 Run 仍为 `queued` 时原子领取指定 `run_id`；重复 delivery 不能创建第二个有效 Attempt 或第二份终态聚合。

## 6. Run/Attempt、租约与竞态围栏

Run 是一次逻辑测试；Attempt 是一次物理领取。领取时同时：

- Run：`queued -> running`；
- 创建 Attempt：`running`；
- 生成不可预测 lease token；
- 写入 heartbeat 与 lease expiry；
- 追加 `run.started`。

执行期间以及 Runner 返回后的 Artifact 持久化阶段，heartbeat 使用 Attempt ID + lease token 的条件更新。终态事务也必须携带同一 token；它锁住 Run 后停止并回收 post-run heartbeat，再锁 Attempt 完成 fencing。Reconciler 对过期租约按同一 Run -> Attempt 顺序加锁并再次检查 token/expiry。旧 Worker 随后提交时因 token/终态不匹配而被拒绝。

只有 Run 的不可变 suite snapshot 显式允许 `worker_lost`，且首次 Attempt 的 lease 过期时，Reconciler 才会把 Attempt 1 置 `abandoned`，并在一个 PostgreSQL 事务中将同一 Run 重新排队、记录 `run.retry_scheduled` 和新增 Outbox；随后最多创建 Attempt 2。Attempt 2 再次失联，或测试、门禁、超时、配置、解析、输出、Artifact 等其他失败，均不自动重试，而是收敛到各自终态。`restful-booker-api` 因写入共享外部服务而明确禁用此策略。

这不是通用自动重试，也不承诺物理测试进程绝不启动两次；它只对显式套件的首次 `worker_lost` 自动重试一次，并保证重复消息不会超出该 Attempt 预算形成额外有效业务结果。

## 7. Runner 与执行边界

预注册 `orderproof-api` 的测试源码与用例清单分别管理。Worker 复制到独立工作区后先比对受理时的 `sha256:` 摘要。摘要不一致时不会启动测试。pytest 正常退出后还要核对必跑节点，任何漏跑均触发 `missing_coverage`。详见[订单测试与平台的接口约定](orderproof.md)。

统一接口：

```text
run(execution_spec, workspace) -> RunnerOutcome
```

Registry 只允许固定 `suite_id`、runner 类型、argv 模板、参数取值、超时和 gate policy。API 不接受原始命令。Worker 从 Run 快照读取源目录，把可信源复制到 `/runtime/workspaces/<run>/<attempt>`，再执行参数数组和 `shell=False`。

pytest/Locust 子进程获得最小环境；stdout/stderr 并发排空且有大小上限；heartbeat 受控；整体使用硬超时。POSIX 使用进程组、Windows 使用 Job Object 处理后代进程。结果文件先复制到 Runner 管理的 staging，再解析，避免套件在解析前替换链接或文件。

WorkflowRunner 读取仓库中预注册的可信 YAML，在同一 Attempt 内顺序执行 HTTP 步骤。它可以从 `request`、`parameters`、受控 `env` 和前序响应捕获值中渲染请求，并支持状态码、JSON 子集和 JSON Schema 断言；清理步骤在主流程失败后仍会按已捕获变量尽力执行。客户端仍不能提交 URL、命令或工作流正文。

AgentEvalRunner 读取预注册评测集并调用结构化 Agent HTTP 接口。单轮样例继续发送 `prompt`；多轮样例逐轮发送完整 user/assistant `messages` 历史。它以规则测试预言检查 decision、回答片段、工具 allowlist/required set、工具调用次数、工具参数的 Draft 2020-12 JSON Schema、scope expansion、单轮与会话 Token 上限，并校验跨轮工具调用顺序。参数失败信息只记录工具、调用序号、字段路径和校验关键字，不复制实际值。样例可在同一 Run 中独立采样 1 至 10 次，每次从空历史开始；采样通过率衡量正确性，decision 序列与工具轨迹的众数占比衡量行为一致性，回答措辞不参与一致性比较。每个配置样例仍生成一个 CaseResult，逐采样、逐轮证据进入脱敏报告，同时记录用例/采样通过率、行为一致率、工具违规率、P95 延迟、Token 总量和执行轮数。单份定义最多安排 500 次 HTTP turn。当前本地靶场是确定性 Agent 模拟器，不是语言模型。

`restful-booker-api` 是一个可选的外部套件，请求参数固定为 `parameters: {}`。它运行针对公开 Restful Booker 部署的测试，被测后端不在本仓库。由于这是公开外部服务，网络可用性不是平台自身的可重复条件，因此不进入必跑 CI。QualityFlow 保存 JUnit/stdout/stderr；QualityFlow 不归档 Allure，独立原项目保留 Allure。

`/app` 在镜像中为 root 所有且对 UID 10001 只读；Attempt workspace、staging 和 Artifact root 相互分离。Worker 的 workspace/staging 是分别限额的 tmpfs，正常执行由 `finally` 清理，容器遭强制终止后则由 tmpfs 的重启语义清空；需要保留的 Artifact 单独写入 named volume。

这些措施隔离可信套件的正常副作用，**不是恶意代码安全沙箱**：同一容器内的恶意代码仍可能访问进程可见的网络和资源。

## 8. 结果、门禁与终态

PytestRunner 生成并解析 JUnit XML；LocustRunner 解析聚合 CSV；WorkflowRunner 将每个 HTTP 步骤转换为 CaseResult；AgentEvalRunner 将每个评测样例转换为 CaseResult 和通用 Metric。RunnerOutcome 包含 Attempt 状态、退出码、时间、case/metric、gate、Artifact 源和失败分类。

主要终态：

| Run | Outcome | 含义 |
| --- | --- | --- |
| `completed/passed` | 可信执行完成且 gate 通过 | CI 退出 0 |
| `completed/failed` | 断言或质量 gate 失败 | 有可信质量结论，CI 非零 |
| `timed_out/unknown` | 超过执行预算 | 无通过/失败质量结论，CI 非零 |
| `infra_failed/unknown` | Runner、结果、Artifact 或 Worker lease 失败 | 平台未得到可信质量结论，CI 非零 |

功能门禁使用通过率和最大失败数；性能门禁使用最少请求数、最大错误率和 P95。`demo-load / degraded` 的 HTTP 请求本身成功，但 P95 超阈值，因此是 `completed/failed`，不是基础设施错误。

case、metric、gate、Artifact 元数据、Attempt、Run 和 `run.finished` 在同一终态事务中持久化。受约束失败时全部回滚。

## 9. Artifact 数据流

Runner 只返回 staging 中已验证的普通文件。FileArtifactStore：

1. 验证源属于 Runner staging，拒绝 symlink/reparse point 和越界；
2. 以文件描述符重新确认打开对象；
3. 流式计算 SHA-256 和大小，执行单 Artifact 文件 50 MiB 上限；
4. 写入服务拥有目录中的临时文件并原子替换；
5. 返回内部 URI 和安全元数据供数据库登记。

公开 API 只返回安全元数据：Artifact/Attempt ID、类型、checksum、size、MIME、created_at。文件读取接口会先按 Run 和 Artifact ID 校验数据库归属，再解析平台生成的不透明 URI；它不接受客户端路径，也不返回内部 URI/路径。V1 的单 Run 总量限制与垃圾回收尚未实现。

## 10. 公开接口

- `POST /api/v1/runs` 接受套件 ID、白名单参数和按套件 Schema 校验的可选请求体。必须有 `Idempotency-Key`。受理或同参重放返回 202，有效异参冲突返回 409。
- `GET /api/v1/runs/{run_id}/cases` 返回逐用例状态，可与 JUnit 做双向比对。
- `GET /api/v1/runs/{run_id}`：Run/Attempt、case summary、metrics、gates、Artifact 元数据。
- `GET /api/v1/runs/{run_id}/events`：白名单化状态事件字段。
- `GET /api/v1/runs/{run_id}/artifacts`：路径无关的 Artifact 元数据。
- `GET /api/v1/runs/{run_id}/artifacts/{artifact_id}/content`：校验归属后在线查看或下载 Artifact。
- `GET /health/live`、`GET /health/ready`：存活和依赖就绪。

公开 wire 值为小写；数据库内部状态仍由显式枚举和 CHECK constraint 保护。

## 11. 日志和诊断

V1 使用 Compose/进程文本日志，不声称统一 JSON 结构化日志。Runner stdout/stderr 按 Attempt 归档；Outbox 发布失败日志包含 event/run UUID 和尝试次数，但不包含 broker 异常文本或 URL。数据库时间戳、RunEvent、Outbox publish attempts、lease 时间和健康状态共同提供定位线索。

推荐顺序：API Run/Events -> Compose role health/logs -> case/metric/gate -> Artifact 元数据。CI 只保留 allowlist 文件，上传前扫描扩展名、大小、链接、认证头、凭据式 URL 和 canary。

## 12. 当前边界

- 单主机 Compose、单 Worker concurrency；无高可用/灾备。
- 无认证/RBAC、多租户、通用 retry/cancel 和调度；仅支持显式套件的首次 `worker_lost` 自动重试一次。
- Redis 无 HA，且不是权威状态源。
- Locust 仅单用户、本地确定性靶场；无多节点压测。
- Workflow 仅支持可信 YAML 的顺序 HTTP 步骤、捕获、断言与清理；无分支、循环、并行或可视化编排。
- Agent Eval Runner 负责结构化规则和确定性靶场。独立的[本地模型实验](agent-lab.md)用真实小模型选择动作，在临时 SQLite 中执行工具并复述结果。CI 离线重放这条路径，显式的新候选按单独门禁验收。当前未实现语义裁判、RAG 指标或统计置信区间。
- Artifact 仅本地 named volume；无删除、对象存储和 GC。
- Python 依赖有版本范围，容器标签未按 digest 锁定；不是 bit-for-bit reproducible。
- GitHub Actions 的结论以触发记录里的提交为准。[OrderProof](orderproof.md) 独立验证串行、双进程、PostgreSQL 与故障实验，平台 E2E 通过 Worker 再跑核心子集。
- 无 Kubernetes 或生产部署证据。

这些限制是刻意控制的学生项目范围，而不是隐藏的生产承诺。
