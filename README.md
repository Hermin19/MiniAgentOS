# MiniAgentOS · Work Orders 01–08

面向课设的单机 Agent 微内核。支持协作式调度、SQLite 检查点、人工审批、权限网关、父子进程协作、IPC 邮箱与上下文换页。可在 Windows / Python 3.10 上离线运行全部测试，无需 API Key。

从 WO04 起，较大改动统一记录在 [设计与验收记录](docs/ACCEPTANCE.md)。可用 `python -m mini_agent_os.shell --mock --team --db team.db` 启动双子进程与换页演示，进入终端后输入 `submit "team demo"`。

## 安装与验收

首次安装时，在项目根目录使用 PowerShell：

```powershell
if (-not (Test-Path .\.venv\Scripts\python.exe)) {
    py -3.10 -m venv .venv
}
.\.venv\Scripts\python.exe -m pip install -e ".[test]"
```

已经安装好依赖后，日常运行只需要：

```powershell
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m mini_agent_os.demo
```

无需激活虚拟环境。测试使用临时目录，演示也使用临时磁盘数据库，结束后自动清理。演示展示三个进程轮转、预算超限、人工挂起，以及新内核接续人工回复。

## WO08 模型连通性和执行权限

上次 DeepSeek 请求经过失效的 Windows 代理时，可在项目本地 `.env` 加上 `LLM_TRUST_ENV=false`。Shell 和 Web 在真实模型模式下默认先查询模型列表。加 `--strict-preflight` 可在探测失败时停止启动。

```powershell
.\.venv\Scripts\python.exe -m mini_agent_os.web --env-file .env --strict-preflight --db sort-live.db --workspace "D:\001Myprojects\myds" --port 8770
```

