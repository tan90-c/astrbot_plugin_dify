# -*- coding: utf-8 -*-
"""AstrBot Dify 工作流插件。

把 Dify 工作流接入 AstrBot：
- 指令：/dify <内容>（可选 /dify 列表、/dify 帮助、/dify 工作流名 内容）
- LLM 工具：dify_list_workflows / dify_run_workflow
- 支持 Dify Cloud 与自建 Dify（任意域名、端口、路径前缀）

Dify 工作流 API 约定：
    POST {base}/workflows/run
    GET  {base}/workflows/run/{workflow_run_id}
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

from .dify_client import (
    DEFAULT_IDLE_TIMEOUT_SECONDS,
    DEFAULT_INPUT_KEY,
    DEFAULT_OUTPUT_KEY,
    DEFAULT_TIMEOUT_SECONDS,
    DifyClient,
    DifyConfigError,
    WorkflowSpec,
    build_workflows,
    describe_workflows,
    pick_workflow,
)

PLUGIN_NAME = "astrbot_plugin_dify"
PLUGIN_VERSION = "1.0.0"

# 插件实例，供 LLM 工具读取配置（AstrBot 工具实例不持有插件对象）
_PLUGIN: "DifyPlugin | None" = None

_AT_MARK_RE = re.compile(r"\[[A-Za-z]+:[^\]]*\]")
_CMD_PREFIX_RE = re.compile(r"^[/!#]?\s*dify(?:@[^\s]+)?\s*", re.IGNORECASE)


def _cfg(config: Any, key: str, default: Any = None) -> Any:
    """兼容 dict 与 AstrBotConfig 的配置读取。"""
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
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on", "是")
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
    """AstrBot 工具上下文 -> 当前消息事件。"""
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
        hints.append("输入变量名/类型与 Dify 工作流不一致，检查 input_key 与 extra_inputs")
    if "Cannot connect" in text or "无法连接" in text:
        hints.append("自建 Dify 需保证 AstrBot 所在机器能访问该地址")
    return ("；提示：" + "；".join(hints)) if hints else ""


# --------------------------------------------------------------------------- #
# LLM 工具
# --------------------------------------------------------------------------- #


@dataclass
class DifyListWorkflowsTool(FunctionTool[AstrAgentContext]):
    """列出已配置的 Dify 工作流。"""

    name: str = "dify_list_workflows"
    description: str = (
        "列出当前 AstrBot 已配置的 Dify 工作流（名称、说明、输入变量）。"
        "当用户想用 Dify 工作流处理任务但不确定有哪些工作流时先调用它。"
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
            return "没有配置任何 Dify 工作流。"
        return "可用 Dify 工作流：\n" + describe_workflows(specs)


@dataclass
class DifyRunWorkflowTool(FunctionTool[AstrAgentContext]):
    """调用 Dify 工作流并返回结果。"""

    name: str = "dify_run_workflow"
    description: str = (
        "调用 Dify 工作流处理用户的请求并返回工作流输出。"
        "text 填用户原始需求；workflow 可选，仅在存在多个工作流且用户指明了哪一个时填写；"
        "inputs 可选，用于补充工作流的其他输入变量（不要重复填 text 对应的输入变量）。"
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
                    "description": "工作流名称（可选）。仅在多工作流且用户指明时填写，否则用默认工作流。",
                },
                "inputs": {
                    "type": "object",
                    "description": "额外输入变量（可选），如 {\"server\": \"1\"}。",
                    "additionalProperties": True,
                },
            },
            "required": ["text"],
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
    "mod-maker",
    "Dify 工作流接入：/dify 指令与 LLM 工具，支持 Dify Cloud 与自建 Dify",
    PLUGIN_VERSION,
    "https://github.com/tan90-c/astrbot_plugin_dify",
)
class DifyPlugin(Star):
    def __init__(self, context: Context, config: Any = None):
        super().__init__(context)
        global _PLUGIN
        self.config = config or {}
        _PLUGIN = self
        self.client = self._build_client()

        if _cfg_bool(self.config, "llm_tool_enabled", True):
            tools = [DifyListWorkflowsTool(), DifyRunWorkflowTool()]
            timeout = self._default_timeout()
            for tool in tools:
                try:
                    tool.execution_timeout = float(timeout + 60)
                except Exception:
                    pass
            try:
                self.context.add_llm_tools(*tools)
            except Exception:
                logger.exception("Dify 插件注册 LLM 工具失败")

        logger.info(
            "Dify 插件已加载：base_url=%s，工作流数=%s",
            _cfg_str(self.config, "base_url", ""),
            self._safe_spec_count(),
        )

    # -- 配置 -------------------------------------------------------------- #

    def _default_timeout(self) -> int:
        value = _cfg_int(self.config, "timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
        return max(10, min(86400, value))

    def _build_client(self) -> DifyClient:
        return DifyClient(
            max_retries=_cfg_int(self.config, "max_retries", 2),
            poll_interval=_cfg_int(self.config, "poll_interval_seconds", 3),
            verify_ssl=_cfg_bool(self.config, "verify_ssl", True),
            idle_timeout=_cfg_int(
                self.config, "idle_timeout_seconds", DEFAULT_IDLE_TIMEOUT_SECONDS
            ),
            debug=_cfg_bool(self.config, "debug", False),
            trust_env=_cfg_bool(self.config, "trust_env", True),
        )

    def reload_config(self) -> None:
        self.client = self._build_client()

    def get_specs(self) -> list[WorkflowSpec]:
        workflows = _cfg(self.config, "workflows", [])
        specs = build_workflows(
            workflows,
            base_url=_cfg_str(self.config, "base_url", ""),
            api_key=_cfg_str(self.config, "api_key", ""),
            input_key=_cfg_str(self.config, "input_key", DEFAULT_INPUT_KEY) or DEFAULT_INPUT_KEY,
            output_key=_cfg_str(self.config, "output_key", DEFAULT_OUTPUT_KEY) or DEFAULT_OUTPUT_KEY,
            response_mode=_cfg_str(self.config, "response_mode", "auto") or "auto",
            timeout_seconds=self._default_timeout(),
        )
        if not specs:
            return []
        default_name = _cfg_str(self.config, "default_workflow", "")
        if default_name:
            spec = pick_workflow(specs, default_name)
            specs = [spec] + [s for s in specs if s is not spec]
        return specs

    def _safe_spec_count(self) -> str:
        try:
            return str(len(self.get_specs()))
        except DifyConfigError as e:
            return f"配置错误（{e}）"
        except Exception:
            return "未知"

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
        spec = pick_workflow(specs, workflow)
        inputs: dict[str, Any] = dict(spec.extra_inputs)
        if text:
            inputs[spec.input_key or DEFAULT_INPUT_KEY] = text
        if extra_inputs:
            for key, value in extra_inputs.items():
                if str(key) == (spec.input_key or DEFAULT_INPUT_KEY):
                    continue  # text 优先
                inputs[str(key)] = value
        if not inputs:
            return f"Dify 工作流「{spec.name}」没有输入内容。"

        result = await self.client.run(spec, inputs, _user_id(event))
        if not result.get("ok"):
            message = str(result.get("error") or "未知错误")
            logger.warning("Dify 工作流「%s」失败：%s", spec.name, message)
            return f"Dify 工作流「{spec.name}」调用失败：{message}{_hint_for_error(message)}"

        rendered = _render_value(result.get("output"))
        max_chars = _cfg_int(self.config, "max_output_chars", 4000)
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
                    else "还没有配置 Dify 工作流。"
                )
                result.use_markdown(False)
                yield result
                return

            try:
                specs = self.get_specs()
            except DifyConfigError as e:
                yield event.plain_result(f"Dify 配置错误：{e}")
                return
            if not specs:
                yield event.plain_result("还没有配置 Dify 工作流，请先在插件配置中填写。")
                return

            workflow, text = self._split_workflow_argument(specs, args)
            if not text:
                result = event.plain_result(
                    f"请在指令后输入内容，例如：/dify {workflow.name} 你要处理的内容"
                )
                yield result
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
    ) -> tuple[WorkflowSpec, str]:
        """支持 /dify 名称 内容、/dify -w 名称 内容、/dify 内容。"""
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

        return pick_workflow(specs, None), args.strip()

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
            "/dify <内容> —— 用默认工作流处理",
            "/dify <工作流名> <内容> —— 指定工作流",
            '/dify -w "<工作流名>" <内容> —— 显式指定工作流（名称含空格时加引号）',
            "/dify 列表 —— 查看已配置工作流",
            count,
        ]
        if names:
            lines.append(f"当前工作流：{names}")
        return "\n".join(line for line in lines if line)
