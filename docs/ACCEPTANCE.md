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
