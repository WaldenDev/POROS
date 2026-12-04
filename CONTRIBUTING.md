# 参与 POROS

公开版围绕 Explorer：对话检索、项目材料、可追溯关系、图谱操作与固定范围研究。请先用 Issue 说明要解决的使用问题，再提交范围明确的 PR；大型功能先讨论。

## 本地检查

正常使用按 README 的本地运行步骤操作。公开版只有真实后端与 Explorer 入口，不包含开发快照、静态 demo 或旧工作台。

后端：在 `apps/api` 运行 `uv sync --frozen`，然后 `uv run python -m unittest discover -s tests -p 'test_*.py'`。核心检查覆盖配置、模型传输重试与数据库完整性。

前端：在 `apps/web` 运行 `pnpm install --frozen-lockfile`、`pnpm build`。

浏览器检查：在 `apps/web` 运行 `pnpm exec playwright install chromium`，再运行 `pnpm test:e2e`。测试独立构建页面并连接真实 Python 后端与临时数据库，验证桌面 / 窄屏启动、会话保存、刷新、重命名和缺模型提示。不拦截接口，不需要密钥，不访问 GitHub 或调用模型。

测试占用本机 `5178` / `8879`，端口被占用时会失败，不复用你的服务或数据库。CI 使用相同检查并审计锁定依赖；完整开发实验和历史运行材料不随公开源码分发。

## 提交边界

代码按职责组织：后端 `apps/api/poros_api/` 下的 `exploration` 负责找项目，`research` 负责固定项目研究，`knowledge` 管材料与关系，`sessions` 管过程记录，`infra` 管外部接入和存储基础。前端主页面在 `apps/web/src/explorer/`，图谱、聊天、项目资料和历史分别在 `graph`、`chat`、`projects`、`history`；专用样式和 hook 与组件就近维护。稳定启动入口不变，不为少量文件继续细分目录。

- 不提交 `.env`、token、数据库、个人路径、私人对话或运行日志。
- 不把旧工作台和未完成的实验模块带入公开版。
- 提交新关系策略时保留证据来源与缺失信息，避免将推断描述为事实。
- 历史预览不得写回当前进度；研究范围固定，追问与续跑不创建嵌套研究，也不能把主线候选混入研究。
- 第三方材料注明来源和许可，不将抓取内容重新标为 POROS 自有代码。
- API 配置只留在后端；测试使用 mock，不依赖贡献者的真实额度。

提交前确认你有权贡献相应内容。安全问题不要在公开 Issue 中附密钥或利用细节，参见 [安全说明](SECURITY.md)。
