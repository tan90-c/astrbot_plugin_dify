# -*- coding: utf-8 -*-
"""AstrBot Dify 工作流插件。

工作流走独立面板（WebUI 插件页 → Dify 工作流）配置，插件设置只保留开关与网络参数。

- 指令：/dify <内容>（可选 /dify 列表、/dify 帮助、/dify 工作流名 内容）
- LLM 工具：dify_list_workflows / dify_run_workflow
- 面板：views/workflow/（GET/POST /astrbot_plugin_dify/panel*）
- 支持 Dify Cloud 与自建 Dify（任意域名、端口、路径前缀）
"""

from __future__ import annotations

import json
import re
from typing import Any

from pydantic import Field
from pydantic.dataclasses import dataclass

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Plain
from astrbot.api.star import Context, Star, register
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.tool import FunctionTool, ToolExecResult
from astrbot.core.astr_agent_context import AstrAgentContext

try:  # AstrBot >= 4.30 推荐入口
    from astrbot.api.web import error_response, json_response, request
except ImportError:  # 旧版本 / 测试环境回退
    import json as _json

    from quart import Response as _QuartResponse
    from quart import request as _quart_request

    def json_response(data, status=200, **kwargs):
        return _QuartResponse(
            _json.dumps(data, ensure_ascii=False, default=str),
            status=status,
            mimetype="application/json",
        )

    def error_response(message, status_code=400, **kwargs):
        return json_response({"ok": False, "message": message}, status=status_code)

    class _RequestProxy:
        @property
        def method(self):
            return _quart_request.method

        @property
        def username(self):
            return None

        async def json(self, default=None):
            try:
                data = await _quart_request.get_json(silent=True)
            except Exception:
                data = None
            return default if data is None else data

    request = _RequestProxy()

from .dify_client import (
    DEFAULT_IDLE_TIMEOUT_SECONDS,
    DEFAULT_TIMEOUT_SECONDS,
    DifyClient,
    DifyConfigError,
    WorkflowSpec,
    describe_workflows,
    pick_workflow,
)
from .workflow_store import (
    PLUGIN_NAME,
    WorkflowStore,
    build_store_from_payload,
    default_settings,
    entry_to_spec,
    normalize_entry,
    public_store,
    store_from_legacy_config,
    store_to_specs,
)

PLUGIN_VERSION = "1.3.0"
PANEL_VIEW = "workflow"

_PLUGIN: "DifyPlugin | None" = None

_AT_MARK_RE = re.compile(r"\[[A-Za-z]+:[^\]]*\]")
_CMD_PREFIX_RE = re.compile(r"^[/!#]?\s*dify(?:@[^\s]+)?\s*", re.IGNORECASE)


# --------------------------------------------------------------------------- #
# 配置读取
# --------------------------------------------------------------------------- #


def _cfg(config: Any, key: str, default: Any = None) -> Any:
    if config is None:
        return default
    if isinstance(config, dict):
        return config.get(key, default)
    try:
        value = getattr(config, key)
    except AttributeError:
        return default
    return default if value is None else value


def _cfg_str(config: Any, key: str, default: str = "") -> str:
    value = _cfg(config, key, default)
    return str(value).strip() if value is not None else default


def _cfg_int(config: Any, key: str, default: int) -> int:
    try:
        return int(float(_cfg(config, key, default)))
    except (TypeError, ValueError):
        return default


def _cfg_bool(config: Any, key: str, default: bool = False) -> bool:
    value = _cfg(config, key, default)
    return _to_bool(value, default)


def _to_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on", "是")
    if value is None:
        return default
    return bool(value)


# --------------------------------------------------------------------------- #
# 事件工具
# --------------------------------------------------------------------------- #


def _event_text(event: AstrMessageEvent | None) -> str:
    """只拼接 Plain 组件文本，避开 [At:xxx] 标记。"""
    if event is None:
        return ""
    message_obj = getattr(event, "message_obj", None)
    chain = getattr(message_obj, "message", None) or getattr(message_obj, "chain", None) or []
    parts: list[str] = []
    for comp in chain:
        if isinstance(comp, Plain):
            parts.append(comp.text or "")
            continue
        text = getattr(comp, "text", None)
        if isinstance(text, str) and text:
            parts.append(text)
    text = "".join(parts).strip()
    if text:
        return text
    return (getattr(event, "message_str", "") or "").strip()


