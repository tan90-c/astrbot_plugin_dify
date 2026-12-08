# astrbot_plugin_dify

把 **Dify 工作流**接入 AstrBot：既能用 `/dify` 指令直接调用，也能注册成 LLM 工具让大模型自己调用。

支持 **Dify Cloud** 与 **自建 Dify**（任意域名、端口、路径前缀、http/https）。
适用于 Dify 的 **Workflow（工作流）应用**，接口为 `POST /v1/workflows/run`；Chatflow / Chatbot 应用不走这个接口。

仓库：<https://github.com/tan90-c/astrbot_plugin_dify>

## 功能

- 指令调用：`/dify 内容`、`/dify 工作流名 内容`、`/dify 列表`
- LLM 工具：`dify_list_workflows`、`dify_run_workflow`
- 多工作流：一份配置里接多个 Dify 应用，每个可单独设地址、密钥、输入/输出变量
- 长流程友好：优先 SSE streaming；服务端不支持时自动降级 blocking；连接中断但已拿到 `workflow_run_id` 时自动转查询接口轮询续等，不重复提交
- 重试策略：连接失败 / 429 / 503 自动退避重试；提交阶段 5xx 结果未知时不重试，避免任务双跑
- 兼容自建地址：`http://10.0.0.5:5001`、`http://host:5001/v1`、`https://域名/dify`、完整 `.../v1/workflows/run` 均可

## 安装

1. 把整个 `astrbot_plugin_dify` 目录放到 AstrBot 的 `data/plugins/` 下。
2. 重启 AstrBot（未开 `ASTRBOT_RELOAD=1` 时热重载不生效）。
3. 在 WebUI → 插件配置中填写 Dify 地址与 API Key。

也可以在 AstrBot WebUI 的插件管理里直接用仓库地址安装：
`https://github.com/tan90-c/astrbot_plugin_dify`

依赖：`httpx`（AstrBot 自带）。Python 3.10+。

## 配置

### 单工作流（最简单）

| 配置项 | 说明 |
| --- | --- |
| `base_url` | Dify 地址。官方 `https://api.dify.ai`；自建 `http://IP:5001`。只填到 `/v1` 或不填 `/v1` 都行，插件会自动补 `/v1/workflows/run` |
| `api_key` | Dify 应用 → 访问 API → API 密钥（`app-` 开头） |
| `input_key` | 用户消息写入哪个输入变量，必须与 Dify「开始」节点变量名一致，默认 `query` |
| `output_key` | 从 `outputs` 取哪个字段回复，默认 `result`；找不到时返回整个 `outputs` |
| `response_mode` | `auto`（推荐）/ `streaming` / `blocking` |
| `timeout_seconds` | 单次最长等待秒数，默认 600 |
| `trust_env` | 是否读取系统代理环境变量；自建内网 Dify 遇到代理拦截时关闭 |

### 多工作流

`workflows` 填 JSON 数组，未填的字段继承全局配置：

```json
[
  {
    "name": "角色查询",
    "description": "输入角色 ID 查询角色信息",
    "api_key": "app-xxxxxxxx",
    "base_url": "http://10.0.0.5:5001",
    "input_key": "role_id",
    "output_key": "result",
    "extra_inputs": {"server": "1"}
  },
  {
    "name": "公告生成",
    "description": "把要点扩写成公告",
    "api_key": "app-yyyyyyyy",
    "run_url": "https://dify.example.com/dify/v1/workflows/run",
    "input_key": "content"
  }
]
```

字段说明：

- `name`：工作流名称，指令和 LLM 工具用它选择
- `description`：给人和大模型看的说明，建议填写
- `base_url` / `run_url`：二选一；`run_url` 直接填完整运行地址，优先级最高
- `api_key`：单独密钥；不填用全局
- `input_key` / `output_key` / `response_mode` / `timeout_seconds`：逐项覆盖全局
- `extra_inputs`：固定附加输入变量（如服务器编号、语言）

`default_workflow` 可指定默认工作流名称；留空用列表第一个。

## 使用

指令：

```
/dify 帮我查一下角色 12345
/dify 角色查询 12345
/dify -w "角色查询" 12345
/dify 列表
/dify 帮助
```

LLM 工具：开启 `llm_tool_enabled` 后，大模型在合适时会自动调用 `dify_run_workflow`，参数为 `text`（用户需求）、`workflow`（可选名称）、`inputs`（可选额外变量）。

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

3. 自签名 HTTPS 证书：关闭 `verify_ssl`。
4. 长工作流（>10 分钟）：把 `timeout_seconds` 调到 1800，保持 `response_mode=auto`；blocking 容易被网关 504 掐断。
5. 公司网络有代理时，访问内网 Dify 需把该地址加入 `NO_PROXY`，否则请求会走代理并失败。

## 常见错误

| 现象 | 原因 |
| --- | --- |
| `401 / 403` | `api_key` 错、过期或不是该应用的密钥 |
| `404` | 地址错；Dify 运行接口是 `{base}/v1/workflows/run` |
| `400` | 输入变量名/类型与 Dify「开始」节点不一致，检查 `input_key`、`extra_inputs` |
| `blocking 返回非 JSON` / `502/504` | 网关拦截或超时，改用 `auto`/`streaming`，并调大代理超时 |
| `stream 提前结束` | 代理缓冲/断流；插件会尝试用 `workflow_run_id` 轮询续等，仍失败请查 Dify 日志 |

## 测试

仓库内附带离线端到端测试（本地假 Dify 服务，覆盖 streaming、blocking、降级、轮询、429 重试、401、非 JSON、指令与 LLM 工具）：

```bash
python -m venv .venv
.venv/Scripts/pip install httpx pydantic
.venv/Scripts/python tests/test_offline.py
```

输出 `ALL TESTS PASSED` 即通过。

---

插件图标使用 Dify 官方 Logo（取自 [langgenius/dify](https://github.com/langgenius/dify) 仓库），仅用于标识本插件与 Dify 的集成关系。
