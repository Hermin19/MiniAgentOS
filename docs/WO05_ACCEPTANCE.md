# WO05 · Web 观测控制台

2026-12-24 在 Windows 和 Python 3.10.3 上验收。Shell 与 Web 使用 `mini_agent_os/runtime.py` 构造同一套驱动、权限网关、文件工具、Python 子进程、IPC 和记忆工具。内核和 WO01–04 测试文件未修改。运行依赖新增 FastAPI、Uvicorn，测试依赖增加 HTTPX。

## 启动和演示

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

## 控制与观测接口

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

## 验收结果

- `.\.venv\Scripts\python.exe -m pytest -q` 全量 **141 passed**，用时 21.58 秒。原有 132 项与 [9 项 Web 测试](../tests/test_wo05_web.py) 全部通过。FastAPI 导入 OpenTelemetry 时产生一条弃用警告。
- 本地 HTTP 实测两个并发 SSE 客户端接收同一轮事件，逐一断开后订阅数量回到零。慢客户端测试验证仅保留最新 200 条。审批和拒绝测试均先关闭再重建同一数据库上的 Web 应用。
- 浏览器实测批准内置打印脚本、提交中文回复、查看正常结束结果。双子进程演示汇总得到 `north complete, south complete`，父进程有 4 个记忆页、0 条未读消息。父子跳转和事件流 30 条上限验证通过。检查了 1366×768 投影布局。
- `pip check` 通过，构建的 wheel 包含五个静态文件。真实模型入口使用离线占位配置验证了注册与配置隔离，本轮未调用 DeepSeek 或 Qwen。