def _command_args(event: AstrMessageEvent) -> str:
    raw = (getattr(event, "message_str", "") or "").strip()
    if not raw:
        raw = _event_text(event)
    raw = _AT_MARK_RE.sub("", raw).strip()
    raw = _CMD_PREFIX_RE.sub("", raw, count=1).strip()
    return raw


def _event_from_context(context: Any) -> AstrMessageEvent | None:
    try:
        agent_ctx = getattr(context, "context", None)
        event = getattr(agent_ctx, "event", None) if agent_ctx is not None else None
        if event is None and agent_ctx is not None:
            event = getattr(getattr(agent_ctx, "context", None), "event", None)
        if event is None and agent_ctx is not None:
            extra = getattr(agent_ctx, "extra", None)
            if isinstance(extra, dict):
                event = extra.get("event")
        return event
    except Exception:
        return None


def _user_id(event: AstrMessageEvent | None) -> str:
    sid = ""
    if event is not None:
        try:
            sid = str(event.get_sender_id() or "")
        except Exception:
            sid = ""
        if not sid:
            sid = str(getattr(event, "unified_msg_origin", "") or "")
    if not sid:
        sid = "anonymous"
    return "astrbot:" + sid[:56]


# --------------------------------------------------------------------------- #
# 输出渲染
# --------------------------------------------------------------------------- #


def _render_value(value: Any) -> str:
    if value is None:
        return "（工作流没有返回内容）"
    if isinstance(value, str):
        return value
    if isinstance(value, (dict, list, tuple)):
        try:
            return json.dumps(value, ensure_ascii=False, indent=2)
        except (TypeError, ValueError):
            return str(value)
    return str(value)


def _hint_for_error(message: str) -> str:
    text = message or ""
    hints = []
    if " 401" in text or " 403" in text:
        hints.append("api_key 无效或未被授权")
    if " 404" in text:
        hints.append("地址不对：Dify 运行接口通常是 {base}/v1/workflows/run")
    if " 400" in text:
        hints.append("输入变量名/类型与 Dify 工作流不一致，检查输入变量与固定输入")
    if "Cannot connect" in text or "无法连接" in text:
        hints.append("自建 Dify 需保证 AstrBot 所在机器能访问该地址")
    return ("；提示：" + "；".join(hints)) if hints else ""


def _missing_required(spec: WorkflowSpec, inputs: dict[str, Any]) -> list[str]:
    """返回缺失的必填调用参数（按配置顺序）。"""
    missing: list[str] = []
    for item in spec.required_inputs:
        if not item.get("required", True):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        value = inputs.get(name)
        if value is None:
            missing.append(name)
        elif isinstance(value, str) and not value.strip():
            missing.append(name)
        elif isinstance(value, (list, dict)) and not value:
            missing.append(name)
    return missing


# --------------------------------------------------------------------------- #
# LLM 工具
# --------------------------------------------------------------------------- #


@dataclass
class DifyListWorkflowsTool(FunctionTool[AstrAgentContext]):
    """列出已配置的 Dify 工作流。"""

    name: str = "dify_list_workflows"
    description: str = (
        "列出当前 AstrBot 已配置的 Dify 工作流（名称、说明、主输入、必填/可选参数）。"
        "调用工作流前先调用它，确认要传哪些参数。"
    )
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {},
            "required": [],
        }
    )

    async def call(
        self, context: ContextWrapper[AstrAgentContext], **kwargs
    ) -> ToolExecResult:
        plugin = _PLUGIN
        if plugin is None:
            return "Dify 插件尚未初始化。"
        try:
            specs = plugin.get_specs()
        except DifyConfigError as e:
            return f"Dify 配置错误：{e}"
        if not specs:
            return "没有配置任何 Dify 工作流。请在 AstrBot 插件面板「Dify 工作流」中添加。"
        return "可用 Dify 工作流：\n" + describe_workflows(specs)


