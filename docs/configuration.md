# 配置与排错

正常安装只需按 [README](../README.md#本地运行) 操作。本页用于修改已有配置或排查问题。

## API 配置

配置文件固定为 `apps/api/.env`。向导先检查必填项与 URL，再保存；无效输入不会写入，也不会破坏旧文件。不完整的配置可重新运行向导补齐。更换模型运行 `uv run --frozen python -m poros_api.setup --model`，保留 GitHub 及其他设置。修改后重启后端，环境变量优先于文件。

只填你使用的接口即可，不需要同时配置两家。

**Gemini：**

```dotenv
GITHUB_TOKEN=
POROS_LLM_PROVIDER=gemini
GEMINI_KEY=your-api-key
GEMINI_MODEL=your-model-id
```

**OpenAI-compatible Chat Completions：**

```dotenv
GITHUB_TOKEN=
POROS_LLM_PROVIDER=openai
POROS_OPENAI_BASE_URL=https://your-provider.example/v1
POROS_OPENAI_API_KEY=your-api-key
POROS_OPENAI_MODEL=your-model-id
```

Base URL 和模型名以供应商给出的值为准。URL 不要包含 `/chat/completions`；如果供应商要求 `/v1`，则保留。仅支持 Chat Completions，不是 Responses API。远程接口需要 HTTPS，本机接口可用 HTTP。

若供应商不支持 `response_format`，在 `.env` 加 `POROS_OPENAI_JSON_MODE=false`；模型仍须能按要求输出 JSON。兼容接口不代表所有模型都已实测。

GitHub token 可留空。若填写，仅需公开仓库只读访问，无需写入或管理权限。按 README 从 `apps/api` 启动时，数据库及材料缓存位于项目根目录 `data`（不是 `apps/api/data`）。升级前停止后端并备份整个 `data` 目录，以同时保留数据库、文档和源码缓存；不要只复制运行中的 SQLite 主文件。

## 常见问题

### GitHub token 快速配置

1. 登录 GitHub，打开 [创建 fine-grained token](https://github.com/settings/personal-access-tokens/new)。填写名称 `POROS local` 和有效期。
2. Repository access 选择 **Public repositories**，不增加写入、管理或私有仓库权限。
3. 生成后复制 token，粘贴到首次配置向导的 GitHub 提示处。token 按密码保管，不要发到聊天或 Issue。

已有配置、想补填或替换过期 token 时，在 `apps/api` 执行：

```bash
uv run --frozen python -m poros_api.setup --github
uv run --frozen python -m poros_api.setup --check-github
```

更新只修改 GitHub 字段，保留模型配置；之后重启后端。检查会请求 GitHub，但不会调用模型。返回 401 表示凭据无效或过期；不想配置可以留空使用限额较低的匿名查询。权限说明参见 [GitHub 官方文档](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens)。

### 故障排查

| 现象 | 处理 |
| --- | --- |
| 页面无法连接后端 | 确认后端终端仍在运行，打开 `http://127.0.0.1:8787/api/health` 检查 |
| 搜索或分析按钮锁定 | 检查是否在只读历史预览、固定范围研究或正在执行任务：返回当前进度或项目探索，等待当前任务结束 |
| 模型未配置 | 检查 `apps/api/.env`；在 `apps/api` 运行 `uv run --frozen python -m poros_api.setup --check`，然后重启后端 |
| 模型返回 401 / 403 | 核对 key 与模型调用权限 |
| 模型返回 400 / 404 | 核对 Base URL、模型名与 JSON 格式支持 |
| 429 / GitHub 请求失败 | 检查网络、额度和上游限流；匿名 GitHub 查询可配置只读 token |
| 端口被占用 | 关闭之前启动的同项目旧服务再运行，不要同时启动多份 |
| 部分材料整理失败 | 查看聊天中的实际错误与材料缺口；支持继续的暂停任务可点击继续，已完成内容会保留，缺失不代表项目能力差 |

配置检查不联网，只验证本地字段，不验证余额、权限或模型连通性。首次使用建议选有额度上限的独立 key；图谱分析会调用多次模型，项目没有账户级费用硬上限。

普通聊天的 10 个执行步骤不等于 10 次 API 请求，检索增强和材料整理可能内部调用模型。新建主动深挖按选中项目数分配本轮共享额度：`8 × 项目数 + 4` 次模型尝试（含重试），2个项目20次、7个项目60次；主 Agent 与子 Agent 共用，不是每个 Agent 各有一份额度。旧历史可能保留旧额度，以页面实际显示为准；点击继续开始下一轮额度。页面统计不换算成精确费用，以供应商账单为准。读取源码不会执行仓库代码，也不会安装其依赖。

临时模型故障默认最多补试 2 次，聊天执行记录会显示进度；认证和配置错误直接报出，不盲目重试。已有图谱和材料保留。可设置 `POROS_LLM_MAX_RETRIES=0` 关闭自动重试；默认重试时间预算为 180 秒，超过预算不再安排新请求。重试可能额外计费，详见 [重试规则与边界](model-reliability.md)。

## 非默认端口

通常不需要修改端口。必须更换时，后端地址通过 `apps/web/.env.local` 的 `VITE_API_BASE_URL` 设置，重启前端后生效。后端默认仅允许本机 `5177` / `5178` 前端来源；更换前端端口还需同步调整 `public_main.py` 的 CORS 配置。不要在 `VITE_*` 中填写密钥。
