# MiniAgentOS 设计与验收记录

从 WO04 开始，按工单追加主要变更、复现方法、实际结果与适用边界。早期记录保留在 [WO02 验收文档](WO02_ACCEPTANCE.md)。

## WO04 · 进程树、IPC 邮箱和上下文换页

2026-12-24 在 Windows、Python 3.10.3 上完成离线验收。沿用原有依赖和 SQLite 表。首次打开旧数据库时，存储层补算 `token_est = 0` 的历史消息，并建立直接子进程与活跃消息索引。

### 复现双子进程演示

在项目根目录运行以下 PowerShell 命令。建议首次演示用独立的新数据库，重启时保持相同的数据库和驱动选项。

```powershell
.\.venv\Scripts\python.exe -m mini_agent_os.shell --mock --team --db team.db --workspace workspaces/team
```

在 `agent-os>` 输入 `submit "team demo"`。用 `top` 观察进程树，按 Ctrl+C 返回提示符。等父进程结束后逐条查询。示例使用新数据库中的 PID，已有数据库请以 `ps` 为准。

| 命令 | 本次观察结果 |
| --- | --- |
| `ps` | PID 1 的 PPID 为 `-`，PID 2 和 3 的 PPID 都是 1，三个进程均为 `TERMINATED` |
| `show 1` | 父进程完成 7 步，消耗 700 个模拟 Token，结果为 `north complete, south complete`，`memory_pages=4`，`unread_ipc=0` |
| `logs 1 --tail 70` | 两次 `SPAWN`，四次 `MEMORY_PAGE_OUT`，一次 `MEMORY_PAGE_IN` 命中 1 页，`IPC_READ` 收到 2 条消息 |
| `logs 2`、`logs 3` | 两个子进程各执行发送和退出两步。各自预算为 4900、4800 个模拟 Token |

`--mock --team` 运行固定的双子进程脚本，使用 200 Token 的换页阈值。最终结果取自实际收到的邮件。输入的任务名、上下文长度和历史数据可能影响换页次数与检索命中数。单独使用 `--mock` 仍运行 WO03 人工审批脚本。

### 内核与工具接口

Shell 与 `demo_live.py` 已注册这五个调用。嵌入式使用仍可通过 `Kernel(storage, driver)` 启动基础内核。要在自定义入口启用新工具，显式注册到同一个网关。

```python
from mini_agent_os.config import IPCConfig, KernelConfig, MemoryConfig
from mini_agent_os.kernel.core import Kernel
from mini_agent_os.kernel.syscall import SyscallGateway
from mini_agent_os.syscalls.ipc import register_ipc
from mini_agent_os.syscalls.memory import register_memory

gateway = SyscallGateway()
register_ipc(gateway)
register_memory(gateway)
config = KernelConfig(
    ipc=IPCConfig(max_spawn_depth=2, max_children_per_parent=5),
    memory=MemoryConfig(page_out_threshold_tokens=3000, keep_recent_messages=4),
)
kernel = Kernel(storage, driver, config, gateway=gateway)
```

| 调用 | 权限与返回内容 |
| --- | --- |
| `sys_spawn(goal, priority?, token_budget?, max_steps?)` | L1。创建直接子进程，返回 `child_pid` 和初始状态 `READY`。子进程从系统上下文取得自己的 PID 和 `parent_pid` |
| `sys_list_children()` | L0。返回 `children`，包含直接子进程的 PID、状态、步数、用量、结果和错误原因 |
| `sys_send_msg(to_pid, payload)` | L1。向其他已存在的 PID 投递 UTF-8 文本，最多 8192 字节。成功返回 `message_id` |
| `sys_read_msg(limit=10)` | L0。按投递顺序返回调用方未读的 `messages`，最多 50 条，保留已读记录 |
| `sys_recall_memory(query?, page_id?, limit=3)` | L0。返回调用方的 `pages`，包括页号、摘要与原文前 4000 字符。两个条件同时传入时页号优先 |

根进程深度为 0。默认允许子进程和孙进程，每个父进程累计最多派生 5 个直接子进程，已退出的子进程仍占名额。未指定优先级时继承父进程优先级。未指定预算时依次使用 `default_child_budget` 和内核默认预算。每个子进程的预算上限取请求值与父进程本步扣费后余额的较小值，余额下界为 1。各子进程单独记账，兄弟进程共享的总预算池尚未实现。

