# WO08 · 模型网络诊断、进程权限、Docker 与数据库排他锁

Windows / Python 3.10 离线验收。运行时直接声明原有的 HTTPX 依赖，沿用测试套件已使用的版本范围，无新增第三方包。

## DeepSeek 连通性

针对此前 Windows 代理端口可用但代理隧道握手失败的情况，在项目本地 `.env` 增加 `LLM_TRUST_ENV=false` 可让模型客户端直连。需要单独使用代理时，可设置 `LLM_PROXY_URL`，显式代理优先。终端环境变量优先于 `.env`。

```powershell
.\.venv\Scripts\python.exe -m mini_agent_os.web --env-file .env --strict-preflight --db sort-live.db --workspace "D:\001Myprojects\myds" --port 8770
```

启动前先停止该数据库的旧实例。Shell 和 Web 默认查询模型列表，最多等待 5 秒并打印结果。Web 在 `GET /api/system` 的 `connectivity` 和页面顶部展示本次探测结果。`--strict-preflight` 在探测失败时退出，`--no-preflight` 可跳过探测。Mock 模式跳过网络，探测本身也只查询模型列表。

重试由驱动管理，SDK 的自动重试保持关闭。`LLM_MAX_RETRIES` 默认 2，`LLM_RETRY_BASE_DELAY_SEC` 默认 0.5，`LLM_RETRY_MAX_DELAY_SEC` 默认 4。连接中断、超时、429 和 5xx 等瞬态故障可重试。认证失败、证书验证失败和普通 400 立即结束。每次等待前写入 `LLM_RETRY`，终止进程可立即取消退避。最终失败写入 `LLM_ERROR:<类别>` 和结构化 `ERROR` 事件。

诊断使用固定消息，从异常链提取错误类别和 HTTP 状态。端点只记录协议、主机和端口。代理凭据以 `***` 显示，异常正文、认证头和 Key 不进入诊断记录。服务商若已经接收超时或中断的请求，重试可能产生额外费用。系统只记账收到并结算的响应。

## 进程权限和执行后端

```powershell
.\.venv\Scripts\python.exe -m mini_agent_os.shell --mock --db wo08-permissions.db --workspace workspaces/wo08-permissions
```

在 Shell 执行 `submit "WO08 permission demo" --deny exec_python`，用 `logs PID` 查看 `PERMISSION_DENIED`，随后可回复模拟脚本的人工提问。Web 提交表单的 **Process permissions** 提供同样的限制，检视器列出被关闭的权限。Python 和 REST 提交接口接受 `permissions`，只需填要修改的能力。

- 六项能力为 `fs_read`、`fs_write`、`exec_python`、`spawn`、`ipc`、`file_share`。老任务和未传初始权限的根任务默认允许六项能力。所需能力由注册工具声明，审批前检查。读取共享文件同时要求 `file_share` 和 `fs_read`，导入同时要求 `file_share` 和 `fs_write`。
- 子进程默认继承父进程权限。派生时可关闭更多能力，显式申请父进程没有的能力在审批前返回 `PRIVILEGE_ESCALATION_DENIED`。SQLite 自动新增 `permissions_json` 列，旧行按全权限读取，新行保存权限快照。
- `--exec-backend subprocess` 为默认设置。经批准的宿主 Python 仍具有当前系统用户权限，系统调用授权约束的是网关。需要容器隔离时先在可信的本地 Docker 环境准备 `python:3.10-slim`，再用 `--exec-backend docker` 启动。可用 `--docker-image` 指定其他已准备的 Python 镜像。
- Docker 默认禁网、限制 256 MiB 内存、1 CPU 和 64 个进程，降低容器能力，仅挂载调用进程的工作区。通过 stdin 传代码，运行时禁止拉取镜像。超时或取消时按独立容器名执行 `docker rm -f`。需要 Docker CLI、可用的本地守护进程和镜像，离线验收以模拟执行器覆盖这些契约。

## 单实例数据库锁

打开磁盘数据库前获取同目录 `<db>.lock` 排他锁。锁文件写入宿主 PID 和启动时间，是否占用以操作系统锁为准。关库或进程退出后释放锁，文件可保留。使用同一数据库启动另一个 WO08 Shell 或 Web 会立即报告占用。`:memory:` 仍允许多个独立实例。WO07 及更早版本不持有此锁，升级时应先退出旧实例。

## 验收结果

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests/test_wo08_hardening.py
.\.venv\Scripts\python.exe -m pytest -q --tb=short
```

- **207 passed**，41.21 秒。原有 181 项零修改，新增 26 项。保留一条已有的 FastAPI / OpenTelemetry 弃用警告。
- 注入代理、DNS、证书、拒绝连接、超时、认证和限流错误，验证脱敏诊断和重试分类。确认等待重试时强杀会中止后续请求。
- 通过本机 HTTP 模拟模型服务验证真实 SDK 和 Web 启动链路。模型列表探测成功后，首次推理返回 503 并重试，无权限的 Python 调用在审批前拒绝，任务最终正常退出。本轮未调用 DeepSeek 生成。
- 使用独立的 Shell 和 Web 进程实测数据库占用提示，验证释放后可重新打开。旧库迁移用离线测试验证。Docker 使用模拟执行器验证安全参数、超时和取消清理、缺少 Docker 及守护进程不可用。未运行真实容器。
