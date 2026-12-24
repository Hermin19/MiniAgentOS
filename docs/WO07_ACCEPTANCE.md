# WO07 · 工作区开发工具、自省与跨进程文件交付

2026-12-24，Windows / Python 3.10.3。新增 11 个系统调用，Shell、Web、真实模型示例共用 [工具注册入口](../mini_agent_os/syscalls/registry.py)。没有新增依赖。此次验收只使用本地 Mock，不读取真实模型 Key，不调用外部模型。

## 复现

在项目根目录运行，测试使用临时工作区和独立数据库：

```powershell
# 父子进程交付、重启、第三方隔离
.\.venv\Scripts\python.exe -m pytest -q tests/test_wo07_tools.py -k child_delivery
# WO07 全部专项测试
.\.venv\Scripts\python.exe -m pytest -q tests/test_wo07_tools.py
# 全量回归
.\.venv\Scripts\python.exe -m pytest -q --tb=short
```

普通 `--mock` 和 `--mock --team` 沿用原脚本。下列步骤是 [交付测试](../tests/test_wo07_tools.py) 中的 Agent 调用流程，系统调用名不能直接当作 Shell 命令输入。

1. 父进程派生子进程并通过 `sys_wait_msg` 等待。子进程写入 `data/report.csv`，测试批准固定 Python 脚本生成含非 UTF-8 字节的二进制样本。
2. 子进程分别使用 `sys_share_file(path=..., target_pid=父PID)` 生成两个只读授权，再通过 `sys_send_msg` 发送实际返回的授权 ID。父进程收到邮件后挂起，关闭内核。
3. 用相同数据库和工作区重启。父进程列出收到的授权，用 `sys_read_shared_file` 预览 CSV，再用 `sys_import_shared_file` 将二进制文件复制到自己目录的 `results/image.bin`。第三方进程看不到这两项授权，即使知道 ID 也无法读取或导入。
4. 在保留数据库的实际任务中，可用 `show PID` 查看 `received_grants`，Web 检视器有授权时显示 **Received file grants**。用 `logs PID --tail 50` 查看授权方的 `FILE_SHARED` 和接收方的 `FILE_SHARE_READ`、`FILE_IMPORTED`。事件记录授权 ID 等元数据，不复制文件内容。

## 工具契约

| 调用 | 级别 | 行为与限制 |
| --- | --- | --- |
| `sys_mkdir` | L1 | 默认递归创建，目录已存在时成功，普通文件占位时返回 FILE_EXISTS。 |
| `sys_search_file` | L0 | 递归匹配文件和目录，支持 `src/**/*.py`。返回排序后的工作区相对路径 `paths` 和 `truncated`，默认 100 项，上限 200。 |
| `sys_grep` | L0 | 搜索文件或目录，默认区分大小写、按字面量匹配。可启用正则；非法表达式返回 INVALID_REGEX。跳过含 NUL 或超过 1 MiB 的文件，每行最多 300 字符，默认 50 条、上限 200。 |
| `sys_edit_file` | L1 | UTF-8 精确替换。未命中返回 MATCH_NOT_FOUND，多处命中返回 AMBIGUOUS_MATCH 和次数，显式启用 `replace_all` 才批量修改。 |
| `sys_apply_patch` | L1 | 单文件 Unified Diff，支持多段、零长度区间、CRLF 及末尾无换行标记。仅用 `path` 选择文件，补丁头不指定写入位置。校验行号、段长度、上下文和删除行后再替换。 |
| `sys_get_time` / `sys_get_process_info` | L0 | 读取可注入时钟的 UTC 时间；按调用者身份返回当前步已结算的 ACB、树预算、记忆页和未读邮件数量。 |
| `sys_share_file` | L1 | 只能将自己工作区中已存在的普通文件授权给另一个已存在的 PID，权限限定为 read。 |
| `sys_list_shared_files` / `sys_read_shared_file` | L0 | 只列出接收方自己的授权；按授权 ID 预览，默认最多 16 KiB，缺失和不属于本 PID 的授权统一拒绝。 |
| `sys_import_shared_file` | L1 | 原样复制最多 5 MiB，自动建父目录，默认拒绝覆盖。仅返回目标路径、字节数和授权等元数据。 |

## 数据与隔离边界

- 旧库增量创建 `file_grants` 和接收方索引。授权、调用者检查点和审计事件同事务提交。注入事件写入失败时，授权与观测一起回滚，订阅者不会收到成功通知。
- 授权绑定所有者的规范化相对路径，**不是内容快照**。同一路径更新后读取的是新内容，删除后读取失败。授权时及使用时都经过 FileSandbox，导入时另行检查接收方路径。递归遍历跳过链接和目录别名。重启时应保持数据库和工作区配对。
- 编辑、补丁和导入先写同目录临时文件再发布。编辑与补丁的输入输出文件默认上限为 1 MiB。文件系统操作与 SQLite 不能共同回滚，崩溃后仍按 `IO_INTERRUPTED` 核对现场。路径校验不替代操作系统级隔离，经批准的 Python 仍以宿主用户身份运行。
- 导入不会把文件字节写进模型上下文，发起系统调用和接收结果的模型推理仍计入预算。

## 验收结果

- 全量 **181 passed**，27.13 秒。WO01–06 原有 164 项零修改，WO07 新增 17 项。保留一条已有的 FastAPI / OpenTelemetry 弃用警告。
- 跨重启读取 CSV、导入 **1,280,000 字节**样本，逐字节一致。第三方 PID、越权路径、授权后外链替换、源文件删除、超限和默认禁止覆盖均通过验证。补丁后段不匹配时，原始 CRLF 文件逐字节不变。
- 使用 WO06 演示库只读备份升级：6 个进程、44 条消息、162 条事件、6 页记忆、4 封邮件全部逐行一致，新增授权表为空，外键检查通过。
- 另以本地 ASGI 客户端验证 Web 进程详情返回 1 条收到的授权，并核对 Shell 的 `show` 计数和 `logs` 事件。
