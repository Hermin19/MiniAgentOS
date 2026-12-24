# MiniAgentOS

**一个在本机运行和管理 AI 任务的操作系统课设。** 给模型一个目标，MiniAgentOS 负责安排它什么时候运行、能用哪些工具、何时需要你批准，以及中断后怎么继续。

## 为什么做这个项目

一轮模型请求就能回答问题。实际任务常常需要反复读写文件、等子任务完成、请人审批。有的任务会卡住，有的会用完预算，程序也可能在中途退出。我们想用一个足够小、能读懂源码的系统，验证这些问题如何用进程、调度、系统调用和检查点来解决。

例如，一个任务请求执行 Python 时，系统会把审批请求保存到数据库，同时继续调度别的任务。关掉控制台再打开，同一个请求仍然可以审批。父任务也可以等待子任务发消息，期间不消耗新的模型推理步骤。**模型提出下一步动作，内核决定该动作是否执行，并保存结果。**

## 本机快速体验

在项目根目录打开 PowerShell，确认 `python` 指向 Python 3.10 或更高版本。以下演示使用固定脚本，无需 API Key。

```powershell
if (-not (Test-Path .\.venv\Scripts\python.exe)) {
    python -m venv .venv
}
.\.venv\Scripts\python.exe -m pip install -e ".[test]"
.\.venv\Scripts\python.exe -m mini_agent_os.web --mock --db readme-demo.db --workspace workspaces/readme-demo
```

1. 打开 [本机控制台](http://127.0.0.1:8000/)，点击 **Submit Task**。Mock 的执行步骤固定，目标可填 `演示审批与恢复`。
2. 任务变为 `WAITING_HUMAN` 后，在终端按 Ctrl+C 停止服务。用上面最后一条命令重新启动，选中原 PID，检查待审批的 Python 源码。
3. 点击 **Approve & Run**，等到脚本提出问题后填写回复。看到 `TERMINATED` 和 `Mock demo complete` 就跑完了。进程详情里可以查看审批和退出记录。

想看两个子任务分别发回结果，在启动命令里加 `--team`，同时换用独立的数据库和工作目录。Shell 用法和安装排查见 [管理终端](docs/WO03_ACCEPTANCE.md)。真实模型配置见 [模型接入](docs/WO02_ACCEPTANCE.md) 和 [连通性排查](docs/WO08_ACCEPTANCE.md)。

## 系统怎么实现

```mermaid
flowchart LR
    UI[Web 控制台或 Shell] -->|提交任务、处理审批| K[内核与调度器]
    K -->|发送当前任务上下文| M[Mock 或真实模型]
    M -->|返回一个系统调用请求| K
    K -->|检查权限和审批后执行| T[文件、Python、进程通信]
    K <-->|检查点、上下文、事件| D[(SQLite)]
    T -->|工具结果| K
```

| 能力 | 在 MiniAgentOS 里怎么工作 |
| --- | --- |
| 进程与调度 | 每个任务有 PID、状态、优先级、步数和 Token 预算。任务可以并发推进，也可以等待、暂停或终止。 |
| 持久化恢复 | SQLite 保存任务状态、消息和审批请求。重启时从上次成功提交的检查点继续。 |
| 工具与权限 | 模型用结构化 JSON 请求工具。网关检查参数和进程权限，执行 Python、删除文件等操作需要人工批准。 |
| 任务协作 | 父子进程可等待、发消息和共享预算。文件可按 PID 授权后读取或复制。 |
| 上下文管理 | 历史上下文可归档为记忆页，模型可按关键词召回当前进程的页面。 |

代码按责任分层。`mini_agent_os/kernel/` 管任务状态、调度和权限，`drivers/` 负责模型和 SQLite，`syscalls/` 实现工具，`shell/` 和 `web/` 是共用内核的两个入口。内核通过接口使用模型和存储，可以用 Mock 独立验收。

## 当前完成度

已有可运行的本地内核和 Web 管理控制台，WO01–08 的全量验收记录为 **207 项测试通过**。真实 DeepSeek 已完成一次写入并读回文件的联调，后续的进程协作和恢复主要通过离线测试验证。Docker 后端已通过离线命令与清理测试，真实容器留待实机验收。

Web 的主要用途仍是提交、审批和观察进程。文件工具操作的是 `workspaces` 下的 PID 目录，面向用户的项目目录授权、编译反馈和成果交付流程还未完成。默认 Python 子进程使用当前系统用户权限。重启恢复以已提交的检查点为准，遇到中断的工具调用时需要核对文件等外部状态。

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

工单按阶段独立归档，包含设计、复现、历史测试结果和限制。见 [WO01–08 验收索引](docs/ACCEPTANCE.md)。
