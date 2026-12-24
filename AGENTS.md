# 项目协作约定

- 保持 Windows 与 Python 3.10 兼容，按已确认的工单范围实现。
- 代码变更完成后，运行与变更相关的测试，由 Coder 创建本地 Git 提交并报告提交号。
- 远程推送由用户在 PyCharm 中执行；Coder 不执行推送。远端为 GitHub 的 `origin`，不再使用 Gitee。
- 遇到认证、权限、网络或分支冲突问题及时告知用户，明确尚未同步的提交；不得擅自强制推送覆盖远端历史。
- 不提交虚拟环境、缓存、运行数据库、API Key 或其他凭据。
- 按工单将设计、复现步骤和验收结果分别写入 `docs/WOxx_ACCEPTANCE.md`，并更新 `docs/ACCEPTANCE.md` 的索引。根目录 README 用于介绍项目和快速上手。
