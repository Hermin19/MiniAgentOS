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