@dataclass
class DifyRunWorkflowTool(FunctionTool[AstrAgentContext]):
    """调用 Dify 工作流并返回结果。"""

    name: str = "dify_run_workflow"
    description: str = (
        "调用 Dify 工作流处理用户的请求并返回工作流输出。"
        "workflow 必填：先调用 dify_list_workflows 查看可用名称，再选择最合适的一个；"
        "text 填用户原始需求；"
        "inputs 用于传工作流参数：从用户消息中提取清单里的必填/可选参数，"
        "键名必须与 dify_list_workflows 返回的一致；缺少任何一个必填参数时不要调用，"
        "先向用户询问缺少的参数，拿到后再调用。"
        "工作流耗时可能较长，调用后耐心等待结果。"
    )
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "text": {
                    "type": "string",
                    "description": "用户的需求/待处理文本，会写入该工作流的文本输入变量。",
                },
                "workflow": {
                    "type": "string",
                    "description": "工作流名称（必填），必须与 dify_list_workflows 返回的名称完全一致。",
                },
                "inputs": {
                    "type": "object",
                    "description": (
                        "工作流参数，如 {\"role_id\": \"12345\", \"reason\": \"核对充值\"}。"
                        "必须覆盖 dify_list_workflows 列出的全部必填参数。"
                    ),
                    "additionalProperties": True,
                },
            },
            "required": ["text", "workflow"],
        }
    )

    async def call(
        self, context: ContextWrapper[AstrAgentContext], **kwargs
    ) -> ToolExecResult:
        plugin = _PLUGIN
        if plugin is None:
            return "Dify 插件尚未初始化。"
        text = str(kwargs.get("text") or "").strip()
        if not text:
            return "调用失败：text 不能为空。"
        workflow = str(kwargs.get("workflow") or "").strip()
        if not workflow:
            return "调用失败：请先调用 dify_list_workflows 选择工作流，并填写 workflow 名称。"
        inputs = kwargs.get("inputs")
        if inputs is not None and not isinstance(inputs, dict):
            return "调用失败：inputs 必须是对象。"
        event = _event_from_context(context)
        try:
            return await plugin.run_workflow(
                text=text,
                workflow=workflow or None,
                extra_inputs=inputs or None,
                event=event,
            )
        except DifyConfigError as e:
            return f"Dify 配置错误：{e}"
        except Exception as e:
            logger.exception("dify_run_workflow failed")
            return f"Dify 调用异常：{type(e).__name__}: {e}"


# --------------------------------------------------------------------------- #
# 插件主体
# --------------------------------------------------------------------------- #


