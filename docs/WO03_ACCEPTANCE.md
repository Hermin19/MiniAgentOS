# WO03 管理终端与事件日志

## 实现范围

- Shell 与调度器异步运行。支持提交任务、查看进程、审批、拒绝、回复、终止进程和查看日志。
- 强杀可以取消在途推理或工具。已经进入终态的进程不会被迟到结果重新加入调度。
- SQLite 持久化状态、推理、工具、审批和终止等事件。订阅者在提交后收到通知。
- 终端输入与命令处理解耦，可用无交互测试验证。后续修复支持多行粘贴，同时保留审批和回复的手动确认。

## 复现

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

## 本机验证结果

WO03 及多行粘贴修复共 **30 项专项测试**。WO04 开始前的全量基线为 **112 项**，包括 WO01 的 19 项和 WO02 的 63 项。详见 [终端测试](../tests/test_wo03.py)。

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests/test_wo03.py
```

覆盖无终端执行、无效命令、各活跃状态强杀、子进程取消、事件回滚与重启后读取、实时通知、`top` 刷新、重定向输入及多行粘贴。

## 适用边界

审批请求在内核重启后保留。已开始的外部操作可能在取消前产生副作用，事件历史也只包含启用记录之后的操作。后续的 Web 入口见 [WO05](WO05_ACCEPTANCE.md)，暂停、恢复及递归终止见 [WO06](WO06_ACCEPTANCE.md)。

## 常见安装问题

- **重建已有虚拟环境时提示 `Permission denied`**。先退出虚拟环境，并停止仍在使用该解释器的 PyCharm 运行任务，再从基础 Python 重建。已有环境能通过验收时可直接使用。
- **pip 报 `Cannot connect to proxy`**。先检查当前终端和系统的代理设置，恢复包索引连通性后再安装。网络不通时出现的 `No matching distribution` 无法判断包版本是否存在。
- **安装报错但测试通过**。测试使用的是已有环境。可执行 `.\.venv\Scripts\python.exe -m pip check` 检查已安装依赖，并在网络恢复后重试可编辑安装。
