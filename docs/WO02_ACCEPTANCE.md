# WO02 交付与验收记录

## 实现范围

- `OpenAICompatibleDriver` 使用官方 `AsyncOpenAI`，支持配置端点、Key、模型、超时及三种 JSON 模式。
- JSON 容错提取、格式错误观测反馈、实际 Token 用量统计及缺失用量估算。
- `SyscallGateway` 统一注册基础调用和文件/执行工具，使用严格参数模型及 L0/L1/L2 策略。
- 人工问答与权限审批分离；审批/拒绝可跨内核重启恢复，重复审批不会重复执行。
- 实际异步 `WAITING_IO` 调度及中断恢复观测；内核不直接导入 SDK 或文件/执行工具实现。
- PID 文件目录约束、读取截断、最小子进程环境、输出限长、Windows 超时进程树清理。
- 可选真实模型演示与 `.env.example`；测试不读取本地 Key、不发起真实模型请求。

## 本机验证结果

环境：Windows，Python 3.10.3，OpenAI SDK 2.54.0。

| 检查 | 结果 |
| --- | --- |
| 原 WO01 测试 | 19 项通过；`test_kernel.py` 与 `crash_worker.py` 未修改 |
| WO02 测试 | 63 项通过 |
| 全量测试 | **82 passed** |
| 可编辑安装 | `pip install -e ".[test]"` 成功 |
| 依赖一致性 | `pip check` 无冲突 |
| 凭据 | Key 保存在被忽略的 `.env`；源码、测试及提交不含真实 Key |

新增测试包含正常文件读写删除、路径穿越/盘符/UNC/ADS/设备名拦截、符号链接或 Windows junction 越权、读取及目录结果截断、子进程工作目录与环境过滤、输出截断、超时/取消清理、Windows 子进程树强杀、审批与拒绝的重启恢复、L1 切换、并发审批去重、I/O 调度让出、I/O 中断观测、三种请求模式、JSON 自纠与用量估算。

## 文件调用与审批

| 级别 | 本阶段的工具与策略 |
| --- | --- |
| L0 | `sys_noop`、`sys_exit`、`sys_read_file`、`sys_list_dir` 自动执行 |
| L1 | `sys_write_file` 默认放行，可用 `PermissionPolicy(require_l1_approval=True)` 要求审批 |
| L2 | `sys_delete_file`、`sys_exec_py` 等待审批，`sys_ask_human` 等待人工回复 |

文件工具只操作 PID 目录内的相对路径，默认读取上限 16 KiB、写入上限 1 MiB、目录列表上限 200 项。工具执行期间进程进入 `WAITING_IO`，其他任务仍可获调度。审批和问答分别使用 `approve_syscall` / `reject_syscall` 与 `resume_human`。

应用入口将工具注册到 `SyscallGateway`。当前版本可以通过 `register_tools(gateway, files, storage)` 一次注册全部工具。嵌入式使用 `Kernel(storage, driver)` 仍只注册基础调用。进程级权限见 [WO08](WO08_ACCEPTANCE.md)。

## 真实模型联调

使用用户确认的 `https://api.deepseek.com`、`deepseek-flash`、`json_object`。

首次运行遇到 `APIConnectionError`；公开端点恢复连通后重试成功。成功任务完成写入 `hello.txt`、读回文件、`sys_exit` 三步，最终为 `TERMINATED`，累计响应用量 **2539 Token**，结果为 `hello`。本次联调验证了 DeepSeek 的默认 JSON 模式；本地模型后端及真实服务的 `json_schema` 模式尚未实机验证，其请求构造已由离线 Mock SDK 测试覆盖。

在本地从 [配置样例](../.env.example) 创建 `.env`，填入自己的 Key。已有环境变量优先于 `--env-file`。兼容服务可以另设端点和模型 ID，并选择实际支持的 `json_object`、`json_schema` 或 `prompt_only`。代理和启动探测见 [WO08](WO08_ACCEPTANCE.md)。

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests/test_wo02.py
.\.venv\Scripts\python.exe -m mini_agent_os.demo_live --env-file .env
```

第一条命令离线运行，第二条连接配置的模型服务。真实演示默认最多 8 步、预算 20000 Token，可用 `--goal`、`--db`、`--workspace` 和 `--approve-writes` 调整。任务挂起时可用同一数据库和工作目录进入 [Shell](WO03_ACCEPTANCE.md) 接续审批。

## 保留边界

- 子进程拥有当前用户 OS 权限，环境过滤和工作目录不是容器级隔离。任意 Python 代码可访问宿主机文件和网络，必须经人工审批。
- Windows `taskkill` 能清理测试场景中的存活父子进程树；不承诺清理已脱离父 PID 的后代或随内核硬退出自动销毁所有子进程。
- I/O 崩溃恢复发出结果不确定观测，不自动重放工具；没有副作用 exactly-once 保证。
- 本阶段的执行方式为子进程。可选 Docker 后端在 [WO08](WO08_ACCEPTANCE.md) 引入。
