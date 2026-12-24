# 工单验收索引

每份验收文档独立保存，对应当时交付的功能、复现步骤、测试结果和限制。项目背景和启动方式见 [项目 README](../README.md)。

| 工单 | 主要交付 | 专项测试 | 当时的全量基线 |
| --- | --- | ---: | ---: |
| <a id="wo01"></a>[WO01](WO01_ACCEPTANCE.md) | 进程、步进调度、SQLite 检查点、人工挂起恢复 | 19 | 19 |
| <a id="wo02"></a>[WO02](WO02_ACCEPTANCE.md) | 真实模型驱动、权限网关、文件和 Python 工具 | 63 | 82 |
| <a id="wo03"></a>[WO03](WO03_ACCEPTANCE.md) | 管理终端、进程强杀、持久化事件与多行粘贴修复 | 30 | 112 |
| <a id="wo04"></a>[WO04](WO04_ACCEPTANCE.md) | 父子进程、IPC 邮箱、上下文换页 | 20 | 132 |
| <a id="wo05"></a>[WO05](WO05_ACCEPTANCE.md) | Web 管理控制台、REST 与实时事件流 | 9 | 141 |
| <a id="wo06"></a>[WO06](WO06_ACCEPTANCE.md) | 阻塞等待、优先级老化、并发推理、树预算 | 23 | 164 |
| <a id="wo07"></a>[WO07](WO07_ACCEPTANCE.md) | 工作区开发工具、进程自省、跨进程文件授权与导入 | 17 | 181 |
| <a id="wo08"></a>[WO08](WO08_ACCEPTANCE.md) | 网络诊断与重试、进程权限、Docker 后端、数据库排他锁 | 26 | 207 |

WO03 的计数包含进入 WO04 前的终端粘贴修复。真实模型和 Docker 的实机验收范围分别记录在对应工单里。
