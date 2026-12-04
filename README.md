<div align="center">

# POROS

### Find the connections. Explore what comes next.

用 AI 理解 GitHub 项目之间的关系，在图谱中寻找下一步的灵感。

[本地运行](#本地运行) · [配置帮助](docs/configuration.md) · [更新记录](CHANGELOG.md) · [MIT](LICENSE)

</div>

![POROS Explorer：图谱工作区与右侧探索对话](docs/assets/explorer.png)

*当前版本界面，使用历史公开项目样本展示；不是本轮实时检索结果，源码不附带示例会话。*

用一句话描述想找的项目，让 AI 搜索、阅读 README 并构建图谱；选出感兴趣的项目，再进入独立研究，比较设计、追问实现与可借鉴之处。

- **对话找项目**：自然语言检索与追问，复用已有候选，支持 Star、语言和更新时间筛选。
- **有依据地深挖**：选定 2–7 个项目，按需阅读文档与固定版本源码；关系附来源，推断不等于已验证的集成。
- **保存探索过程**：3D 图谱、多选聚焦、Markdown 对话；研究与主探索分开保存，历史可以只读预览。

这是一个持续开发中的 Alpha，尚未达到 v1 发布标准。一个 Python 后端加一个网页前端，使用你自己的模型 API；SQLite 自动保存会话与图谱，材料缓存也在本地，无需另行部署数据库。

## 本地运行

准备 [Node.js](https://nodejs.org/en/download) 22.13+、[pnpm](https://pnpm.io/installation) 11 和 [uv](https://docs.astral.sh/uv/getting-started/installation/)。uv 会管理 Python 环境，无需手动创建虚拟环境。

### 1. 下载并配置 API

```bash
git clone https://github.com/WaldenDev/POROS.git
cd POROS/apps/api
uv run --frozen python -m poros_api.setup
```

按提示选择 **Gemini** 或 **OpenAI-compatible**，填写 API key 和模型名；兼容接口还需填写供应商的 Base URL。GitHub token 可留空，填写后可提高查询限额。

配置会保存在 `apps/api/.env`，只需做一次。填错格式不会保存；已有完整配置保持不变，不完整配置可重新填写。更换模型时运行同一命令加 `--model`，不会改动其他设置，也不会发起付费请求。

没有 GitHub token？按 [三步配置说明](docs/configuration.md#github-token-快速配置) 创建公开仓库只读凭据，也可以先留空试用。

### 2. 启动后端和前端

在刚才的终端启动后端：

```bash
uv run --frozen uvicorn poros_api.public_main:app --host 127.0.0.1 --port 8787
```

另开一个终端，进入刚才克隆的 `POROS` 目录，然后运行：

```bash
cd apps/web
pnpm install --frozen-lockfile
pnpm dev
```

### 3. 打开页面

访问 **[http://127.0.0.1:5177/](http://127.0.0.1:5177/)**，在右侧聊天框描述需求，例如：“找几个能记住编码习惯的开源 coding agent”。也可以用顶部关键词搜索或「随便看看」。

找到感兴趣的项目后：

1. 在图谱或列表多选 2–7 个项目，点击「开始深挖」，进入固定范围的项目研究。
2. 在研究里继续提问、查看引用；要换项目，先返回项目探索，原研究仍会保留。
3. 点击「探索记录」重新打开探索或研究。查看旧版本只是预览；从旧图选择项目可以另开研究，不覆盖后来的记录。

以后使用只需启动这两个服务；没有更新依赖时无需重新安装。退出时在两个终端分别按 `Ctrl+C`。

## 使用须知

- 检索增强、README 分析和深挖都会消耗你自己的 API 额度。深挖由你主动启动，可停止后续执行，暂停后可继续；已经发出的请求无法撤回。
- 源码分析是静态阅读，不安装或执行目标项目，不保证覆盖整个仓库。模型可能遗漏或误解，来源链接不代表结论已经核实。
- 会话删除是永久删除，不提供撤销。升级前建议备份后端 `data` 目录；材料与聊天均保存在本机，不自动云同步。
- 密钥仅放在后端 `apps/api/.env`，不要上传或填入前端；修改后重启后端。
- 当前适合本机单用户使用，没有登录鉴权，请勿直接将后端开放到公网。

遇到问题见 [配置与排错](docs/configuration.md)，也欢迎提交 [Issue](https://github.com/WaldenDev/POROS/issues)。开发与测试见 [贡献说明](CONTRIBUTING.md)；第三方材料与依赖见 [许可说明](THIRD_PARTY.md)。
