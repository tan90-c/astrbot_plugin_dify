# astrbot_plugin_dify

把 **Dify 工作流**接入 AstrBot。工作流在独立的插件面板里添加和管理，聊天里用 `/dify` 或让大模型自动调用。

支持 **Dify Cloud** 与 **自建 Dify**（任意域名、端口、路径前缀、http/https）。

仓库：<https://github.com/tan90-c/astrbot_plugin_dify>

## 功能

- 独立面板：添加、编辑、启用/停用、删除、逐个测试工作流
- 多工作流：每个工作流单独设置地址、API Key、输入/输出变量、响应模式
- 多参数：可定义多个调用参数（名称、说明、是否必填）；必填项缺失时不会执行，会先让用户补充
- 指令调用：`/dify 内容`、`/dify 工作流名 内容`、`/dify 列表`
- LLM 工具：`dify_list_workflows`、`dify_run_workflow`
- 长流程友好：优先 SSE streaming；服务端不支持时自动降级 blocking；断线但已拿到 `workflow_run_id` 时自动轮询续等，不重复提交
- 重试策略：连接失败 / 429 / 503 自动退避重试；提交阶段 5xx 结果未知时不重试，避免任务双跑
- 兼容自建地址：`http://10.0.0.5:5001`、`http://host:5001/v1`、`https://域名/dify`、完整 `.../v1/workflows/run` 均可

适用于 Dify 的 **Workflow（工作流）应用**，接口为 `POST /v1/workflows/run`；Chatflow / Chatbot 应用不走这个接口。

## 安装

1. 把整个 `astrbot_plugin_dify` 目录放到 AstrBot 的 `data/plugins/` 下。
2. 重启 AstrBot（未开 `ASTRBOT_RELOAD=1` 时热重载不生效）。
3. 打开 WebUI → 插件 → Dify 工作流接入 → 插件详情 → **Dify 工作流** 面板。

也可以在 AstrBot WebUI 的插件管理里直接用仓库地址安装：
`https://github.com/tan90-c/astrbot_plugin_dify`

> 插件面板依赖 AstrBot 的插件视图能力，建议使用较新的 4.x 版本；旧版本仍可使用 `/dify` 与 LLM 工具，但看不到面板。

## 面板

第一次打开是空列表，点「添加工作流」：

| 字段 | 说明 |
| --- | --- |
| 名称 | 工作流名称，指令和 LLM 工具用它选择 |
| 说明 | 给人和大模型看的用途说明，建议填写 |
| Dify 地址 | 官方 `https://api.dify.ai`；自建 `http://IP:5001`。只填到 `/v1` 或不填 `/v1` 都行，插件会自动补 `/v1/workflows/run` |
| API Key | Dify 应用 → 访问 API → API 密钥（`app-` 开头） |
| 输入变量 | 用户消息写入哪个输入变量，必须与 Dify「开始」节点变量名一致，默认 `query` |
| 输出变量 | 从 `outputs` 取哪个字段回复，默认 `result`；找不到时返回整个 `outputs` |
| 响应模式 | `auto`（推荐）/ `streaming` / `blocking` |
| 超时（秒） | 单个工作流的最长等待；0 表示使用全局默认值 |
| 高级选项 | 完整运行地址（优先级最高）、固定输入 JSON（如 `{"server": "1"}`） |

每个工作流有「测试」按钮：会真实执行一次工作流并显示输出/错误，测试输入默认「你好」，最长等 120 秒。

全局设置：默认超时、回复最大字符数。

所有工作流都由 LLM 按名称选择调用，没有“默认工作流”的概念。

**多参数工作流**

在「调用参数」里添加参数，例如：

- `role_id`，说明「角色 ID」，勾选必填
- `reason`，说明「查询原因」，勾选必填

「主输入变量」可以留空，让 LLM 从用户消息里提取这两个参数并放进 `inputs`。缺少任一必填项时，插件不会调用 Dify，而是返回「缺少必填参数：reason，请先向用户询问」，由 LLM 继续追问玩家。

面板「测试」里可以在「测试参数 JSON」中填 `{"role_id": "...", "reason": "..."}` 来验证多参数工作流。

面板顶部的「保存」才会写盘；有未保存修改时右上角会提示。删除也在保存后生效。

API Key 只保存在服务端，面板接口只返回掩码（如 `app-****ab12`）；已有 Key 时输入框留空表示不修改。

配置文件位置：`data/plugin_data/astrbot_plugin_dify/workflows.json`。

## 插件设置

插件设置里只保留：

- 启用 `/dify` 指令
- 注册为 LLM 工具
- 网络与高级设置（系统代理、SSL 校验、重试次数、轮询间隔、streaming 无数据超时、调试日志）

工作流本身全部在面板中管理。

从 1.0.0 升级时，旧设置里的 `base_url` / `api_key` / `workflows` 会在首次启动时自动迁移到面板，并清空旧 Key。

## 使用

指令：

```
/dify 角色查询 12345
/dify -w "角色 查询" 12345
/dify 列表
/dify 帮助
```

只有一个工作流时可以直接 `/dify 内容`，名称可省略。

LLM 工具：开启 `llm_tool_enabled` 后，大模型会先查工作流列表，再调用 `dify_run_workflow`，参数为 `text`（用户需求）、`workflow`（必填名称）、`inputs`（可选额外变量）。

## 自建 Dify 注意事项

1. 地址不要带 `/workflows/run` 之外的猜测路径；插件会自动补 `/v1/workflows/run`。若你的 Dify 挂在子路径（如 `https://example.com/dify`），直接填该地址即可。
2. 反向代理要关闭 SSE 缓冲，否则 streaming 会一直卡住直到结束：

```nginx
location /v1/workflows/run {
    proxy_pass http://127.0.0.1:5001;
    proxy_http_version 1.1;
    proxy_set_header Connection "";
    proxy_buffering off;
    proxy_cache off;
    proxy_read_timeout 1800s;
}
```

3. 自签名 HTTPS 证书：在插件设置 → 网络与高级设置里关闭「校验 HTTPS 证书」。
4. 长工作流（>10 分钟）：把该工作流的超时调到 1800，保持 `auto`；blocking 容易被网关 504 掐断。
5. 公司网络有代理时，访问内网 Dify 需把该地址加入 `NO_PROXY`，或在插件设置里关闭「使用系统代理环境变量」。

## 常见错误

| 现象 | 原因 |
| --- | --- |
| 面板不显示 | AstrBot 版本缺少插件视图能力，或插件未启用；先看插件加载日志 |
| `401 / 403` | API Key 错、过期或不是该应用的密钥 |
| `404` | 地址错；Dify 运行接口是 `{base}/v1/workflows/run` |
| `400` | 输入变量名/类型与 Dify「开始」节点不一致，检查输入变量与固定输入 |
| `blocking 返回非 JSON` / `502/504` | 网关拦截或超时，改用 `auto`/`streaming`，并调大代理超时 |
| `stream 提前结束` | 代理缓冲/断流；插件会尝试用 `workflow_run_id` 轮询续等，仍失败请查 Dify 日志 |

## 测试

仓库内附带离线端到端测试（本地假 Dify 服务 + 面板接口 + 存储校验）：

```bash
python -m venv .venv
.venv/Scripts/pip install httpx pydantic
.venv/Scripts/python tests/test_offline.py
```

输出 `ALL TESTS PASSED` 即通过。

---

插件图标使用 Dify 官方 Logo（取自 [langgenius/dify](https://github.com/langgenius/dify) 仓库），仅用于标识本插件与 Dify 的集成关系。