内核在 `WAITING_IO` 后执行数据库调用。派生、发信或读信与调用方观测、状态和事件一同提交。提交成功后才发布事件并调度新 PID。外部文件和 Python 子进程仍沿用 WO02 的中断恢复语义。

### 换页规则与隔离

- 消息写入时按 UTF-8 字节数整除 3 估算，最少为 1。该数值用于判断换页，模型预算仍按驱动报告的实际或估算用量计费。
- 每次推理前检查活跃消息。超过阈值后先排除最近 N 条，若仍有至少两条候选消息，则归档最早的一半，奇数向下取整。每步最多换出一页。阈值不保证整个模型请求长度低于该值，系统提示、页指针和近期消息仍会占用上下文。
- 默认摘要器截取角色、调用名和正文片段，可通过 `Kernel(..., summarizer=...)` 替换。页原文、FTS5 索引、消息标记和事件原子提交。推理时按系统提示、本人所有摘要指针、本人活跃消息的顺序组装。指针不写回消息表。
- 召回时按 PID 过滤，参数不能覆盖调用者身份。关键词拆为带引号的字词并使用 AND 匹配。纯标点返回空列表。单个中文关键词未命中时，在当前 PID 的页内尝试子串匹配。召回通过观测返回，原消息继续保持归档状态。

### 自动化验收

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

全量 **132 passed**，用时 16.22 秒。原有 112 项未修改，[WO04 新增 20 项](../tests/test_wo04.py)。

| 检查 | 验收结果 |
| --- | --- |
| 派生与协作 | 跨重启读取两份真实投递的结果，第二次读取为空，已读邮件仍保留。并发读取按顺序分批领取 |
| 资源限制和权限 | 深度、累计子进程数、预算、L1 审批与拒绝、非法收件人、UTF-8 大小和参数校验均通过 |
| 事务回滚 | 模拟事件写入失败，验证派生无残留 PID、邮件仍未读、归档与索引不会半写入 |
| 记忆与隔离 | 验证上下文缩短、指针顺序、阈值边界、近期消息保留、替换摘要器、FTS5 特殊字符、中文召回及跨 PID 查询隔离 |

此次使用离线驱动和本地 SQLite 完成验收。未对 DeepSeek 或本地 Qwen 执行此次新增工具的实机联调。

<a id="wo05"></a>

## WO05 · Web 观测控制台

2026-12-24 在 Windows 和 Python 3.10.3 上验收。Shell 与 Web 使用 `mini_agent_os/runtime.py` 构造同一套驱动、权限网关、文件工具、Python 子进程、IPC 和记忆工具。内核和 WO01–04 测试文件未修改。运行依赖新增 FastAPI、Uvicorn，测试依赖增加 HTTPX。

### 启动和演示