@register(
    "dify",
    "TC130",
    "Dify 工作流接入：/dify 指令、LLM 工具与独立工作流面板，支持 Dify Cloud 与自建 Dify",
    PLUGIN_VERSION,
    "https://github.com/tan90-c/astrbot_plugin_dify",
)
class DifyPlugin(Star):
    def __init__(self, context: Context, config: Any = None):
        super().__init__(context)
        global _PLUGIN
        self.config = config or {}
        self.store = WorkflowStore()
        _PLUGIN = self

        self._migrate_legacy_config()
        self.client = self._build_client()
        self._tools: list[FunctionTool] = []

        if _cfg_bool(self.config, "llm_tool_enabled", True):
            tools = [DifyListWorkflowsTool(), DifyRunWorkflowTool()]
            self._tools = tools
            timeout = self._max_timeout()
            for tool in tools:
                try:
                    tool.execution_timeout = float(timeout + 60)
                except Exception:
                    pass
            try:
                self.context.add_llm_tools(*tools)
            except Exception:
                logger.exception("Dify 插件注册 LLM 工具失败")

        self._register_panel_api()

        logger.info(
            "Dify 插件已加载：工作流数=%s，面板=%s",
            self._safe_spec_count(),
            PANEL_VIEW,
        )

    def _refresh_tool_timeout(self) -> None:
        timeout = self._max_timeout()
        for tool in getattr(self, "_tools", []):
            try:
                tool.execution_timeout = float(timeout + 60)
            except Exception:
                pass

    # -- 面板注册 ---------------------------------------------------------- #

    def _register_panel_api(self) -> None:
        register_api = getattr(self.context, "register_web_api", None)
        if not callable(register_api):
            logger.warning("当前 AstrBot 版本不支持插件 Web API，面板不可用")
            return
        try:
            register_api(
                f"/{PLUGIN_NAME}/panel",
                self.panel_get,
                ["GET"],
                "读取 Dify 工作流配置",
            )
            register_api(
                f"/{PLUGIN_NAME}/panel/save",
                self.panel_save,
                ["POST"],
                "保存 Dify 工作流配置",
            )
            register_api(
                f"/{PLUGIN_NAME}/panel/test",
                self.panel_test,
                ["POST"],
                "测试 Dify 工作流",
            )
        except Exception:
            logger.exception("Dify 面板接口注册失败")

    async def panel_get(self):
        return json_response(public_store(self.store.load()))

    async def panel_save(self):
        payload = await request.json(default=None)
        try:
            existing = self.store.load()
            new_store = build_store_from_payload(payload, existing)
        except ValueError as e:
            return error_response(str(e), status_code=400)
        except Exception as e:
            logger.exception("Dify 面板保存校验失败")
            return error_response(f"校验失败：{e}", status_code=400)
        try:
            self.store.save(new_store)
        except Exception as e:
            logger.exception("Dify 面板保存文件失败")
            return error_response(f"保存失败：{e}", status_code=500)
        try:
            self.reload_config()
            self._refresh_tool_timeout()
        except Exception:
            logger.exception("Dify 保存后重建客户端失败")
        logger.info("Dify 面板已保存 %s 个工作流", len(new_store["workflows"]))
        return json_response({"saved": True, "count": len(new_store["workflows"])})

    async def panel_test(self):
        payload = await request.json(default=None)
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        raw = payload.get("workflow")
        if not isinstance(raw, dict):
            return error_response("缺少 workflow 对象", status_code=400)
        store = self.store.load()
        settings = store.get("settings") or default_settings()
        existing = {
            str(item.get("name")): item
            for item in store.get("workflows") or []
            if isinstance(item, dict) and item.get("name")
        }
        try:
            entry = normalize_entry(raw, existing=existing, settings=settings)
            spec = entry_to_spec(entry, settings)
        except (ValueError, DifyConfigError) as e:
            return error_response(str(e), status_code=400)
        if not spec.api_key:
            return error_response("请先填写 API Key 再测试", status_code=400)

        # 面板测试限时，避免一直转圈
        spec.timeout_seconds = min(spec.timeout_seconds, 120)
        raw_inputs = payload.get("inputs")
        if raw_inputs is not None and not isinstance(raw_inputs, dict):
            return error_response("inputs 必须是 JSON 对象", status_code=400)
        test_text = str(payload.get("test_text") or "你好").strip()[:2000]
        inputs = dict(spec.extra_inputs)
        if isinstance(raw_inputs, dict):
            for key, value in raw_inputs.items():
                inputs[str(key)] = value
        if spec.input_key and test_text:
            current = inputs.get(spec.input_key)
            if current is None or (isinstance(current, str) and not current.strip()):
                inputs[spec.input_key] = test_text
        missing = _missing_required(spec, inputs)
        if missing:
            return json_response(
                {
                    "ok": False,
                    "error": "缺少必填参数：" + "、".join(missing),
                    "elapsed": 0,
                }
            )

        try:
            result = await self.client.run(spec, inputs, "astrbot-panel-test")
        except Exception as e:
            logger.exception("Dify 面板测试异常")
            return json_response(
                {"ok": False, "error": f"{type(e).__name__}: {e}", "elapsed": 0}
            )

        if not result.get("ok"):
            return json_response(
                {
                    "ok": False,
                    "error": str(result.get("error") or "未知错误"),
                    "elapsed": result.get("elapsed", 0),
                    "mode": result.get("mode", ""),
                }
            )
        rendered = _render_value(result.get("output"))
        if len(rendered) > 4000:
            rendered = rendered[:4000] + "\n……（已截断）"
        return json_response(
            {
                "ok": True,
                "output": rendered,
                "elapsed": result.get("elapsed", 0),
                "mode": result.get("mode", ""),
            }
        )

    # -- 配置 -------------------------------------------------------------- #

    def _net(self, key: str, default: Any) -> Any:
        net = _cfg(self.config, "network", None)
        if net is not None:
            missing = object()
            value = _cfg(net, key, missing)
            if value is not missing:
                return value
        return _cfg(self.config, key, default)

    def _build_client(self) -> DifyClient:
        return DifyClient(
            max_retries=int(self._net("max_retries", 2) or 0),
            poll_interval=int(self._net("poll_interval_seconds", 3) or 3),
            verify_ssl=_to_bool(self._net("verify_ssl", True), True),
            idle_timeout=int(
                self._net("idle_timeout_seconds", DEFAULT_IDLE_TIMEOUT_SECONDS)
                or DEFAULT_IDLE_TIMEOUT_SECONDS
            ),
            debug=_to_bool(self._net("debug", False), False),
            trust_env=_to_bool(self._net("trust_env", True), True),
        )

    def reload_config(self) -> None:
        self.client = self._build_client()

    def _max_timeout(self) -> int:
        try:
            specs = self.get_specs()
        except Exception:
            return DEFAULT_TIMEOUT_SECONDS
        if not specs:
            return DEFAULT_TIMEOUT_SECONDS
        return max(spec.timeout_seconds for spec in specs)

    def _max_output_chars(self) -> int:
        settings = self.store.load().get("settings") or default_settings()
        try:
            return int(settings.get("max_output_chars", 4000))
        except (TypeError, ValueError):
            return 4000

    def _migrate_legacy_config(self) -> None:
        """1.0.0 把配置放在插件设置里；首次启动时搬到面板存储。"""
        try:
            if self.store.exists():
                return
            legacy = store_from_legacy_config(self.config)
            if not legacy.get("workflows"):
                return
            self.store.save(legacy)
            # 清空旧密钥，避免同一份 Key 在设置里重复留存
            changed = False
            for key in ("api_key", "base_url"):
                if _cfg(self.config, key):
                    try:
                        self.config[key] = ""
                        changed = True
                    except Exception:
                        pass
            if _cfg(self.config, "workflows"):
                try:
                    self.config["workflows"] = []
                    changed = True
                except Exception:
                    pass
            if changed:
                saver = getattr(self.config, "save_config_async", None)
                if callable(saver):
                    try:
                        # 插件初始化阶段不阻塞；保存失败也不影响迁移结果
                        import asyncio

                        asyncio.create_task(saver())
                    except Exception:
                        logger.warning("旧配置清理失败，可忽略", exc_info=True)
            logger.info("Dify 旧配置已迁移到面板存储：%s 个工作流", len(legacy["workflows"]))
        except Exception:
            logger.exception("Dify 旧配置迁移失败")

    def get_specs(self) -> list[WorkflowSpec]:
        """工作流来源：面板存储优先；文件不存在时兼容旧设置。"""
        if self.store.exists():
            return store_to_specs(self.store.load())
        legacy = store_from_legacy_config(self.config)
        if legacy.get("workflows"):
            return store_to_specs(legacy)
        return []

    def _safe_spec_count(self) -> str:
        try:
            return str(len(self.get_specs()))
        except Exception as e:
            return f"读取失败（{e}）"

    # -- 调用 -------------------------------------------------------------- #

    async def run_workflow(
        self,
        *,
        text: str,
        workflow: str | None = None,
        extra_inputs: dict[str, Any] | None = None,
        event: AstrMessageEvent | None = None,
    ) -> str:
        specs = self.get_specs()
        if not specs:
            return "还没有可用的 Dify 工作流，请先在插件面板「Dify 工作流」中添加。"
        if workflow:
            spec = pick_workflow(specs, workflow)
        elif len(specs) == 1:
            spec = specs[0]
        else:
            raise DifyConfigError(
                "请指定工作流名称（当前有多个工作流，不再使用默认工作流）"
            )
        inputs: dict[str, Any] = dict(spec.extra_inputs)
        explicit_main: Any = None
        if extra_inputs:
            for key, value in extra_inputs.items():
                key = str(key)
                if key == spec.input_key:
                    # LLM 明确提取出的主输入（如角色 ID）优先于整句 text
                    if value is not None and str(value).strip():
                        explicit_main = value
                    continue
                inputs[key] = value
        if spec.input_key:
            main_value = explicit_main if explicit_main is not None else text
            if main_value is not None and str(main_value).strip():
                inputs[spec.input_key] = main_value
        if not inputs:
            return f"Dify 工作流「{spec.name}」没有输入内容。"
        missing = _missing_required(spec, inputs)
        if missing:
            return (
                "缺少必填参数："
                + "、".join(missing)
                + "。请先向用户询问这些参数，拿到后再调用；不要用空值执行工作流。"
            )

        result = await self.client.run(spec, inputs, _user_id(event))
        if not result.get("ok"):
            message = str(result.get("error") or "未知错误")
            logger.warning("Dify 工作流「%s」失败：%s", spec.name, message)
            return f"Dify 工作流「{spec.name}」调用失败：{message}{_hint_for_error(message)}"

        rendered = _render_value(result.get("output"))
        max_chars = self._max_output_chars()
        if max_chars > 0 and len(rendered) > max_chars:
            rendered = (
                rendered[:max_chars]
                + f"\n……（输出过长已截断，共 {len(rendered)} 字符）"
            )
        return rendered

    # -- 指令 -------------------------------------------------------------- #

    @filter.command("dify")
    async def dify_command(self, event: AstrMessageEvent):
        """/dify <内容> | /dify 列表 | /dify 帮助 | /dify 工作流名 <内容>"""
        try:
            if not _cfg_bool(self.config, "command_enabled", True):
                result = event.plain_result("Dify 指令已关闭。")
                result.use_markdown(False)
                yield result
                return

            args = _command_args(event)
            if not args or args.lower() in ("help", "帮助", "?", "？"):
                result = event.plain_result(self._help_text())
                result.use_markdown(False)
                yield result
                return

            if args.lower() in ("list", "列表", "工作流"):
                try:
                    specs = self.get_specs()
                except DifyConfigError as e:
                    yield event.plain_result(f"Dify 配置错误：{e}")
                    return
                result = event.plain_result(
                    "可用 Dify 工作流：\n" + describe_workflows(specs)
                    if specs
                    else "还没有配置 Dify 工作流，请在 AstrBot 插件面板「Dify 工作流」中添加。"
                )
                result.use_markdown(False)
                yield result
                return

            specs = self.get_specs()
            if not specs:
                yield event.plain_result(
                    "还没有配置 Dify 工作流，请在 AstrBot 插件面板「Dify 工作流」中添加。"
                )
                return

            if len(specs) == 1:
                workflow, text = specs[0], args
                name_match = re.match(r"^(\S+)\s+([\s\S]+)$", args)
                if name_match and name_match.group(1).lower() == workflow.name.lower():
                    text = name_match.group(2).strip()
            else:
                try:
                    workflow, text = self._split_workflow_argument(specs, args)
                except DifyConfigError as e:
                    yield event.plain_result(f"Dify 配置错误：{e}")
                    return
                if workflow is None:
                    yield event.plain_result(
                        "请指定工作流名称，例如：/dify 工作流名 内容\n"
                        "可用："
                        + "、".join(s.name for s in specs)
                    )
                    return
            if not text:
                yield event.plain_result(
                    f"请在指令后输入内容，例如：/dify {workflow.name} 你要处理的内容"
                )
                return

            try:
                reply = await self.run_workflow(
                    text=text, workflow=workflow.name, event=event
                )
            except DifyConfigError as e:
                yield event.plain_result(f"Dify 配置错误：{e}")
                return
            result = event.plain_result(reply)
            result.use_markdown(False)
            yield result
        except Exception as e:
            logger.exception("Dify 指令处理失败")
            yield event.plain_result(f"Dify 指令处理异常：{type(e).__name__}: {e}")

    def _split_workflow_argument(
        self, specs: list[WorkflowSpec], args: str
    ) -> tuple[WorkflowSpec | None, str]:
        """支持 /dify 名称 内容、/dify -w 名称 内容；没有名称时返回 None。"""
        named = re.match(
            r'^(?:-w|--workflow)\s+(?:"([^"]+)"|(\S+))\s+([\s\S]+)$', args
        )
        if named:
            name = named.group(1) or named.group(2)
            spec = pick_workflow(specs, name)
            return spec, named.group(3).strip()

        first_match = re.match(r"^(\S+)\s+([\s\S]+)$", args)
        if first_match:
            first, rest = first_match.group(1), first_match.group(2)
            for spec in specs:
                if spec.name.lower() == first.lower():
                    return spec, rest.strip()

        return None, args.strip()

    def _help_text(self) -> str:
        try:
            specs = self.get_specs()
            count = f"已配置 {len(specs)} 个工作流。"
            names = "、".join(s.name for s in specs)
        except DifyConfigError as e:
            return f"Dify 配置错误：{e}"
        except Exception:
            count = ""
            names = ""
        lines = [
            "Dify 工作流用法：",
            "/dify <工作流名> <内容> —— 指定工作流",
            '/dify -w "<工作流名>" <内容> —— 显式指定工作流（名称含空格时加引号）',
            "/dify <内容> —— 只有一个工作流时可省略名称",
            "/dify 列表 —— 查看已配置工作流",
            "工作流在 AstrBot 插件面板「Dify 工作流」中配置。",
            count,
        ]
        if names:
            lines.append(f"当前工作流：{names}")
        return "\n".join(line for line in lines if line)
