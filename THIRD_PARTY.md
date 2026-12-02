# 第三方内容

代码导航使用 MIT 许可的 [Tree-sitter Python bindings](https://github.com/tree-sitter/py-tree-sitter) 及官方 Python、TypeScript / TSX、JavaScript / JSX grammar。借鉴 Aider 的仓库地图思路，未复制其实现，也未引入 Serena 或 codebase-memory-mcp。下载的公开仓库源码仅作为本地静态阅读缓存，不随 POROS 分发；源码的许可证仍归各原仓库。

POROS 使用 React、Vite、Three.js、react-force-graph-3d、d3-force-3d、Lucide、FastAPI、Pydantic 等依赖；版本由 `apps/web/pnpm-lock.yaml` 和 `apps/api/uv.lock` 固定，许可文件保留在各依赖发行包中。本文件不是完整许可证审计。

聊天 Markdown 渲染使用 [react-markdown](https://github.com/remarkjs/react-markdown) 与 [remark-gfm](https://github.com/remarkjs/remark-gfm)，均为 MIT 许可；不执行消息内原始 HTML，不自动加载外部图片。

演示数据位于 `apps/web/src/explorer/debug/local-llm.json`，为 2026-11 留存的公开 GitHub 项目快照，包含项目描述、短原文摘录、来源链接与模型整理结果。项目名称、头像、README 内容及商标归原作者所有；POROS 不声称拥有这些项目或获得作者背书。引用应保留原始 URL，展示结果不是最新状态或质量排行。

首发导出不包含下载的 React Bits 源码目录，也不包含旧品牌素材、工作台或私人运行档案。POROS 的 MIT 许可证仅适用于自有代码，不为第三方内容重新授权。转载或二次分发第三方材料前，请查看原始项目的许可证；新增素材必须附来源及适用许可。