从项目目录执行 `.\.venv\Scripts\python.exe -m pip install -e ".[test]"` 更新依赖。以下三种模式任选其一。默认地址为 [本机控制台](http://127.0.0.1:8000/)，可用 `--host` 和 `--port` 调整。前端使用本地 HTML、CSS、JavaScript 和 SVG，离线演示无需构建和 API Key。

```powershell
# 审批、人工问答和重启恢复
.\.venv\Scripts\python.exe -m mini_agent_os.web --mock --db demo.db --workspace workspaces/demo --port 8000

# 双子进程、邮箱和换页
.\.venv\Scripts\python.exe -m mini_agent_os.web --mock --team --db team.db --workspace workspaces/team --port 8000

# 使用本地 .env 配置的真实模型
.\.venv\Scripts\python.exe -m mini_agent_os.web --env-file .env --db live.db --workspace workspaces/live --port 8000
```

1. **人工介入**。点击 **Submit Task**，输入目标和预算。选中 `WAITING_HUMAN` 行，核对 `sys_exec_py` 源码，点击 **Approve & Run**，或填写理由后点击 **Reject**。看到问题后输入答案，点击 **Send Reply**。检查最终结果和事件时间线。
2. **重启恢复**。任务等待审批时，用 Ctrl+C 停止服务。以相同的模式、数据库与工作目录重启，浏览器自动重连。选中原 PID，核对仍待审批的请求。每个数据库同时只能由一个内核实例使用，切换到 Shell 前先停止 Web 服务。
3. **协作和换页**。在 `--mock --team` 下提交任务。通过 PPID 和 Children 徽章双向跳转。查看父进程的 `memory_pages`、`unread_ipc` 和 `SPAWN`、`IPC_READ`、`MEMORY_PAGE_OUT`、`MEMORY_PAGE_IN` 事件。
4. **强杀**。选中未结束进程，点击行内 **Kill** 并核对 PID 和目标。确认后检查 `KILLED`、`USER_KILLED` 及累计数。已结束的进程不再提供强杀按钮。

### 控制与观测接口

| 路径 | 行为 |
| --- | --- |
| `GET /api/system` | 模式、数据库路径、工作目录、各状态数量、累计 Token 与调度器运行状态 |
| `GET /api/processes` | 返回 ACB 列表，支持 `active_only=true`，挂起请求解析为 JSON |
| `POST /api/processes` | 提交目标、优先级、Token 预算与最大步数，成功返回 201 |
| `GET /api/processes/{pid}` | 返回 ACB、直接子进程、最近 50 条持久化事件、页数和未读数 |
| `POST /api/processes/{pid}/{action}` | `approve` 异步放行，`reject` 接受 reason，`reply` 接受 text，`kill` 终止进程。未知 PID 返回 404，非法状态返回 409 |
| `GET /api/events/stream` | 每个连接独立订阅，队列上限 200，满时丢弃最早事件，空闲 15 秒发送保活注释，断开后注销 |

浏览器在人工介入时携带所审查记录的更新时间。其他标签页已经处理过该请求时，旧页面得到 409 并刷新。实时条保留连接期间最近 30 条跨 PID 事件，重连时刷新系统和进程快照。要核对断线期间的记录，请查看单个 PID 的持久化时间线。

控制面面向本机使用，无远程用户认证。批准执行的 Python 脚本仍具有当前操作系统用户的权限。真实模型配置只在后端读取。

### 验收结果

- `.\.venv\Scripts\python.exe -m pytest -q` 全量 **141 passed**，用时 21.58 秒。原有 132 项与 [9 项 Web 测试](../tests/test_wo05_web.py) 全部通过。FastAPI 导入 OpenTelemetry 时产生一条弃用警告。
- 本地 HTTP 实测两个并发 SSE 客户端接收同一轮事件，逐一断开后订阅数量回到零。慢客户端测试验证仅保留最新 200 条。审批和拒绝测试均先关闭再重建同一数据库上的 Web 应用。
- 浏览器实测批准内置打印脚本、提交中文回复、查看正常结束结果。双子进程演示汇总得到 `north complete, south complete`，父进程有 4 个记忆页、0 条未读消息。父子跳转和事件流 30 条上限验证通过。检查了 1366×768 投影布局。
- `pip check` 通过，构建的 wheel 包含五个静态文件。真实模型入口使用离线占位配置验证了注册与配置隔离，本轮未调用 DeepSeek 或 Qwen。

<a id="wo06"></a>

## WO06 · 阻塞同步、公平调度、并发推理与进程树预算

2026-12-24，Windows / Python 3.10.3。沿用 WO05 依赖。父进程现在可以等待慢子进程或邮件，等待期间不再发起推理。只有发出等待请求的那一步消耗模型步数和 Token。

### 离线复现

在项目根目录用 PowerShell 启动 Shell 或 Web。两个示例各用独立数据库，每个数据库同时只运行一个内核。

```powershell
.\.venv\Scripts\python.exe -m mini_agent_os.shell --mock --team --max-concurrent-llm 2 --db sync.db
.\.venv\Scripts\python.exe -m mini_agent_os.web --mock --team --max-concurrent-llm 2 --db sync-web.db --port 8000
```

1. **协作**：Shell 输入 `submit "collect reports"`，按实际 PID 用 `logs 1 --tail 50` 查看 `WAIT`、`WAKE`、`IPC_READ` 和 `EXIT`。条件已满足时直接返回，不会出现对应的 WAIT。用 `show 1` 核对两份结果。Web 可在 [本机控制台](http://127.0.0.1:8000/) 点击 **Submit Task**，选中父进程查看明细。
2. **暂停与恢复**：另提交一个任务，执行 `pause PID`，待显示 PAUSED 后退出并以相同参数重启。用 `ps` 确认仍暂停，执行 `resume PID`。暂停单个 PID 不会暂停其子进程。Web 对应 **Pause**、**Resume**。
3. **递归强杀**：在进程已派生且子树仍有活跃成员时执行 `kill-tree PID`，或在检视器中确认 **Kill tree**。核对受影响的 PID、`USER_KILLED_TREE` 和各自的 KILLED 事件。已结束的成员保留原结果。
4. **预算熔断**：输入 `submit "quota" --budget 500`。该脚本每次推理模拟消耗 100 Token，整树正常完成需 1100。查看同树活跃任务的 `QUOTA_EXCEEDED`，再提交一个默认预算任务确认其他树可正常运行。

### 同步和恢复语义

Shell、Web 和真实模型示例显式调用 `register_sync(gateway)`。三项调用均为 L0，手动构造 Kernel 时可按需注册。

| 调用 | 完成条件 |
| --- | --- |
| `sys_wait_child(child_pid=None, timeout_sec=60)` | 指定的直接子进程已退出时立即返回 PID、状态、结果和错误；非直属 PID 返回 `NOT_DIRECT_CHILD`。省略 PID 时，若没有活跃子进程则立即返回汇总列表，否则等待调用时活跃的任一直接子进程退出。持久化该集合，防止重启后被旧退出记录误唤醒。 |
| `sys_wait_msg(timeout_sec=30)` | 有邮件时一次读取最早的至多 50 条并标记已读，无邮件时阻塞，投递后直接将邮件写入接收方观测。 |
| `sys_sleep(seconds=5)` | 接受大于 0、至多 300 秒的时长，睡眠到期后返回成功。 |

条件检查和挂起在同一个写事务内完成；发信或子进程退出时，在其事务内完成匹配、观测和唤醒，提交后才通知调度器及订阅者。子进程异常终止时，父进程还会收到 `CHILD_EXITED_ABNORMALLY` 事件。

`wait_until` 保存 UTC Unix 秒数。内核按最近截止时间唤醒，即使推理槽位全满也能将到期进程移回 READY。重启时先判断截止时间，再检查未到期的条件。到期记录 `WAIT_TIMEOUT`；睡眠为正常结束，等信或等子进程则返回超时错误。迟到的邮件保留未读。

READY 或阻塞中的进程可立即暂停。暂停中断等待并写入 `WAIT_INTERRUPTED`，恢复后从 READY 继续。推理或 I/O 期间的暂停请求持久化为 `pause_requested`，当前步完成后生效；若当前步需要人工处理，先保留审批或提问，处理后再暂停。终态优先。递归强杀在事务中标记整棵子树，再取消在途任务并等待清理。

### 调度和数据兼容

- `SchedulerConfig` 默认每 5 秒将等待进程的有效优先级数值降低 1，最低为 0；同级优先调度最早进入 READY 的任务。可用 `aging_interval_sec`、`aging_step`、`min_effective_priority` 调整，步长为 0 时关闭老化。
- `max_concurrent_llm` 默认为 1。信号量限制并发，派发与结算串行，模型调用在锁外执行。同一 PID 同时最多一个在途推理。
- 默认 `shared_tree_budget=True`、`cascade_on_quota=True`。SQLite 单写锁和事务保护结算，根预算减去同一 `root_pid` 的累计用量即树剩余额度。结束子进程不会返还已消耗额度。关闭级联后其他成员仍须通过下次推理前的预算检查；关闭共享则仅检查单进程上限。
- 这是步间记账：已发出的并发推理可以超额，返回时按真实用量入账，触顶后不执行返回的工具指令。测试中根预算 70，派生消耗 10，两个在途请求各消耗 64，最终记录 138，两个 PID 都被熔断。
- 旧六态表的 CHECK 约束无法直接用 ADD COLUMN 扩展，首次升级在事务中重建该表，保留 PID、自增序列、索引和触发器。检查缺列后用 ALTER TABLE 补字段，按父子关系回填根 PID 并检查外键。用 WO05 演示库的只读备份验证，3 个进程、22 条上下文消息、4 页记忆、2 封邮件、79 条事件的原始字段全部一致。

### 接口和验收结果

`POST /api/processes/{pid}/{action}` 新增 `pause`、`resume`、`kill-tree`，最后一项返回 `killed_pids`。未知 PID 返回 404，非法状态返回 409。`GET /api/system` 提供并发槽位和共享预算开关；进程详情提供树预算、树用量、等待目标与截止时间。

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests/test_wo06_sync.py
.\.venv\Scripts\python.exe -m pytest -q --tb=short
```

- 全量 **164 passed**，27.90 秒。原有 141 项零修改，[新增 23 项](../tests/test_wo06_sync.py)。一条已有的 FastAPI / OpenTelemetry 弃用警告。
- 慢子进程实验：A 在第 2 步发信，B 在第 7 步发信。父进程先等 A 退出，再读取已有邮件、等待 B 的来信，最终输出 `A+B`，共 6 步、60 模拟 Token、0 未读。老化测试中，优先级 10 的旧任务在连续 10 个优先级 0 的新任务之后获得执行。
- 本机单次计时：内存 SQLite、两个独立单步 Mock 进程、每次延迟 0.1 秒，单槽 237.8 ms，双槽 121.6 ms，约 1.96 倍。自动测试另用每进程两步验证并发峰值、同 PID 不重入及总耗时。未调用真实模型，计时仅代表该模拟负载。
- 浏览器双槽实测：运行中暂停父进程，在第 1 步结束时停入 PAUSED；恢复后收齐 `north complete, south complete`，父进程 7 步，整树 1100/5000 Token，3 页记忆、0 未读。全部结束后检视器隐藏递归强杀按钮。

<a id="wo07"></a>

## WO07 · 工作区开发工具、自省与跨进程文件交付

2026-12-24，Windows / Python 3.10.3。新增 11 个系统调用，Shell、Web、真实模型示例共用 [工具注册入口](../mini_agent_os/syscalls/registry.py)。没有新增依赖。此次验收只使用本地 Mock，不读取真实模型 Key，不调用外部模型。

### 复现

在项目根目录运行，测试使用临时工作区和独立数据库：

```powershell
# 父子进程交付、重启、第三方隔离
.\.venv\Scripts\python.exe -m pytest -q tests/test_wo07_tools.py -k child_delivery
# WO07 全部专项测试
.\.venv\Scripts\python.exe -m pytest -q tests/test_wo07_tools.py
# 全量回归
.\.venv\Scripts\python.exe -m pytest -q --tb=short
```

普通 `--mock` 和 `--mock --team` 沿用原脚本。下列步骤是 [交付测试](../tests/test_wo07_tools.py) 中的 Agent 调用流程，系统调用名不能直接当作 Shell 命令输入。

1. 父进程派生子进程并通过 `sys_wait_msg` 等待。子进程写入 `data/report.csv`，测试批准固定 Python 脚本生成含非 UTF-8 字节的二进制样本。
2. 子进程分别使用 `sys_share_file(path=..., target_pid=父PID)` 生成两个只读授权，再通过 `sys_send_msg` 发送实际返回的授权 ID。父进程收到邮件后挂起，关闭内核。
3. 用相同数据库和工作区重启。父进程列出收到的授权，用 `sys_read_shared_file` 预览 CSV，再用 `sys_import_shared_file` 将二进制文件复制到自己目录的 `results/image.bin`。第三方进程看不到这两项授权，即使知道 ID 也无法读取或导入。
4. 在保留数据库的实际任务中，可用 `show PID` 查看 `received_grants`，Web 检视器有授权时显示 **Received file grants**。用 `logs PID --tail 50` 查看授权方的 `FILE_SHARED` 和接收方的 `FILE_SHARE_READ`、`FILE_IMPORTED`。事件记录授权 ID 等元数据，不复制文件内容。

### 工具契约

| 调用 | 级别 | 行为与限制 |
| --- | --- | --- |
| `sys_mkdir` | L1 | 默认递归创建，目录已存在时成功，普通文件占位时返回 FILE_EXISTS。 |
| `sys_search_file` | L0 | 递归匹配文件和目录，支持 `src/**/*.py`。返回排序后的工作区相对路径 `paths` 和 `truncated`，默认 100 项，上限 200。 |
| `sys_grep` | L0 | 搜索文件或目录，默认区分大小写、按字面量匹配。可启用正则；非法表达式返回 INVALID_REGEX。跳过含 NUL 或超过 1 MiB 的文件，每行最多 300 字符，默认 50 条、上限 200。 |
| `sys_edit_file` | L1 | UTF-8 精确替换。未命中返回 MATCH_NOT_FOUND，多处命中返回 AMBIGUOUS_MATCH 和次数，显式启用 `replace_all` 才批量修改。 |
| `sys_apply_patch` | L1 | 单文件 Unified Diff，支持多段、零长度区间、CRLF 及末尾无换行标记。仅用 `path` 选择文件，补丁头不指定写入位置。校验行号、段长度、上下文和删除行后再替换。 |
| `sys_get_time` / `sys_get_process_info` | L0 | 读取可注入时钟的 UTC 时间；按调用者身份返回当前步已结算的 ACB、树预算、记忆页和未读邮件数量。 |
| `sys_share_file` | L1 | 只能将自己工作区中已存在的普通文件授权给另一个已存在的 PID，权限限定为 read。 |
| `sys_list_shared_files` / `sys_read_shared_file` | L0 | 只列出接收方自己的授权；按授权 ID 预览，默认最多 16 KiB，缺失和不属于本 PID 的授权统一拒绝。 |
| `sys_import_shared_file` | L1 | 原样复制最多 5 MiB，自动建父目录，默认拒绝覆盖。仅返回目标路径、字节数和授权等元数据。 |

### 数据与隔离边界

- 旧库增量创建 `file_grants` 和接收方索引。授权、调用者检查点和审计事件同事务提交。注入事件写入失败时，授权与观测一起回滚，订阅者不会收到成功通知。
- 授权绑定所有者的规范化相对路径，**不是内容快照**。同一路径更新后读取的是新内容，删除后读取失败。授权时及使用时都经过 FileSandbox，导入时另行检查接收方路径。递归遍历跳过链接和目录别名。重启时应保持数据库和工作区配对。
- 编辑、补丁和导入先写同目录临时文件再发布。编辑与补丁的输入输出文件默认上限为 1 MiB。文件系统操作与 SQLite 不能共同回滚，崩溃后仍按 `IO_INTERRUPTED` 核对现场。路径校验不替代操作系统级隔离，经批准的 Python 仍以宿主用户身份运行。
- 导入不会把文件字节写进模型上下文，发起系统调用和接收结果的模型推理仍计入预算。

### 验收结果

- 全量 **181 passed**，27.13 秒。WO01–06 原有 164 项零修改，WO07 新增 17 项。保留一条已有的 FastAPI / OpenTelemetry 弃用警告。
- 跨重启读取 CSV、导入 **1,280,000 字节**样本，逐字节一致。第三方 PID、越权路径、授权后外链替换、源文件删除、超限和默认禁止覆盖均通过验证。补丁后段不匹配时，原始 CRLF 文件逐字节不变。
- 使用 WO06 演示库只读备份升级：6 个进程、44 条消息、162 条事件、6 页记忆、4 封邮件全部逐行一致，新增授权表为空，外键检查通过。
- 另以本地 ASGI 客户端验证 Web 进程详情返回 1 条收到的授权，并核对 Shell 的 `show` 计数和 `logs` 事件。

<a id="wo08"></a>

## WO08 · 模型网络诊断、进程权限、Docker 与数据库排他锁

Windows / Python 3.10 离线验收。运行时直接声明原有的 HTTPX 依赖，沿用测试套件已使用的版本范围，无新增第三方包。

### DeepSeek 连通性

针对此前 Windows 代理端口可用但代理隧道握手失败的情况，在项目本地 `.env` 增加 `LLM_TRUST_ENV=false` 可让模型客户端直连。需要单独使用代理时，可设置 `LLM_PROXY_URL`，显式代理优先。终端环境变量优先于 `.env`。

```powershell
.\.venv\Scripts\python.exe -m mini_agent_os.web --env-file .env --strict-preflight --db sort-live.db --workspace "D:\001Myprojects\myds" --port 8770
```

启动前先停止该数据库的旧实例。Shell 和 Web 默认查询模型列表，最多等待 5 秒并打印结果。Web 在 `GET /api/system` 的 `connectivity` 和页面顶部展示本次探测结果。`--strict-preflight` 在探测失败时退出，`--no-preflight` 可跳过探测。Mock 模式跳过网络，探测本身也只查询模型列表。

重试由驱动管理，SDK 的自动重试保持关闭。`LLM_MAX_RETRIES` 默认 2，`LLM_RETRY_BASE_DELAY_SEC` 默认 0.5，`LLM_RETRY_MAX_DELAY_SEC` 默认 4。连接中断、超时、429 和 5xx 等瞬态故障可重试。认证失败、证书验证失败和普通 400 立即结束。每次等待前写入 `LLM_RETRY`，终止进程可立即取消退避。最终失败写入 `LLM_ERROR:<类别>` 和结构化 `ERROR` 事件。

诊断使用固定消息，从异常链提取错误类别和 HTTP 状态。端点只记录协议、主机和端口。代理凭据以 `***` 显示，异常正文、认证头和 Key 不进入诊断记录。服务商若已经接收超时或中断的请求，重试可能产生额外费用。系统只记账收到并结算的响应。

### 进程权限和执行后端

```powershell
.\.venv\Scripts\python.exe -m mini_agent_os.shell --mock --db wo08-permissions.db --workspace workspaces/wo08-permissions
```

在 Shell 执行 `submit "WO08 permission demo" --deny exec_python`，用 `logs PID` 查看 `PERMISSION_DENIED`，随后可回复模拟脚本的人工提问。Web 提交表单的 **Process permissions** 提供同样的限制，检视器列出被关闭的权限。Python 和 REST 提交接口接受 `permissions`，只需填要修改的能力。

- 六项能力为 `fs_read`、`fs_write`、`exec_python`、`spawn`、`ipc`、`file_share`。老任务和未传初始权限的根任务默认允许六项能力。所需能力由注册工具声明，审批前检查。读取共享文件同时要求 `file_share` 和 `fs_read`，导入同时要求 `file_share` 和 `fs_write`。
- 子进程默认继承父进程权限。派生时可关闭更多能力，显式申请父进程没有的能力在审批前返回 `PRIVILEGE_ESCALATION_DENIED`。SQLite 自动新增 `permissions_json` 列，旧行按全权限读取，新行保存权限快照。
- `--exec-backend subprocess` 为默认设置。经批准的宿主 Python 仍具有当前系统用户权限，系统调用授权约束的是网关。需要容器隔离时先在可信的本地 Docker 环境准备 `python:3.10-slim`，再用 `--exec-backend docker` 启动。可用 `--docker-image` 指定其他已准备的 Python 镜像。
- Docker 默认禁网、限制 256 MiB 内存、1 CPU 和 64 个进程，降低容器能力，仅挂载调用进程的工作区。通过 stdin 传代码，运行时禁止拉取镜像。超时或取消时按独立容器名执行 `docker rm -f`。需要 Docker CLI、可用的本地守护进程和镜像，离线验收以模拟执行器覆盖这些契约。

### 单实例数据库锁

打开磁盘数据库前获取同目录 `<db>.lock` 排他锁。锁文件写入宿主 PID 和启动时间，是否占用以操作系统锁为准。关库或进程退出后释放锁，文件可保留。使用同一数据库启动另一个 WO08 Shell 或 Web 会立即报告占用。`:memory:` 仍允许多个独立实例。WO07 及更早版本不持有此锁，升级时应先退出旧实例。

### 验收结果

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests/test_wo08_hardening.py
.\.venv\Scripts\python.exe -m pytest -q --tb=short
```

- **207 passed**，41.21 秒。原有 181 项零修改，新增 26 项。保留一条已有的 FastAPI / OpenTelemetry 弃用警告。
- 注入代理、DNS、证书、拒绝连接、超时、认证和限流错误，验证脱敏诊断和重试分类。确认等待重试时强杀会中止后续请求。
- 通过本机 HTTP 模拟模型服务验证真实 SDK 和 Web 启动链路。模型列表探测成功后，首次推理返回 503 并重试，无权限的 Python 调用在审批前拒绝，任务最终正常退出。本轮未调用 DeepSeek 生成。
- 使用独立的 Shell 和 Web 进程实测数据库占用提示，验证释放后可重新打开。旧库迁移用离线测试验证。Docker 使用模拟执行器验证安全参数、超时和取消清理、缺少 Docker 及守护进程不可用。未运行真实容器。
