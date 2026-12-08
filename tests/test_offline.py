# -*- coding: utf-8 -*-
"""离线端到端测试：用本地假 Dify 服务验证插件 HTTP 行为。

运行：
    .cowork-temp\\venv\\Scripts\\python.exe tests\\test_offline.py
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import sys
import tempfile
import threading
import types
import uuid
from dataclasses import field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Generic, TypeVar

ROOT = Path(__file__).resolve().parents[1]

# --------------------------------------------------------------------------- #
# AstrBot 桩（按真实源码签名）
# --------------------------------------------------------------------------- #

T = TypeVar("T")


def _install_astrbot_stubs() -> None:
    from pydantic.dataclasses import dataclass as pyd_dataclass

    @pyd_dataclass
    class FunctionTool(Generic[T]):
        name: str = ""
        description: str = ""
        parameters: dict = field(default_factory=dict)
        handler: Any = None
        handler_module_path: str | None = None
        active: bool = True
        is_background_task: bool = False
        execution_timeout: float | None = None

    class ContextWrapper:
        def __init__(self, context: Any = None):
            self.context = context

        @classmethod
        def __class_getitem__(cls, item):
            return cls

    class AstrAgentContext:
        def __init__(self, event: Any = None):
            self.event = event

    class Plain:
        def __init__(self, text: str = ""):
            self.text = text

    class AstrMessageEvent:
        pass

    class Star:
        def __init__(self, context: Any = None, config: Any = None):
            self.context = context

    class Context:
        def __init__(self):
            self.tools: list[Any] = []
            self.routes: list[Any] = []

        def add_llm_tools(self, *tools: Any) -> None:
            self.tools.extend(tools)

        def register_web_api(self, route, handler, methods, desc="") -> None:
            self.routes.append((route, handler, methods, desc))

    class StarTools:
        @staticmethod
        def get_data_dir(plugin_name: str | None = None):
            base = os.environ.get("DIFY_TEST_DATA_DIR") or str(ROOT / ".cowork-temp" / "test-data")
            path = Path(base)
            path.mkdir(parents=True, exist_ok=True)
            return path

    class Filter:
        @staticmethod
        def command(*args, **kwargs):
            def deco(func):
                return func

            return deco

        @staticmethod
        def on_decorating_result(*args, **kwargs):
            def deco(func):
                return func

            return deco

    def register(*args, **kwargs):
        def deco(cls):
            return cls

        return deco

    modules: dict[str, types.ModuleType] = {}

    def mod(name: str) -> types.ModuleType:
        m = types.ModuleType(name)
        m.__path__ = []  # type: ignore[attr-defined]
        modules[name] = m
        sys.modules[name] = m
        return m

    astrbot = mod("astrbot")
    api = mod("astrbot.api")
    api.logger = __import__("logging").getLogger("astrbot")
    api.AstrBotConfig = dict

    event_mod = mod("astrbot.api.event")
    event_mod.filter = Filter()
    event_mod.AstrMessageEvent = AstrMessageEvent

    star_mod = mod("astrbot.api.star")
    star_mod.Context = Context
    star_mod.Star = Star
    star_mod.register = register
    star_mod.StarTools = StarTools

    class FakeWebRequest:
        def __init__(self):
            self.payload: Any = None
            self.username = "tester"
            self.method = "POST"

        async def json(self, default=None):
            return self.payload if self.payload is not None else default

    web_mod = mod("astrbot.api.web")
    web_mod.request = FakeWebRequest()

    def json_response(data, status=200, **kwargs):
        return {"_status": status, "_json": data}

    def error_response(message, status_code=400, **kwargs):
        return {"_status": status_code, "_json": {"ok": False, "message": message}}

    web_mod.json_response = json_response
    web_mod.error_response = error_response

    comp_mod = mod("astrbot.api.message_components")
    comp_mod.Plain = Plain

    core = mod("astrbot.core")
    agent = mod("astrbot.core.agent")
    tool_mod = mod("astrbot.core.agent.tool")
    tool_mod.FunctionTool = FunctionTool
    tool_mod.ToolExecResult = str
    rc_mod = mod("astrbot.core.agent.run_context")
    rc_mod.ContextWrapper = ContextWrapper
    aac_mod = mod("astrbot.core.astr_agent_context")
    aac_mod.AstrAgentContext = AstrAgentContext

    astrbot.api = api  # type: ignore[attr-defined]
    astrbot.core = core  # type: ignore[attr-defined]
    api.event = event_mod  # type: ignore[attr-defined]
    api.star = star_mod  # type: ignore[attr-defined]
    api.web = web_mod  # type: ignore[attr-defined]
    api.message_components = comp_mod  # type: ignore[attr-defined]
    core.agent = agent  # type: ignore[attr-defined]
    agent.tool = tool_mod  # type: ignore[attr-defined]
    agent.run_context = rc_mod  # type: ignore[attr-defined]
    core.astr_agent_context = aac_mod  # type: ignore[attr-defined]


def _load_plugin() -> types.ModuleType:
    pkg = types.ModuleType("astrbot_plugin_dify")
    pkg.__path__ = [str(ROOT)]  # type: ignore[attr-defined]
    sys.modules["astrbot_plugin_dify"] = pkg
    spec = importlib.util.spec_from_file_location(
        "astrbot_plugin_dify.main", ROOT / "main.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["astrbot_plugin_dify.main"] = module
    spec.loader.exec_module(module)
    return module


# --------------------------------------------------------------------------- #
# 假 Dify 服务
# --------------------------------------------------------------------------- #


class DifyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    counts: dict[str, int] = {}

    def log_message(self, *args):  # 静音
        pass

    # -- helpers --------------------------------------------------------- #

    def _json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _sse(self, events: list[dict]) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        for ev in events:
            line = "data: " + json.dumps(ev, ensure_ascii=False) + "\n\n"
            self.wfile.write(line.encode("utf-8"))
            self.wfile.flush()

    def _scenario(self) -> str:
        path = self.path.split("?")[0]
        suffix = "/v1/workflows/run"
        if path.endswith(suffix):
            prefix = path[: -len(suffix)].strip("/")
            return prefix or "normal"
        return path.strip("/")

    def _ok_events(self, run_id: str, result: str) -> list[dict]:
        return [
            {"event": "workflow_started", "workflow_run_id": run_id, "data": {"id": run_id}},
            {"event": "node_started", "workflow_run_id": run_id, "data": {"id": "n1"}},
            {"event": "ping", "data": {}},
            {
                "event": "workflow_finished",
                "workflow_run_id": run_id,
                "data": {"id": run_id, "status": "succeeded", "outputs": {"result": result}},
            },
        ]

    # -- POST ------------------------------------------------------------ #

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("content-length") or 0)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            body = {}
        scenario = self._scenario()
        mode = body.get("response_mode") or "blocking"
        inputs = body.get("inputs") or {}
        query = str(inputs.get("query") or inputs.get("text") or "")

        if scenario == "slow" and mode == "streaming":
            self._sse(
                [
                    {
                        "event": "workflow_started",
                        "workflow_run_id": "run-slow-1",
                        "data": {"id": "run-slow-1"},
                    }
                ]
            )
            return

        if scenario == "nostream" and mode == "streaming":
            self._json(400, {"message": "streaming is not supported"})
            return

        if scenario == "fail":
            key = "fail"
            self.counts[key] = self.counts.get(key, 0) + 1
            if self.counts[key] == 1:
                payload = json.dumps({"message": "rate limited"}).encode("utf-8")
                self.send_response(429)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Retry-After", "1")
                self.end_headers()
                self.wfile.write(payload)
                return

        if scenario == "auth":
            self._json(401, {"message": "invalid api key"})
            return

        if scenario == "html":
            payload = b"<html><body>502 Bad Gateway</body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return

        if scenario == "error" and mode == "streaming":
            self._sse(
                [
                    {
                        "event": "workflow_finished",
                        "workflow_run_id": "run-error",
                        "data": {
                            "id": "run-error",
                            "status": "failed",
                            "error": "boom",
                            "outputs": {},
                        },
                    }
                ]
            )
            return

        result = f"回声:{query}"
        if mode == "streaming":
            run_id = "run-slow-1" if scenario == "slow" else "run-normal"
            self._sse(self._ok_events(run_id, result))
            return

        self._json(
            200,
            {
                "task_id": "task-1",
                "workflow_run_id": "run-blocking",
                "data": {
                    "id": "run-blocking",
                    "status": "succeeded",
                    "outputs": {"result": result},
                },
            },
        )

    # -- GET ------------------------------------------------------------- #

    def do_GET(self):  # noqa: N802
        path = self.path.split("?")[0]
        if path.endswith("/workflows/run/run-slow-1"):
            key = "poll"
            self.counts[key] = self.counts.get(key, 0) + 1
            if self.counts[key] < 3:
                self._json(200, {"id": "run-slow-1", "status": "running", "outputs": {}})
            else:
                self._json(
                    200,
                    {
                        "id": "run-slow-1",
                        "status": "succeeded",
                        "outputs": {"result": "慢任务完成"},
                    },
                )
            return
        self._json(404, {"message": "not found"})


# --------------------------------------------------------------------------- #
# 测试用事件
# --------------------------------------------------------------------------- #


class FakeResult:
    def __init__(self, text: str):
        self.chain = [SimpleNamespace(text=text)]
        self.markdown: bool | None = None

    def use_markdown(self, value: bool | None = True):
        self.markdown = value
        return self


class FakeEvent:
    def __init__(self, text: str, sender: str = "123456"):
        self.message_str = text
        self.message_obj = SimpleNamespace(message=[SimpleNamespace(text=text)])
        self.unified_msg_origin = f"aiocqhttp:FriendMessage:{sender}"
        self._sender = sender

    def plain_result(self, text: str) -> FakeResult:
        return FakeResult(text)

    def get_sender_id(self) -> str:
        return self._sender


class FakeStarContext:
    def __init__(self):
        self.tools: list[Any] = []
        self.routes: list[Any] = []

    def add_llm_tools(self, *tools: Any) -> None:
        self.tools.extend(tools)

    def register_web_api(self, route, handler, methods, desc=""):
        self.routes.append((route, handler, methods, desc))


# --------------------------------------------------------------------------- #
# 测试
# --------------------------------------------------------------------------- #


def check(cond: bool, message: str) -> None:
    if not cond:
        raise AssertionError(message)


def test_normalize(plugin: types.ModuleType) -> None:
    norm = plugin.normalize_run_url
    check(norm("http://10.0.0.5:5001") == "http://10.0.0.5:5001/v1/workflows/run", "补 /v1")
    check(
        norm("http://10.0.0.5:5001/v1/") == "http://10.0.0.5:5001/v1/workflows/run",
        "带 /v1 与尾斜杠",
    )
    check(
        norm("https://dify.example.com/dify/api/v1")
        == "https://dify.example.com/dify/api/v1/workflows/run",
        "自建路径前缀",
    )
    check(
        norm("http://host:80/v1/workflows/run") == "http://host:80/v1/workflows/run",
        "完整地址不变",
    )
    check(norm("10.0.0.5:5001") == "http://10.0.0.5:5001/v1/workflows/run", "缺协议")
    check(norm("") == "", "空地址")


def test_config(plugin: types.ModuleType) -> None:
    specs = plugin.build_workflows("", base_url="http://h:5001", api_key="app-1")
    check(len(specs) == 1 and specs[0].name == "default", "全局单工作流")
    check(specs[0].run_url == "http://h:5001/v1/workflows/run", "全局地址规范化")
    specs = plugin.build_workflows("", base_url="http://h:5001", api_key="Bearer app-2")
    check(specs[0].api_key == "app-2", "去除 Bearer 前缀")

    raw = json.dumps(
        [
            {
                "name": "角色查询",
                "description": "查角色",
                "api_key": "app-a",
                "base_url": "http://a:5001",
                "input_key": "role_id",
                "extra_inputs": {"server": "1"},
            },
            {
                "name": "b",
                "run_url": "http://b:5001/custom/v1/workflows/run",
                "api_key": "app-b",
                "output_key": "answer",
            },
        ],
        ensure_ascii=False,
    )
    specs = plugin.build_workflows(raw, input_key="query", output_key="result")
    check(len(specs) == 2, "多工作流")
    check(specs[0].input_key == "role_id" and specs[0].extra_inputs == {"server": "1"}, "逐项覆盖")
    check(specs[1].output_key == "answer", "输出字段覆盖")
    check(specs[1].run_url.endswith("/custom/v1/workflows/run"), "run_url 原样")

    for bad, label in [
        ("not json", "非法 JSON"),
        ("[]", "没有地址"),
    ]:
        try:
            plugin.build_workflows(bad)
        except plugin.DifyConfigError:
            pass
        else:
            raise AssertionError(f"{label} 未报错")

    try:
        plugin.build_workflows('[{"name":"a","api_key":"k","base_url":"http://x"},{"name":"a","api_key":"k","base_url":"http://x"}]')
    except plugin.DifyConfigError:
        pass
    else:
        raise AssertionError("重名未报错")


async def test_client(plugin: types.ModuleType, port: int) -> None:
    base = f"http://127.0.0.1:{port}"

    def spec(path: str, mode: str = "auto", timeout: int = 30) -> Any:
        return plugin.WorkflowSpec(
            name=path or "default",
            api_key="app-test",
            run_url=plugin.normalize_run_url(base + ("/" + path if path else "")),
            input_key="query",
            output_key="result",
            response_mode=mode,
            timeout_seconds=timeout,
        )

    client = plugin.DifyClient(max_retries=2, poll_interval=1, idle_timeout=10)

    r = await client.run(spec(""), {"query": "hi"}, "u1")
    check(r["ok"] and r["output"] == "回声:hi", f"streaming 正常：{r}")

    # 自建 Dify 路径前缀
    r = await client.run(spec("api"), {"query": "path"}, "u1")
    check(r["ok"] and r["output"] == "回声:path", f"路径前缀：{r}")

    # 断流后轮询续等
    r = await client.run(spec("slow"), {"query": "slow"}, "u1")
    check(r["ok"] and r["output"] == "慢任务完成", f"轮询续等：{r}")
    check(str(r["mode"]).startswith("streaming"), "轮询模式标记")

    # streaming 被拒 -> 自动降级 blocking
    r = await client.run(spec("nostream"), {"query": "fallback"}, "u1")
    check(r["ok"] and r["output"] == "回声:fallback", f"降级 blocking：{r}")
    check("降级" in (r.get("note") or ""), "降级提示")

    # 429 重试
    r = await client.run(spec("fail"), {"query": "retry"}, "u1")
    check(r["ok"] and r["output"] == "回声:retry", f"429 重试：{r}")

    # blocking 非 JSON（网关 HTML）
    r = await client.run(spec("html", "blocking"), {"query": "x"}, "u1")
    check(not r["ok"] and "非 JSON" in r["error"], f"非 JSON 检测：{r}")

    # 工作流失败
    r = await client.run(spec("error"), {"query": "x"}, "u1")
    check(not r["ok"] and r["error"] == "boom", f"工作流失败：{r}")

    # 401
    r = await client.run(spec("auth", "blocking"), {"query": "x"}, "u1")
    check(not r["ok"] and "401" in r["error"], f"401：{r}")

    # 超时时间可配置（不触发，验证字段生效）
    check(spec("", timeout=42).timeout_seconds == 42, "timeout 生效")

    # 内网自建 Dify：忽略系统代理直连
    saved = {k: os.environ.get(k) for k in ("NO_PROXY", "no_proxy")}
    for key in saved:
        os.environ.pop(key, None)
    os.environ["HTTP_PROXY"] = "http://127.0.0.1:9"
    os.environ["HTTPS_PROXY"] = "http://127.0.0.1:9"
    try:
        proxied = plugin.DifyClient(max_retries=0, trust_env=True)
        r = await proxied.run(spec(""), {"query": "代理"}, "u1")
        check(not r["ok"], "trust_env=True 时应走（不可用的）代理")

        direct = plugin.DifyClient(max_retries=0, trust_env=False)
        r = await direct.run(spec(""), {"query": "直连"}, "u1")
        check(r["ok"] and r["output"] == "回声:直连", f"trust_env=False 直连：{r}")
    finally:
        os.environ.pop("HTTP_PROXY", None)
        os.environ.pop("HTTPS_PROXY", None)
        for key, value in saved.items():
            if value is not None:
                os.environ[key] = value


def make_plugin(plugin: types.ModuleType, config: dict) -> tuple[Any, Any, Path]:
    (ROOT / ".cowork-temp").mkdir(parents=True, exist_ok=True)
    data_dir = Path(
        tempfile.mkdtemp(prefix="dify-test-", dir=str(ROOT / ".cowork-temp"))
    )
    os.environ["DIFY_TEST_DATA_DIR"] = str(data_dir)
    ctx = FakeStarContext()
    instance = plugin.DifyPlugin(ctx, config)
    return instance, ctx, data_dir


async def test_plugin(plugin: types.ModuleType, port: int) -> None:
    config = {
        "base_url": f"http://127.0.0.1:{port}",
        "api_key": "app-test",
        "input_key": "query",
        "output_key": "result",
        "response_mode": "auto",
        "timeout_seconds": 30,
        "poll_interval_seconds": 1,
        "idle_timeout_seconds": 10,
    }
    instance, ctx, data_dir = make_plugin(plugin, config)
    check(len(ctx.tools) == 2, "注册两个 LLM 工具")
    check((data_dir / "workflows.json").exists(), "旧配置已迁移到面板存储")
    check(instance.config.get("api_key") == "", "迁移后清空旧 api_key")
    check(len(instance.get_specs()) == 1, "迁移后可调用")

    # /dify 内容
    results = [r async for r in instance.dify_command(FakeEvent("/dify 你好"))]
    check(results and "回声:你好" in results[0].chain[0].text, "单工作流可省略名称")
    check(results[0].markdown is False, "强制纯文本")

    # /dify 帮助
    results = [r async for r in instance.dify_command(FakeEvent("/dify"))]
    check("用法" in results[0].chain[0].text, "帮助")

    # /dify 列表
    results = [r async for r in instance.dify_command(FakeEvent("/dify 列表"))]
    check("default" in results[0].chain[0].text, "列表")

    # At 标记 + 群消息
    results = [r async for r in instance.dify_command(FakeEvent("[At:qq_official] /dify 群里"))]
    check("回声:群里" in results[0].chain[0].text, "剥离 At 标记")

    # LLM 工具（此时 _PLUGIN 指向单工作流实例）
    tool = plugin.DifyRunWorkflowTool()
    tool_ctx = SimpleNamespace(context=SimpleNamespace(event=FakeEvent("x", sender="999")))
    out = await tool.call(tool_ctx, text="工具输入", workflow="default")
    check("回声:工具输入" in str(out), f"LLM 工具：{out}")

    list_tool = plugin.DifyListWorkflowsTool()
    listed = await list_tool.call(tool_ctx)
    check("default" in listed, "工具列表")

    # 多工作流按名称
    config2 = dict(config)
    config2["workflows"] = json.dumps(
        [
            {"name": "甲", "api_key": "app-a", "base_url": f"http://127.0.0.1:{port}", "input_key": "query"},
            {"name": "乙", "api_key": "app-b", "base_url": f"http://127.0.0.1:{port}/api", "input_key": "query"},
            {"name": "角色 查询", "api_key": "app-c", "base_url": f"http://127.0.0.1:{port}", "input_key": "query"},
        ],
        ensure_ascii=False,
    )
    instance2, _, _ = make_plugin(plugin, config2)
    results = [r async for r in instance2.dify_command(FakeEvent("/dify 乙 多工作流"))]
    check("回声:多工作流" in results[0].chain[0].text, f"指定工作流：{results[0].chain[0].text}")
    results = [r async for r in instance2.dify_command(FakeEvent("/dify -w 甲 指定"))]
    check("回声:指定" in results[0].chain[0].text, " -w 指定工作流")
    results = [r async for r in instance2.dify_command(FakeEvent('/dify -w "角色 查询" 带空格'))]
    check("回声:带空格" in results[0].chain[0].text, "-w 引号名称")
    results = [r async for r in instance2.dify_command(FakeEvent("/dify 没写工作流名"))]
    check("请指定工作流名称" in results[0].chain[0].text, "多工作流必须指定名称")

    # 配置错误提示
    bad, _, _ = make_plugin(plugin, {"base_url": "", "api_key": ""})
    results = [r async for r in bad.dify_command(FakeEvent("/dify 测试"))]
    check("还没有配置" in results[0].chain[0].text, "空配置提示")


async def test_panel(plugin: types.ModuleType, port: int) -> None:
    main_mod = sys.modules["astrbot_plugin_dify.main"]
    config = {
        "command_enabled": True,
        "llm_tool_enabled": True,
        "network": {
            "poll_interval_seconds": 1,
            "idle_timeout_seconds": 10,
        },
    }
    instance, ctx, data_dir = make_plugin(plugin, config)
    routes = [item[0] for item in ctx.routes]
    for route in (
        "/astrbot_plugin_dify/panel",
        "/astrbot_plugin_dify/panel/save",
        "/astrbot_plugin_dify/panel/test",
    ):
        check(route in routes, f"注册路由 {route}")

    got = await instance.panel_get()
    check(got["_status"] == 200 and got["_json"]["workflows"] == [], "初始空面板")

    # 缺少 API Key
    main_mod.request.payload = {
        "workflows": [{"name": "x", "base_url": f"http://127.0.0.1:{port}"}]
    }
    res = await instance.panel_save()
    check(res["_status"] == 400 and "API Key" in res["_json"]["message"], "缺 Key 报错")

    payload = {
        "settings": {"max_output_chars": 1000, "default_timeout_seconds": 30},
        "workflows": [
            {
                "name": "测试",
                "description": "面板保存",
                "base_url": f"http://127.0.0.1:{port}",
                "api_key": "app-panel",
                "input_key": "query",
                "output_key": "result",
                "response_mode": "auto",
                "timeout_seconds": 0,
                "extra_inputs": {},
                "enabled": True,
            }
        ],
    }
    main_mod.request.payload = payload
    res = await instance.panel_save()
    check(res["_status"] == 200 and res["_json"]["saved"], "保存成功")
    check((data_dir / "workflows.json").exists(), "写入面板存储")
    check(len(instance.get_specs()) == 1, "保存后立即可用")

    got = await instance.panel_get()
    wf = got["_json"]["workflows"][0]
    check(wf["api_key"] == "" and wf["has_api_key"], "面板不回传明文密钥")
    check("****" in wf["api_key_masked"], "密钥掩码")
    check("app-panel" not in json.dumps(got, ensure_ascii=False), "响应不含密钥原文")

    # 留空 Key + 改名：保留旧密钥
    payload2 = json.loads(json.dumps(payload))
    payload2["workflows"][0]["api_key"] = ""
    payload2["workflows"][0]["original_name"] = "测试"
    payload2["workflows"][0]["name"] = "测试改名"
    main_mod.request.payload = payload2
    res = await instance.panel_save()
    check(res["_status"] == 200, "改名保存成功")
    specs = instance.get_specs()
    check(specs[0].name == "测试改名" and specs[0].api_key == "app-panel", "改名保留密钥")

    # 面板测试
    main_mod.request.payload = {
        "workflow": payload2["workflows"][0],
        "test_text": "面板",
    }
    res = await instance.panel_test()
    check(res["_status"] == 200 and res["_json"]["ok"], f"面板测试：{res}")
    check("回声:面板" in res["_json"]["output"], "面板测试输出")

    # 指令走面板存储
    results = [r async for r in instance.dify_command(FakeEvent("/dify 面板指令"))]
    check("回声:面板指令" in results[0].chain[0].text, "指令使用面板工作流")

    # 重名
    duplicated = json.loads(json.dumps(payload2))
    duplicated["workflows"].append(dict(duplicated["workflows"][0]))
    main_mod.request.payload = duplicated
    res = await instance.panel_save()
    check(res["_status"] == 400 and "重复" in res["_json"]["message"], "重名拒绝")

    # 非法 JSON 固定输入
    bad_extra = json.loads(json.dumps(payload2))
    bad_extra["workflows"][0]["extra_inputs"] = "{bad"
    main_mod.request.payload = bad_extra
    res = await instance.panel_save()
    check(res["_status"] == 400 and "JSON" in res["_json"]["message"], "非法固定输入拒绝")

    # 停用的草稿允许暂不填 Key
    draft = json.loads(json.dumps(payload2))
    draft["workflows"].append(
        {
            "name": "草稿",
            "base_url": f"http://127.0.0.1:{port}",
            "input_key": "query",
            "enabled": False,
        }
    )
    main_mod.request.payload = draft
    res = await instance.panel_save()
    check(res["_status"] == 200, f"停用草稿可保存：{res}")
    check(len(instance.get_specs()) == 1, "停用草稿不参与调用")

    main_mod.request.payload = {"workflow": draft["workflows"][-1], "test_text": "x"}
    res = await instance.panel_test()
    check(res["_status"] == 400 and "API Key" in res["_json"]["message"], "无 Key 测试拒绝")


async def test_input_merge(plugin: types.ModuleType) -> None:
    """LLM 提取出的主输入（role_id）必须优先于整句 text。"""

    class CaptureClient:
        def __init__(self):
            self.calls = []

        async def run(self, spec, inputs, user, **kwargs):
            self.calls.append(dict(inputs))
            return {
                "ok": True,
                "output": "ok",
                "error": "",
                "workflow_run_id": None,
                "mode": "test",
                "elapsed": 0,
            }

    instance, _, _ = make_plugin(plugin, {})
    instance.store.save(
        {
            "version": 1,
            "settings": {"max_output_chars": 4000, "default_timeout_seconds": 30},
            "workflows": [
                {
                    "name": "画像",
                    "base_url": "",
                    "run_url": "http://127.0.0.1:1/v1/workflows/run",
                    "api_key": "app-test",
                    "input_key": "role_id",
                    "output_key": "result",
                    "response_mode": "auto",
                    "timeout_seconds": 30,
                    "extra_inputs": {
                        "labels": "role_name,role_url,role_prepaid,role_score_last_all",
                        "pid": "nsh",
                    },
                    "enabled": True,
                }
            ],
        }
    )
    capture = CaptureClient()
    instance.client = capture

    await instance.run_workflow(
        text="查询角色 9780324701301 的画像",
        workflow="画像",
        extra_inputs={"role_id": "9780324701301"},
    )
    sent = capture.calls[-1]
    check(sent.get("role_id") == "9780324701301", f"显式 role_id 优先：{sent}")
    check(sent.get("labels", "").startswith("role_name"), "固定 labels 传入")
    check(sent.get("pid") == "nsh", "固定 pid 传入")

    await instance.run_workflow(text="9780324701301", workflow="画像")
    check(capture.calls[-1].get("role_id") == "9780324701301", "无显式输入时用 text")

    tool = plugin.DifyRunWorkflowTool()
    tool_ctx = SimpleNamespace(context=SimpleNamespace(event=FakeEvent("x", sender="999")))
    out = await tool.call(
        tool_ctx,
        text="查询角色 9780324701301 的画像",
        workflow="画像",
        inputs={"role_id": "9780324701301"},
    )
    check(out == "ok", f"工具调用成功：{out}")
    check(capture.calls[-1].get("role_id") == "9780324701301", "工具路径显式输入优先")

    no_wf = await tool.call(tool_ctx, text="查询 123")
    check("请先调用 dify_list_workflows" in str(no_wf), "工具必须指定工作流")


async def test_required_inputs(plugin: types.ModuleType) -> None:
    """多个必填参数缺失时必须拒绝执行，并把缺失项告诉 LLM。"""

    class CaptureClient:
        def __init__(self):
            self.calls = []

        async def run(self, spec, inputs, user, **kwargs):
            self.calls.append(dict(inputs))
            return {
                "ok": True,
                "output": "ok",
                "error": "",
                "workflow_run_id": None,
                "mode": "test",
                "elapsed": 0,
            }

    instance, _, _ = make_plugin(plugin, {})
    workflow = {
        "name": "画像",
        "base_url": "",
        "run_url": "http://127.0.0.1:1/v1/workflows/run",
        "api_key": "app-test",
        "input_key": "",
        "output_key": "result",
        "response_mode": "auto",
        "timeout_seconds": 30,
        "extra_inputs": {},
        "required_inputs": [
            {"name": "role_id", "description": "角色 ID", "required": True},
            {"name": "reason", "description": "查询原因", "required": True},
        ],
        "enabled": True,
    }
    instance.store.save(
        {
            "version": 1,
            "settings": {"max_output_chars": 4000, "default_timeout_seconds": 30},
            "workflows": [workflow],
        }
    )
    capture = CaptureClient()
    instance.client = capture

    res = await instance.run_workflow(
        text="查询角色 123 的画像",
        workflow="画像",
        extra_inputs={"role_id": "123"},
    )
    check("缺少必填参数：reason" in res, f"缺 reason 拒绝：{res}")
    check(not capture.calls, "缺参数时不得执行")

    res = await instance.run_workflow(
        text="查询角色 123 的画像",
        workflow="画像",
        extra_inputs={"role_id": "123", "reason": "核对充值"},
    )
    check(res == "ok", f"参数齐全执行：{res}")
    check(capture.calls[-1].get("reason") == "核对充值", "reason 已传入")

    described = plugin.describe_workflows(instance.get_specs())
    check("必填参数" in described and "reason" in described, f"清单含必填参数：{described}")

    main_mod = sys.modules["astrbot_plugin_dify.main"]
    raw_workflow = dict(workflow)
    raw_workflow["api_key"] = ""
    main_mod.request.payload = {
        "workflow": raw_workflow,
        "test_text": "",
        "inputs": {"role_id": "123"},
    }
    result = await instance.panel_test()
    check(
        result["_json"].get("ok") is False
        and "reason" in result["_json"].get("error", ""),
        f"面板测试缺参数拒绝：{result}",
    )

    main_mod.request.payload["inputs"] = {"role_id": "123", "reason": "核对充值"}
    result = await instance.panel_test()
    check(result["_json"].get("ok") is True, f"面板测试参数齐全：{result}")


async def main() -> None:
    # 本机代理会拦截 127.0.0.1，测试直连
    for key in ("NO_PROXY", "no_proxy"):
        os.environ[key] = "127.0.0.1,localhost"
    _install_astrbot_stubs()
    plugin = _load_plugin()
    dc = sys.modules["astrbot_plugin_dify.dify_client"]
    plugin.normalize_run_url = dc.normalize_run_url
    plugin.build_workflows = dc.build_workflows
    plugin.DifyConfigError = dc.DifyConfigError
    plugin.WorkflowSpec = dc.WorkflowSpec
    plugin.DifyClient = dc.DifyClient

    server = ThreadingHTTPServer(("127.0.0.1", 0), DifyHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        test_normalize(plugin)
        test_config(plugin)
        await test_client(plugin, port)
        await test_plugin(plugin, port)
        await test_panel(plugin, port)
        await test_input_merge(plugin)
        await test_required_inputs(plugin)
        print("ALL TESTS PASSED")
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    asyncio.run(main())