启动输出和 Web 顶部显示探测结果。推理失败后可在时间线查看脱敏原因和 `LLM_RETRY`。Shell 提交时可用 `--deny exec_python` 限制权限，Web 可在 **Process permissions** 取消勾选。Python 工具默认仍用子进程，已安装本地 Docker 并准备镜像时可用 `--exec-backend docker`。具体配置和演示见 [WO08 验收记录](docs/ACCEPTANCE.md#wo08)。

## WO07 工作区工具和文件交付

Shell、Web 和 `demo_live` 共用 27 个系统调用。新增目录创建、递归 glob 搜索、grep、精确编辑、单文件多段 Unified Diff、时间和资源查询，以及按 PID 授权的文件交付。小文本可直接预览，大文件用 `sys_import_shared_file` 复制到接收方工作区，无需把文件内容发给模型。详见 [WO07 验收记录](docs/ACCEPTANCE.md#wo07)。

**何时使用真实 API？** `--mock` 和 `--mock --team` 只执行固定脚本，显示模拟 Token。提交的目标文本不会改变脚本。去掉 `--mock` 并设置真实模型环境变量或指定 `--env-file .env` 后，调度器执行新任务或恢复旧任务时才会发起模型推理。不同模式请使用不同的数据库和工作目录。

以下离线实验让子进程生成 CSV 和二进制文件，父进程重启后读取、导入，第三方 PID 尝试使用同一授权：

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests/test_wo07_tools.py -k child_delivery
```

## WO06 同步与并发演示

已有 WO05 环境可直接运行。以下命令开启两个推理槽位，使用独立的演示库：

```powershell
.\.venv\Scripts\python.exe -m mini_agent_os.shell --mock --team --max-concurrent-llm 2 --db sync.db
```

输入 `submit "collect reports"`，再用 `logs 1 --tail 50` 查看父进程何时等待和唤醒（已有数据库请替换 PID）。`show 1` 可查看结果。Web 启动也支持 `--max-concurrent-llm 2`，检视器会显示整棵树的 Token 用量。

用 `pause PID` 暂停单个进程，`resume PID` 重新入队，`kill-tree PID` 终止该进程及其仍活跃的子孙。推理或 I/O 期间请求暂停，状态后的 `*` 表示等待当前步完成。已在等待消息、子进程或睡眠的任务暂停后取消原等待，恢复时模型收到 `WAIT_INTERRUPTED`。详见 [WO06 验收记录](docs/ACCEPTANCE.md#wo06)。

## WO05 Web 控制台

从 WO04 升级时，用现有虚拟环境执行上面的安装命令更新依赖。在项目目录启动离线审批演示。

```powershell
.\.venv\Scripts\python.exe -m mini_agent_os.web --mock --db demo.db --workspace workspaces/demo
```

打开 [MiniAgentOS Console](http://127.0.0.1:8000/)，点击 **Submit Task** 提交任务。选中等待人工介入的进程，核对源码后批准或拒绝，再回复问题。输入 Ctrl+C 停止服务。加上 `--team` 并换用独立数据库即可演示父子协作。完整命令和验收结果见 [WO05 验收记录](docs/ACCEPTANCE.md#wo05)。

## WO03 管理终端

从 WO02 升级时，先用现有虚拟环境重新运行上面的安装命令，安装 `prompt_toolkit` 和 `rich`。在 PowerShell 中启动离线终端。

```powershell
.\.venv\Scripts\python.exe -m mini_agent_os.shell --mock --db demo.db --workspace workspaces/demo
```

在新数据库上依次试用下面的命令。已有数据库请将示例中的 1 换成实际 PID。看到 `Submitted PID` 就表示提交成功，等待审批时无需再次提交。

终端一次收到多行粘贴时，按行解析。首条命令执行后，`ps`、`show`、`logs`、`top` 和 `help` 会依次执行，其他后续命令预填到提示符，按回车执行。编辑预填命令、按 Ctrl+C 取消输入或遇到错误会丢弃后续行。引号内的换行保留为正文。

```text
submit "演示审批与人工回复" --priority 3 --budget 5000 --max-steps 8
top
```

当状态变为 `WAITING_HUMAN`，按 Ctrl+C 返回提示符。用 `show` 核对完整请求和 Python 源码，再决定是否批准。

```text
ps --active
show 1
```

确认代码后输入 `approve 1`，也可以用 `reject 1 "跳过执行"` 拒绝。审批后工具会在后台运行。Mock 脚本在两种情况下都会继续提问。等到出现 `waiting for your reply` 后再发送回答。

```text
show 1
reply 1 "课堂演示"
```

收到 `TERMINATED` 提醒后，用 `logs 1 --tail 50` 查看完整时间线，用 `show 1` 查看结果。输入 `help` 查看命令，`exit` 或 `quit` 停止调度并关闭数据库。可在审批前退出，使用同样的启动命令重新打开，检查挂起请求是否保留。

真实模型模式使用本地配置。请给不同模型或演示实例分配独立的数据库和工作目录，重启同一实例时保持两者不变。

```powershell
.\.venv\Scripts\python.exe -m mini_agent_os.shell --env-file .env --db shell-live.db --workspace workspaces/shell-live
```

- 默认数据库为 `mini_agent_os.db`，工作目录为 `workspaces`。未指定 `--mock` 时从环境变量或显式传入的配置文件读取模型设置。启动会恢复并继续调度库中可运行的任务。
- `top` 每 0.5 秒刷新。无光标控制能力的终端只打印变化的帧，重定向输入时只输出一次快照。查看面板时收到的通知在返回提示符后显示。
- `approve PID` 将工具交给后台执行，期间可用 `kill PID` 强杀。Python API 的 `approve_syscall` 默认等待执行完毕，传入 `wait=False` 可立即返回。
- `kill PID` 终止非终态任务，清空挂起指令并取消该 PID 的推理或工具任务。已发出的模型请求可能产生费用，已经开始的文件操作可能完成。内核丢弃迟到的结果，无法撤销已经发生的副作用。
- `logs PID` 默认显示最近 20 条事件。存储层的 `get_events(pid, limit=50)` 按插入顺序返回最近的记录。事件和状态在同一事务提交，旧数据库首次打开时自动建表，不补写历史事件。`kernel.on_event(callback)` 接受同步或异步回调，返回解除订阅的函数。

### 常见安装问题

- **重建 `.venv` 时 `Permission denied: ...python.exe`**：终端提示符带 `(.venv)` 时，`python` 通常就是该环境里的解释器，不能在它正在运行时覆盖自身。现有环境能通过测试就不需要重建。确实需要重建时，先退出虚拟环境并停止使用它的 PyCharm 运行/调试进程，再从基础 Python 创建环境。
- **`ProxyError: Cannot connect to proxy`，随后报找不到 `setuptools>=68`**：首先是代理连接失败，pip 没有成功查询包索引，不能据此判断版本不存在。检查出错终端、PyCharm 和系统的代理配置，恢复代理服务或按实际网络条件取消失效代理，再重试安装。不要为此降低构建依赖版本。
- **安装失败但测试通过**：之前安装的项目及依赖仍然可用；说明当前运行环境通过了验收，不代表刚才的安装成功。可用 `.\.venv\Scripts\python.exe -m pip check` 检查已安装依赖是否兼容。`pip install -e` 默认还会在隔离环境安装构建依赖，因此已有运行依赖并不能保证重新安装时无需联网。

### 凭据与仓库

Coder 负责测试和本地 Git 提交，用户在 PyCharm 中推送到 GitHub 的 `origin`。模型 API Key 仅保存在本地环境变量或被 Git 忽略的 `.env` 文件中。普通演示、离线测试与 `--mock` 模式无需真实模型。运行 `demo_live`、真实模型 Shell 或真实模型 Web 控制台会调用配置的服务。

## 目录

```text
pyproject.toml
mini_agent_os/
  config.py
  demo.py
  demo_live.py       # 显式运行的真实模型演示
  runtime.py         # Shell 和 Web 共用的运行模式、模型与工具注册
  web/
    app.py           # FastAPI、REST 与 SSE
    __main__.py      # python -m mini_agent_os.web
    static/          # 离线页面、样式、脚本、图标
  kernel/
    acb.py           # 冻结的 Pydantic 模型、状态转移表
    ports.py         # LLM 抽象、响应模型、存储协议
    scheduler.py     # 优先级老化、就绪队列、定时器和配额检查
    waits.py         # 事务内检查子进程、邮件和超时条件
    core.py          # boot / submit / step / resume / run
    syscall.py       # 注册表、参数模型、L0/L1/L2 权限网关
    memory.py        # 估算、换页、摘要指针与上下文装载
  drivers/
    storage.py       # SQLite WAL、事务化检查点、事件日志及 FTS5
    llm.py           # MockLLM，重导出 BaseLLMDriver / LLMResponse
    openai_llm.py    # AsyncOpenAI 驱动、三种 JSON 模式、容错解析
  syscalls/
    registry.py      # Shell、Web 和真实模型演示共用的工具注册
    fs.py            # PID 目录内的读写、检索、编辑和原子替换
    _patch.py        # 单文件 Unified Diff 校验与应用
    file_share.py    # 跨 PID 只读授权、预览与二进制导入
    runtime_info.py  # UTC 时间和调用者资源快照
    exec_py.py       # 经审批的 Python 子进程、环境过滤、超时清理
    ipc.py           # 进程派生、直接子进程和邮箱
    sync.py          # 等子进程、等邮件和睡眠
    memory.py        # 按 PID 召回记忆页
  shell/
    commands.py      # 命令解析及无头执行
    render.py        # 状态、详情、日志和通知
    cli.py           # 异步提示符、后台内核与 top
    __main__.py      # python -m mini_agent_os.shell
tests/
  test_kernel.py
  test_wo02.py
  test_wo03.py
  test_wo04.py
  test_wo05_web.py
  test_wo06_sync.py
  test_wo07_tools.py
  crash_worker.py    # 强制终止测试使用的独立解释器
```

采用可安装的 `mini_agent_os` 包，避免顶层 `kernel`、`drivers` 与其他项目重名。新增 `kernel/ports.py` 集中定义接口，内核不导入具体存储或 LLM 驱动。

## API 示例

```python
import asyncio

from mini_agent_os.config import KernelConfig
from mini_agent_os.drivers.llm import MockLLMDriver
from mini_agent_os.drivers.storage import SQLiteStorage
from mini_agent_os.kernel.core import Kernel


async def main():
    config = KernelConfig(database_path="local.db")
    kernel = Kernel(SQLiteStorage(config.database_path), MockLLMDriver(), config)
    try:
        await kernel.boot()
        pid = await kernel.submit("hello", priority=5, token_budget=5000, max_steps=20)
        await kernel.run_until_idle()
        print(await kernel.storage.get_process(pid))
    finally:
        await kernel.close()


asyncio.run(main())
```

`step_once()` 运行一个调度步并返回最新 ACB；没有就绪进程时返回 `None`。
`run_until_idle()` 等待就绪队列、推理、I/O 和定时器全部清空；`WAITING_HUMAN` 与 `PAUSED` 算空闲，并不代表任务完成。
`run()` 是基于 `asyncio.Event` 的后台循环，新提交与人工回复都会唤醒它；`stop()` 在当前步完成后停止。
`resume_human(pid, reply_text)` 仅接受由 `sys_ask_human` 引起的 `WAITING_HUMAN`，将回复、状态与 pending 清理一并提交。
`approve_syscall(pid)` / `reject_syscall(pid, reason="")` 只处理工具权限审批；审批执行不会再次消耗模型步数或 Token。
读取进程和消息使用 `storage.get_process`、`list_processes`、`get_messages`。

## 调度和预算语义

- 数字越小优先级越高。默认在 READY 队列每等 5 秒，有效优先级数值减 1，最低为 0。同级按 `ready_since`、`last_run_at`、PID 升序选取。每次重新入队开始新一轮老化。
- `KernelConfig(scheduler=SchedulerConfig(max_concurrent_llm=2))` 可启用双路推理，默认单路。同一 PID 不重复派发。等待 I/O、消息、子进程或定时器期间不占推理槽位。
- 默认同一 `root_pid` 下所有进程（包括已结束进程）共享根预算，并保留各自的单进程上限。达到根预算时默认级联终止同树非终态任务；已在途推理返回后仍按实际消耗结算，不再放行工具。多路并发可能使总量超出预算。
- 推理前检查 `token_used >= token_budget` 和 `step_count >= max_steps`，超限不调用模型。
- 返回后记录本次完整消耗；Token 达到或超过预算立即强杀，且不执行本次 syscall，包括 `sys_exit`。真实模型的调用消耗事前未知，因此预算可能被最后一次推理超出；本实现是步间熔断，不是 API 侧硬 Token 上限。
- 最后一个允许的 step 可以执行合法 `sys_exit`；其他调用在达到步数上限时强杀，避免无限 noop 或无意义挂起。
- 模型超时记为 `LLM_TIMEOUT`，其他驱动错误记为 `LLM_ERROR:<异常类型>`，仅终止对应 PID。无法获得的失败请求用量不会估造入账。
- 未知 syscall、参数错误或模型 JSON 格式错误返回 `kernel_observation` 供下一步纠正，也计入预算和步数。所有调用统一经过 Pydantic 严格参数校验，校验失败不会执行工具或触发审批。

## 持久化边界

数据库自动建立 `processes`、`messages`、`memory_pages`、`ipc_messages`、`kernel_events`、`file_grants`，以及 `memory_pages_fts` 与插入/更新/删除同步触发器。使用 WAL、FULL synchronous 和外键约束。FTS5 不可用时启动明确失败，不静默省略。

每个 step 先持久化 `RUNNING`，收到响应后把 ACB、计数、输出消息和挂起指令放在同一事务中提交。任一消息写入失败会回滚整个检查点。IPC 读写和子进程创建与调用方的结果检查点一同提交。归档、换出标记和换页事件也在同一事务内完成。

启动时：

- `READY` 重新入队。
- `RUNNING` 重置为 `READY`，从最近的已提交检查点重试推理。
- `WAITING_IO` 重置为 `READY` 并清空 pending，事务性加入 `IO_INTERRUPTED` 观测，提醒先检查工作目录状态；内核不会自动重放该工具。
- `WAITING_HUMAN` 原样保留，根据挂起类型调用 `resume_human`、`approve_syscall` 或 `reject_syscall`。
- `WAITING_CHILD` / `WAITING_MSG` / `SLEEPING` 按原 UTC 截止时间和条件恢复，已到期的立即唤醒。
- `PAUSED` 保持暂停，直到调用 `resume(pid)`。中断前已请求暂停的推理或 I/O 在恢复时也停入 `PAUSED`。
- `TERMINATED` / `KILLED` 保持终态，禁止恢复。

进程在响应尚未提交时崩溃，推理可能重做，该次未落盘的外部 API 费用也无法仅靠 SQLite 还原。工具可能已产生副作用，但结果尚未提交，恢复观测会提示模型核对状态。WO08 内核持有 `<数据库>.lock` 排他锁，确保同一磁盘库同时只有一个 WO08 实例。跨版本切换前请先停止旧实例。

普通工具经历 `RUNNING -> WAITING_IO -> READY`，经人工批准的工具经历 `WAITING_HUMAN -> WAITING_IO -> READY`。执行前先提交含 pending 指令的 `WAITING_IO` 检查点，结束后单事务写入观测并清空 pending。`close()` 等待已获准的 I/O 完成后关闭数据库；取消 Python 工具任务会触发进程清理。直接杀掉整个内核不保证已有子进程同时退出。

硬终止集成测试在独立解释器进入 `RUNNING` 或 `WAITING_HUMAN` 后直接终止进程，再启动新内核验证恢复；这是操作系统进程强杀测试，不等同于真实硬件断电测试。

## Mock 脚本

```python
from mini_agent_os.drivers.llm import LLMResponse, MockLLMDriver
from mini_agent_os.kernel.acb import SyscallRequest

script = [
    LLMResponse(request=SyscallRequest(syscall="sys_noop"), tokens_used=100),
    LLMResponse(request=SyscallRequest(syscall="sys_ask_human", args={"question": "Continue?"}), tokens_used=100),
    LLMResponse(request=SyscallRequest(syscall="sys_exit", args={"result": "done"}), tokens_used=100),
]
driver = MockLLMDriver(default_script=script, delay=0.01)
# 或 MockLLMDriver(scripts={1: script})，按 PID 配置。
# 或 MockLLMDriver(sequence=script)，按全局调用顺序配置。
```

按 PID 或默认脚本时，通过上下文首条 system 消息中的 `mini_agent_os.pid` / `step_count` 选择响应；新驱动读取持久化步数即可接续，重启时应提供相同脚本。全局 `sequence` 的游标仅在驱动实例内有效。`repeat_last=True` 可模拟无限循环，未设置时脚本耗尽会报告驱动错误。`thought` 为兼容工单保留，默认为空，只允许使用者自行提供简短公开动作说明。

## 验收映射与后续范围

四项工单验收对应 `test_round_robin_and_priority`、`test_quota_and_max_steps_do_not_block_peers`、`test_destroy_and_recreate_kernel_preserves_human_wait`、`test_terminal_state_safety`。

其余测试覆盖恢复队列、零预算、最后一步退出、事务回滚、WAL/FTS5/外键、未知 syscall、驱动故障隔离、后台唤醒、重复人工回复、全局 Mock 脚本和独立进程强杀恢复。

WO02 验收见 `tests/test_wo02.py`，包含路径越权、目录符号链接/Windows junction、文件输出截断、子进程环境过滤、超时及取消清理、Windows 子进程树清理、审批/拒绝重启、L1 策略切换、并发审批去重、I/O 让出调度、JSON 容错与用量统计。

WO03 验收见 `tests/test_wo03.py`，覆盖命令、四种非终态强杀、并发回写、跨重启事件与通知、终端刷新和退出。WO04 的进程树、邮箱和虚拟内存验收见 [统一记录](docs/ACCEPTANCE.md)。

## WO02：注册工具与权限

默认 `Kernel(storage, driver)` 只注册三个基础调用，保持 WO01 构造方式不变。文件和 Python 工具在应用入口显式注入：

```python
from mini_agent_os.config import PermissionPolicy, SandboxConfig
from mini_agent_os.kernel.syscall import SyscallGateway
from mini_agent_os.syscalls.fs import FileSandbox
from mini_agent_os.syscalls.registry import register_tools

gateway = SyscallGateway(PermissionPolicy(require_l1_approval=False))
files = FileSandbox(SandboxConfig(workspace_root="workspaces"))
register_tools(gateway, files, storage)
kernel = Kernel(storage, driver, gateway=gateway)
```

| 级别 | 调用 | 策略 |
| --- | --- | --- |
| L0 | `sys_noop`、`sys_exit`、`sys_read_file`、`sys_list_dir`、`sys_list_children`、`sys_read_msg`、`sys_recall_memory` | 自动执行 |
| L0 | `sys_wait_child`、`sys_wait_msg`、`sys_sleep` | 由内核检查条件与定时唤醒 |
| L0 | `sys_search_file`、`sys_grep`、`sys_get_time`、`sys_get_process_info`、`sys_list_shared_files`、`sys_read_shared_file` | 自动执行，读取共享文件时检查接收方授权 |
| L1 | `sys_write_file`、`sys_spawn`、`sys_send_msg` | 默认放行，可用 `require_l1_approval=True` 要求审批 |
| L1 | `sys_mkdir`、`sys_edit_file`、`sys_apply_patch`、`sys_share_file`、`sys_import_shared_file` | 同上，导入默认不覆盖已有文件 |
| L2 | `sys_delete_file`、`sys_exec_py`、`sys_ask_human` | 总是挂起，前两项审批执行，最后一项等待人类回复 |

文件工具拒绝绝对路径、盘符相对路径、UNC、`..`、Windows ADS/保留设备名，以及解析后位于 PID 目录外的链接；根 PID 目录本身也不允许被链接替换。读取默认最多 16 KiB，写入最多 1 MiB，目录列表最多 200 项。

**执行隔离边界：** `sys_exec_py` 是经审批的受限生命周期子进程，不是安全容器。`cwd` 和路径工具校验无法限制任意 Python 代码对宿主机文件或网络的访问；它仍具有当前用户的 OS 权限，甚至可自行读取宿主机文件中的凭据。只批准信任的代码。文件工具的路径检查也不抵御同用户恶意程序并发替换链接的竞态；本阶段没有 CPU/内存配额、网络隔离或低权限系统账户。

执行使用当前解释器、隔离 Python 启动选项与最小环境变量集合，不继承 API Key 环境变量。默认 10 秒、请求硬上限 30 秒，stdout/stderr 各保留最多 4000 字符并持续排空管道。Windows 超时和取消时使用 `taskkill /F /T /PID`；非 Windows 按工单回退到父进程 `kill()`。Windows 进程树清理依赖仍存在的父 PID，不能保证清理已脱离父进程的后代；没有实现 Job Object / 容器级生命周期绑定。

## WO02：真实模型演示

在已有虚拟环境中重新执行安装命令以安装新增的 `openai` 依赖：

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[test]"
```

`.env.example` 提供配置模板。首次使用可以复制为 `.env` 并填入自己的 Key；如果已经存在 `.env`，保留文件并补齐以下配置即可：

```dotenv
LLM_BASE_URL=https://api.deepseek.com
LLM_MODEL=deepseek-flash
LLM_API_KEY=<your-local-key>
LLM_JSON_MODE=json_object
```

端点与模型名按本项目用户确认的配置提供；本地兼容服务可改为实际的 `/v1` 地址及已加载模型 ID。本地无需鉴权的服务也应提供一个非空占位 Key 以满足 SDK 参数要求。

```powershell
.\.venv\Scripts\python.exe -m mini_agent_os.demo_live --env-file .env
```

演示默认要求模型写入 `hello.txt`、读回并结束，最多 8 步、20000 Token 的步间预算。支持 `--goal`、`--db`、`--workspace`、`--approve-writes` 参数。工具需要审批时会落盘并停止推进。可用相同的数据库、工作目录和模型配置进入 Shell 接续审批。已有环境变量优先于 `--env-file`。

`LLMConfig.json_mode` 支持 `json_object`（默认）、`json_schema`、`prompt_only`。严格 Schema 使用已注册参数模型生成对象结构，syscall 与 args 的对应关系仍由网关校验；模型服务必须支持所选模式，不支持时应明确切换配置。解析器允许 Markdown 代码块或少量前后缀，拒绝重复键、多个对象及非法参数结构。格式错误作为正常计费的观测反馈给下一步，不立即强杀。

优先记账 `usage.total_tokens`。缺失时按完整请求及回复的 UTF-8 字节数估算并打日志标记。驱动对瞬态错误默认最多重试两次，每次记入 `LLM_RETRY`。最终失败只终止对应 PID，`ERROR` 事件附脱敏诊断。真实服务商可能对超时或断连前已收到的尝试计费。
