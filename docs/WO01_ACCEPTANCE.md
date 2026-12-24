# WO01 内核底座与断点恢复

## 实现范围

- 为每个任务分配 PID，保存进程状态、优先级、预算、步数、结果和终止原因。
- 首版按优先级和上次运行顺序调度。一次推理对应一个调度步，空转或超限的任务不会拖住其他进程。
- 基础调用包括 `sys_noop`、`sys_ask_human` 和 `sys_exit`。达到 Token 或步数上限时终止任务，最后一个允许的步数仍可用于正常退出。
- SQLite 采用 WAL、外键约束和事务检查点。推理前保存 `RUNNING`，推理结束后把状态、计数、消息和挂起请求一起提交。
- 内核经抽象接口使用存储和模型驱动。Mock 支持按 PID、默认脚本或全局调用顺序返回预设响应。

## 复现离线演示

在项目根目录执行以下命令。

```powershell
.\.venv\Scripts\python.exe -m mini_agent_os.demo
.\.venv\Scripts\python.exe -m pytest -q tests/test_kernel.py
```

演示使用临时 SQLite 库。三个进程分别正常退出、因预算耗尽终止、因提问挂起。演示关闭第一个内核后用同一数据库启动新内核，给挂起进程回复，然后查看它正常退出。

### 嵌入式调用

```python
import asyncio

from mini_agent_os.drivers.llm import MockLLMDriver
from mini_agent_os.drivers.storage import SQLiteStorage
from mini_agent_os.kernel.core import Kernel


async def main():
    kernel = Kernel(SQLiteStorage("local.db"), MockLLMDriver())
    try:
        await kernel.boot()
        pid = await kernel.submit("hello", priority=5, token_budget=5000, max_steps=20)
        await kernel.run_until_idle()
        print(await kernel.storage.get_process(pid))
    finally:
        await kernel.close()


asyncio.run(main())
```

`step_once()` 执行一个调度步，没有就绪进程时返回 `None`。`run_until_idle()` 推进可调度工作，等待人工输入的任务可以继续挂起。`run()` 用于后台持续接收任务，`stop()` 停止后续派发。可以通过 `storage.get_process`、`list_processes` 和 `get_messages` 读取检查点。

用 `MockLLMDriver(scripts={pid: script})` 或 `default_script=script` 时，驱动按已落盘的 `step_count` 选择响应。重启后应配置同一脚本。`sequence=script` 的全局游标只存在于当前驱动实例。

## 本机验证结果

首版在 Windows / Python 3.10 环境中通过 **19 项离线测试**。主要验收见 [内核测试](../tests/test_kernel.py)。

| 检查 | 验收测试 |
| --- | --- |
| 就绪任务交替推进，优先级生效 | `test_round_robin_and_priority` |
| 耗尽配额的进程终止，其他任务继续 | `test_quota_and_max_steps_do_not_block_peers` |
| 挂起请求跨新内核保留，回复后正常结束 | `test_destroy_and_recreate_kernel_preserves_human_wait` |
| 终态不能回退到运行态 | `test_terminal_state_safety` |

其余测试覆盖零预算、最后一步退出、事务回滚、驱动故障隔离、SQLite WAL/外键/FTS5、后台唤醒、重复回复、未知调用和独立进程强杀后恢复。

## 适用边界

- 恢复以最近一次已提交的检查点为准。中断且尚未结算的推理可能重做。强杀测试验证宿主进程被终止后的行为，未模拟硬件断电。
- Token 额度按推理前检查与响应后结算执行，最后一次请求可能产生超额用量。并发、优先级老化和树预算见 [WO06](WO06_ACCEPTANCE.md)。
- 首版通过 Mock 验证内核，没有接入真实模型。工具调用的中断语义见 [WO02](WO02_ACCEPTANCE.md)，持久化事件见 [WO03](WO03_ACCEPTANCE.md)，数据库单实例锁见 [WO08](WO08_ACCEPTANCE.md)。
