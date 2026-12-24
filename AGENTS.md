# 项目协作约定

- 保持 Windows 与 Python 3.10 兼容，按已确认的工单范围实现。
- 代码变更完成后，运行与变更相关的测试，再提交并同步两个远端。
- 优先推送 GitHub：`origin` = `https://github.com/Hermin19/MiniAgentOS.git`。
- 先尝试 GitHub，再推送 Gitee：`gitee` = `https://gitee.com/Heaven_Nine/mini-agent-os.git`；某个远端失败时仍检查另一个远端，并分别报告结果。
- 遇到认证、权限、网络或分支冲突问题及时告知用户，明确哪个远端尚未同步；不得擅自强制推送覆盖远端历史。
- 不提交虚拟环境、缓存、运行数据库、API Key 或其他凭据。
