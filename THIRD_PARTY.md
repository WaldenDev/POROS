# 第三方内容

代码导航使用 MIT 许可的 [Tree-sitter Python bindings](https://github.com/tree-sitter/py-tree-sitter) 及官方 Python、TypeScript / TSX、JavaScript / JSX grammar。借鉴 Aider 的仓库地图思路，未复制其实现，也未引入 Serena 或 codebase-memory-mcp。下载的公开仓库源码仅作为本地静态阅读缓存，不随 POROS 分发；源码的许可证仍归各原仓库。

POROS 使用 React、Vite、Three.js、react-force-graph-3d、d3-force-3d、Lucide、FastAPI、Pydantic 等依赖；版本由 `apps/web/pnpm-lock.yaml` 和 `apps/api/uv.lock` 固定，许可文件保留在各依赖发行包中。本文件不是完整许可证审计。

聊天 Markdown 渲染使用 [react-markdown](https://github.com/remarkjs/react-markdown) 与 [remark-gfm](https://github.com/remarkjs/remark-gfm)，均为 MIT 许可；不执行消息内原始 HTML，不自动加载外部图片。

公开源码不包含历史检索快照、私人对话或下载的项目材料。运行时展示的项目名称、头像、README 内容及商标归原作者所有；POROS 不声称拥有这些项目或获得作者背书，引用应保留原始 URL。

README 截图来自当前公开版本界面，展示 2026-11 留存的公开 GitHub 项目样本，包括 [LocalAI](https://github.com/mudler/LocalAI)、[AnythingLLM](https://github.com/Mintplex-Labs/anything-llm) 等。截图不是实时排行榜或本轮模型效果测评；项目名称、头像与描述仍归原作者。

首发导出不包含下载的 React Bits 源码目录，也不包含旧品牌素材、工作台或私人运行档案。POROS 的 MIT 许可证仅适用于自有代码，不为第三方内容重新授权。转载或二次分发第三方材料前，请查看原始项目的许可证；新增素材必须附来源及适用许可。
