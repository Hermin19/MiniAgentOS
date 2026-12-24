# MiniAgentOS · Work Order 01

面向课设的单机 Agent 微内核。当前实现进程状态机、协作式步长调度、SQLite 检查点、人工中断恢复及脚本化 MockLLM。可在 Windows / Python 3.10 上离线运行测试，无需 API Key。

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

### 常见安装问题

- **重建 `.venv` 时 `Permission denied: ...python.exe`**：终端提示符带 `(.venv)` 时，`python` 通常就是该环境里的解释器，不能在它正在运行时覆盖自身。现有环境能通过测试就不需要重建。确实需要重建时，先退出虚拟环境并停止使用它的 PyCharm 运行/调试进程，再从基础 Python 创建环境。
- **`ProxyError: Cannot connect to proxy`，随后报找不到 `setuptools>=68`**：首先是代理连接失败，pip 没有成功查询包索引，不能据此判断版本不存在。检查出错终端、PyCharm 和系统的代理配置，恢复代理服务或按实际网络条件取消失效代理，再重试安装。不要为此降低构建依赖版本。
- **安装失败但测试通过**：之前安装的项目及依赖仍然可用；说明当前运行环境通过了验收，不代表刚才的安装成功。可用 `.\.venv\Scripts\python.exe -m pip check` 检查已安装依赖是否兼容。`pip install -e` 默认还会在隔离环境安装构建依赖，因此已有运行依赖并不能保证重新安装时无需联网。

### 凭据与仓库

后续提交只推送 GitHub 的 `origin`，不再同步 Gitee。模型 API Key 仅保存在本地环境变量或被 Git 忽略的 `.env` 文件中；不写入源码、README 或测试。当前 WO01 使用 MockLLM，尚未加载 `.env` 或调用真实模型；真实模型驱动在 WO02 接入。

## 目录

```text
pyproject.toml
mini_agent_os/
  config.py
  demo.py
  kernel/
    acb.py           # 冻结的 Pydantic 模型、状态转移表
    ports.py         # LLM 抽象、响应模型、存储协议
    scheduler.py     # 优先级队列、配额检查
    core.py          # boot / submit / step / resume / run
  drivers/
    storage.py       # SQLite WAL、事务化检查点、四张业务表及 FTS5
    llm.py           # MockLLM，重导出 BaseLLMDriver / LLMResponse
tests/
  test_kernel.py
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
`run_until_idle()` 推进至就绪队列为空；`WAITING_HUMAN` 算空闲，并不代表任务完成。
`run()` 是基于 `asyncio.Event` 的后台循环，新提交与人工回复都会唤醒它；`stop()` 在当前步完成后停止。
`resume_human(pid, reply_text)` 仅接受 `WAITING_HUMAN`，将回复、状态与 pending 清理一并提交。
读取进程和消息使用 `storage.get_process`、`list_processes`、`get_messages`。

## 调度和预算语义

- 使用 `(priority, last_run_at, 入队序号)` 排序；数字小的优先级更高，同优先级按最久未运行顺序轮转。严格优先级不保证不同优先级交替；本阶段不实现 aging。`last_run_at` 额外持久化在进程表中，使重启保留排序依据。
- 本阶段同时只有一次模型推理在途，各进程按 step 协作推进；异步等待期间事件循环仍可处理提交和人工回复。多路模型并发和实际异步工具 I/O 不在 WO01 范围内。
- 推理前检查 `token_used >= token_budget` 和 `step_count >= max_steps`，超限不调用模型。
- 返回后记录本次完整消耗；Token 达到或超过预算立即强杀，且不执行本次 syscall，包括 `sys_exit`。真实模型的调用消耗事前未知，因此预算可能被最后一次推理超出；本实现是步间熔断，不是 API 侧硬 Token 上限。
- 最后一个允许的 step 可以执行合法 `sys_exit`；其他调用在达到步数上限时强杀，避免无限 noop 或无意义挂起。
- 模型超时记为 `LLM_TIMEOUT`，其他驱动错误记为 `LLM_ERROR:<异常类型>`，仅终止对应 PID。无法获得的失败请求用量不会估造入账。
- 未知 syscall / 参数错误返回 `kernel_observation` 供下一步纠正，也计入预算和步数。三种内置调用均检查参数形状。

## 持久化边界

数据库自动建立 `processes`、`messages`、`memory_pages`、`ipc_messages`，以及 `memory_pages_fts` 与插入/更新/删除同步触发器。使用 WAL、FULL synchronous 和外键约束。FTS5 不可用时启动明确失败，不静默省略。

每个 step 先持久化 `RUNNING`，收到响应后把 ACB、计数、输出消息和挂起指令放在同一事务中提交。任一消息写入失败会回滚整个检查点。表中的归档、IPC、`token_est` 字段为后续工单预留，本阶段不进行换页或 IPC 操作。

启动时：

- `READY` 重新入队。
- `RUNNING` / `WAITING_IO` 通过状态机重置为 `READY`，从最近的已提交检查点重试。
- `WAITING_HUMAN` 原样保留，必须调用 `resume_human` 才继续。
- `TERMINATED` / `KILLED` 保持终态，禁止恢复。

这是检查点恢复语义。进程在响应尚未提交时崩溃，推理可能重做，该次未落盘的外部 API 费用也无法仅靠 SQLite 还原。后续引入有副作用工具时，需要持久化调用 ID、幂等性或人工核对，不能宣称天然 exactly-once。当前每个数据库只支持一个活跃内核实例，不包含多内核协调锁。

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

WO02 的真实模型、权限网关和执行沙箱，WO03 的交互终端，以及 WO04 的 IPC 与换页尚未实现。`WAITING_IO` 目前只提供状态与恢复机制；日志使用标准 `logging`，还没有 CLI `logs` 命令或独立持久化事件日志。没有安装 OpenAI SDK，也没有调用真实模型。
