# WO06 · 阻塞同步、公平调度、并发推理与进程树预算

2026-12-24，Windows / Python 3.10.3。沿用 WO05 依赖。父进程现在可以等待慢子进程或邮件，等待期间不再发起推理。只有发出等待请求的那一步消耗模型步数和 Token。

## 离线复现

在项目根目录用 PowerShell 启动 Shell 或 Web。两个示例各用独立数据库，每个数据库同时只运行一个内核。

```powershell
.\.venv\Scripts\python.exe -m mini_agent_os.shell --mock --team --max-concurrent-llm 2 --db sync.db
.\.venv\Scripts\python.exe -m mini_agent_os.web --mock --team --max-concurrent-llm 2 --db sync-web.db --port 8000
```

1. **协作**：Shell 输入 `submit "collect reports"`，按实际 PID 用 `logs 1 --tail 50` 查看 `WAIT`、`WAKE`、`IPC_READ` 和 `EXIT`。条件已满足时直接返回，不会出现对应的 WAIT。用 `show 1` 核对两份结果。Web 可在 [本机控制台](http://127.0.0.1:8000/) 点击 **Submit Task**，选中父进程查看明细。
2. **暂停与恢复**：另提交一个任务，执行 `pause PID`，待显示 PAUSED 后退出并以相同参数重启。用 `ps` 确认仍暂停，执行 `resume PID`。暂停单个 PID 不会暂停其子进程。Web 对应 **Pause**、**Resume**。
3. **递归强杀**：在进程已派生且子树仍有活跃成员时执行 `kill-tree PID`，或在检视器中确认 **Kill tree**。核对受影响的 PID、`USER_KILLED_TREE` 和各自的 KILLED 事件。已结束的成员保留原结果。
4. **预算熔断**：输入 `submit "quota" --budget 500`。该脚本每次推理模拟消耗 100 Token，整树正常完成需 1100。查看同树活跃任务的 `QUOTA_EXCEEDED`，再提交一个默认预算任务确认其他树可正常运行。

## 同步和恢复语义

Shell、Web 和真实模型示例显式调用 `register_sync(gateway)`。三项调用均为 L0，手动构造 Kernel 时可按需注册。

| 调用 | 完成条件 |
| --- | --- |
| `sys_wait_child(child_pid=None, timeout_sec=60)` | 指定的直接子进程已退出时立即返回 PID、状态、结果和错误；非直属 PID 返回 `NOT_DIRECT_CHILD`。省略 PID 时，若没有活跃子进程则立即返回汇总列表，否则等待调用时活跃的任一直接子进程退出。持久化该集合，防止重启后被旧退出记录误唤醒。 |
| `sys_wait_msg(timeout_sec=30)` | 有邮件时一次读取最早的至多 50 条并标记已读，无邮件时阻塞，投递后直接将邮件写入接收方观测。 |
| `sys_sleep(seconds=5)` | 接受大于 0、至多 300 秒的时长，睡眠到期后返回成功。 |

条件检查和挂起在同一个写事务内完成；发信或子进程退出时，在其事务内完成匹配、观测和唤醒，提交后才通知调度器及订阅者。子进程异常终止时，父进程还会收到 `CHILD_EXITED_ABNORMALLY` 事件。

`wait_until` 保存 UTC Unix 秒数。内核按最近截止时间唤醒，即使推理槽位全满也能将到期进程移回 READY。重启时先判断截止时间，再检查未到期的条件。到期记录 `WAIT_TIMEOUT`；睡眠为正常结束，等信或等子进程则返回超时错误。迟到的邮件保留未读。

READY 或阻塞中的进程可立即暂停。暂停中断等待并写入 `WAIT_INTERRUPTED`，恢复后从 READY 继续。推理或 I/O 期间的暂停请求持久化为 `pause_requested`，当前步完成后生效；若当前步需要人工处理，先保留审批或提问，处理后再暂停。终态优先。递归强杀在事务中标记整棵子树，再取消在途任务并等待清理。

## 调度和数据兼容

- `SchedulerConfig` 默认每 5 秒将等待进程的有效优先级数值降低 1，最低为 0；同级优先调度最早进入 READY 的任务。可用 `aging_interval_sec`、`aging_step`、`min_effective_priority` 调整，步长为 0 时关闭老化。
- `max_concurrent_llm` 默认为 1。信号量限制并发，派发与结算串行，模型调用在锁外执行。同一 PID 同时最多一个在途推理。
- 默认 `shared_tree_budget=True`、`cascade_on_quota=True`。SQLite 单写锁和事务保护结算，根预算减去同一 `root_pid` 的累计用量即树剩余额度。结束子进程不会返还已消耗额度。关闭级联后其他成员仍须通过下次推理前的预算检查；关闭共享则仅检查单进程上限。
- 这是步间记账：已发出的并发推理可以超额，返回时按真实用量入账，触顶后不执行返回的工具指令。测试中根预算 70，派生消耗 10，两个在途请求各消耗 64，最终记录 138，两个 PID 都被熔断。
- 旧六态表的 CHECK 约束无法直接用 ADD COLUMN 扩展，首次升级在事务中重建该表，保留 PID、自增序列、索引和触发器。检查缺列后用 ALTER TABLE 补字段，按父子关系回填根 PID 并检查外键。用 WO05 演示库的只读备份验证，3 个进程、22 条上下文消息、4 页记忆、2 封邮件、79 条事件的原始字段全部一致。

## 接口和验收结果

`POST /api/processes/{pid}/{action}` 新增 `pause`、`resume`、`kill-tree`，最后一项返回 `killed_pids`。未知 PID 返回 404，非法状态返回 409。`GET /api/system` 提供并发槽位和共享预算开关；进程详情提供树预算、树用量、等待目标与截止时间。

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests/test_wo06_sync.py
.\.venv\Scripts\python.exe -m pytest -q --tb=short
```

- 全量 **164 passed**，27.90 秒。原有 141 项零修改，[新增 23 项](../tests/test_wo06_sync.py)。一条已有的 FastAPI / OpenTelemetry 弃用警告。
- 慢子进程实验：A 在第 2 步发信，B 在第 7 步发信。父进程先等 A 退出，再读取已有邮件、等待 B 的来信，最终输出 `A+B`，共 6 步、60 模拟 Token、0 未读。老化测试中，优先级 10 的旧任务在连续 10 个优先级 0 的新任务之后获得执行。
- 本机单次计时：内存 SQLite、两个独立单步 Mock 进程、每次延迟 0.1 秒，单槽 237.8 ms，双槽 121.6 ms，约 1.96 倍。自动测试另用每进程两步验证并发峰值、同 PID 不重入及总耗时。未调用真实模型，计时仅代表该模拟负载。
- 浏览器双槽实测：运行中暂停父进程，在第 1 步结束时停入 PAUSED；恢复后收齐 `north complete, south complete`，父进程 7 步，整树 1100/5000 Token，3 页记忆、0 未读。全部结束后检视器隐藏递归强杀按钮。
