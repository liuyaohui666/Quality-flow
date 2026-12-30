# 消息已发布，为什么任务还在排队？

Dispatcher 调用 Celery 发布消息，调用成功返回后把时间写入 PostgreSQL 的 `outbox_events.published_at`。此时 Worker 可能还没领取任务。如果消息丢失，Dispatcher 已经看不到待发记录，而 Worker 尚未创建 Attempt，也就没有可供检查的租约。过去，这条 Run 会一直停在 `queued`。

现在，Reconciler 每轮先处理过期租约，再检查已发布却迟迟无人领取的 Run。**每次获准入队最多补发一次。** 只有 Worker 成功领取才会创建 Attempt。

## 从什么时候开始计时

Compose 的 `reconciler` 服务读取 `QUALITY_FLOW_QUEUE_TIMEOUT_SECONDS`。默认值为 `300`，单位为秒。可在项目的 `.env` 中设置正整数，再运行 `docker compose up -d reconciler` 使配置生效。取值应覆盖高峰期的正常排队时间。队列积压和消息丢失都可能表现为无人领取，阈值太短会让仍在等待的任务提前失败。

| 数据库中的状态 | Reconciler 的动作 |
| --- | --- |
| 还有待发布的 Outbox 记录 | 由 Dispatcher 继续发布。即使已经等待很久，也不重复创建待发记录 |
| 最近一次发布后未满 300 秒 | 等待 Worker 领取 |
| 达到 300 秒，Run 仍为 `queued` | 同一事务写入 `run.queue_redelivery_scheduled` 和一条新的待发记录，保留原发布记录 |
| 补发成功记录写入后又满 300 秒，仍无人领取 | 写入 `run.queue_expired` 和结束时间，将 Run 置为 `infra_failed / unknown` |
| 已领取或已结束 | 排队检查跳过。运行中的任务由租约机制负责 |

例如，上午 10 点首次发布，10 点 05 分安排补发，Dispatcher 到 10 点 08 分才发布成功。第二次等待从 10 点 08 分开始，最早在 10 点 13 分的检查中结束任务。实际处理时间还受轮询间隔、批量大小和行锁影响。服务暂停、Redis 持续不可用或发布持续失败时，等待时间没有固定上限。

## 补发会重复执行业务吗

Worker 领取与 Reconciler 检查使用同一条 Run 的行锁。Reconciler 跳过已锁定的行，获得锁后重新读取发布记录。每条补发记录都用 `source_event_id` 指向本轮入队的原始 Outbox 记录。两个 Reconciler 同时扫描时，只有一个能为它安排补发。事务回滚时，事件和补发记录一起撤销。

Redis 中仍可能出现重复消息。原消息和补发消息携带相同的 `run_id`，各自有独立的 `event_id`。两条消息同时到达时，只有先领取成功的 Worker 能将 Run 从 `queued` 改为 `running`。终态拒绝迟到的领取请求。排队超时不会伪造执行记录、测试结果或报告。

任务一旦执行过，只有套件快照明确允许 `worker_lost`、第一次 Attempt 租约过期并已标记 `abandoned` 时，系统才会安排第二次执行。对应的 `run.retry_scheduled` 有独立的一次补发机会。旧租约不能提交结果。数据库无法撤销外部接口已经产生的副作用，创建订单等非幂等操作应保留默认的单次执行策略。

## 怎样定位问题

1. 查看 `GET /api/v1/runs/{run_id}/events`。看到 `run.queue_redelivery_scheduled` 表示已经安排补发。看到 `run.queue_expired` 表示这次排队已经结束。若首次领取前就过期，Attempt 列表为空。
2. 查对应 Run 的 Outbox。若 `published_at` 为空，检查 Dispatcher、Redis 和 `publish_attempts`。若已发布，检查 Worker 是否在消费同一队列、是否积压，以及 Reconciler 的健康状态和各服务的时钟。
3. PostgreSQL 的 `run_events.payload` 保留最近一次发布时间、超时秒数和下一次 Attempt 编号。通常原因是 `worker_claim_timeout`。若出现 `invalid_queue_history`，说明执行历史或入队记录不支持再次投递。排查是否有人手工改过状态。保留未结束 Run 的 Outbox 记录，避免丢掉补发依据。

## 本地复现

安装项目开发依赖，确保 `initdb`、`pg_ctl`、`createdb` 和 `redis-server` 可用。在项目根目录执行以下命令。

```console
python -m scripts.verify_local_stack --stage integration --out reports/queue-recovery
```

脚本会启动临时 PostgreSQL 和 Redis。集成测试会清空测试表，请勿直接连接已有业务库运行。`tests/integration/test_queued_recovery.py` 会从独立 Redis 队列取走已发布的消息，推进测试时钟触发补发，再把两条消息并发交给 Celery 任务入口。测试通过替身统计套件调用次数，不会调用真实业务接口。
