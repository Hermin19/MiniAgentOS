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

## 真实模型联调

使用用户确认的 `https://api.deepseek.com`、`deepseek-flash`、`json_object`。

首次运行遇到 `APIConnectionError`；公开端点恢复连通后重试成功。成功任务完成写入 `hello.txt`、读回文件、`sys_exit` 三步，最终为 `TERMINATED`，累计响应用量 **2539 Token**，结果为 `hello`。本次联调验证了 DeepSeek 的默认 JSON 模式；本地模型后端及真实服务的 `json_schema` 模式尚未实机验证，其请求构造已由离线 Mock SDK 测试覆盖。

复现：

```powershell
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m mini_agent_os.demo_live --env-file .env
```

## 保留边界

- 子进程拥有当前用户 OS 权限，环境过滤和工作目录不是容器级隔离。任意 Python 代码可访问宿主机文件和网络，必须经人工审批。
- Windows `taskkill` 能清理测试场景中的存活父子进程树；不承诺清理已脱离父 PID 的后代或随内核硬退出自动销毁所有子进程。
- I/O 崩溃恢复发出结果不确定观测，不自动重放工具；没有副作用 exactly-once 保证。
- CLI 管理终端、IPC 和上下文换页仍按 WO03 / WO04 排期。
- Coder 只创建本地提交；远程推送由用户在 PyCharm 完成。
