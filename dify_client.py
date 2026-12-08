# -*- coding: utf-8 -*-
"""Dify 工作流 HTTP 客户端。

只依赖 httpx，不依赖 AstrBot，便于单独测试。
支持官方 Dify Cloud 与自建 Dify（任意域名 / 端口 / 路径前缀）。

协议要点：
- 运行工作流：POST {base}/workflows/run
  body: {"inputs": {...}, "response_mode": "streaming"|"blocking", "user": "..."}
- 查询运行结果：GET {base}/workflows/run/{workflow_run_id}
- streaming 返回 SSE，终态事件为 workflow_finished / error。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

logger = logging.getLogger(__name__)

DEFAULT_INPUT_KEY = "query"
DEFAULT_OUTPUT_KEY = "result"
DEFAULT_TIMEOUT_SECONDS = 600
DEFAULT_IDLE_TIMEOUT_SECONDS = 180

_VALID_MODES = ("auto", "streaming", "blocking")


class DifyConfigError(Exception):
    """配置错误（地址、密钥、工作流定义等）。"""


class RetryableError(Exception):
    """请求未被执行，可以安全重试（连接失败 / 429 / 503）。"""

    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class StreamingUnsupported(Exception):
    """服务端明确拒绝 streaming（400/404/405），任务未开始，可降级 blocking。"""


class AmbiguousSubmit(Exception):
    """5xx 等提交结果未知：任务可能已被受理，不可自动重试（避免双跑）。"""


# --------------------------------------------------------------------------- #
# 地址与配置
# --------------------------------------------------------------------------- #


def normalize_run_url(raw: str) -> str:
    """把用户填写的 Dify 地址规范化为 workflows/run 完整地址。

    支持：
        http://10.0.0.5:5001                  -> http://10.0.0.5:5001/v1/workflows/run
        http://10.0.0.5:5001/v1               -> http://10.0.0.5:5001/v1/workflows/run
        https://dify.example.com/dify/api/v1  -> .../dify/api/v1/workflows/run
        http://host/v1/workflows/run          -> 原样
        10.0.0.5:5001                         -> http://10.0.0.5:5001/v1/workflows/run
    """
    url = (raw or "").strip().strip('"').strip("'").strip()
    if not url:
        return ""
    if "://" not in url:
        url = "http://" + url
    url = url.rstrip("/")
    if url.endswith("/workflows/run"):
        return url
    if url.endswith("/workflows"):
        return url + "/run"
    if url.endswith("/v1"):
        return url + "/workflows/run"
    return url + "/v1/workflows/run"


def base_url_from_run_url(run_url: str) -> str:
    """从 .../workflows/run 反推查询接口所需的 base。"""
    url = (run_url or "").rstrip("/")
    suffix = "/workflows/run"
    if url.endswith(suffix):
        return url[: -len(suffix)]
    return url


def _as_int(value: Any, default: int, minimum: int = 1, maximum: int = 86400) -> int:
    try:
        n = int(float(value))
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, n))


def _as_float(value: Any, default: float, minimum: float = 0.5, maximum: float = 600.0) -> float:
    try:
        n = float(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, n))


@dataclass
class WorkflowSpec:
    """一个可调用的 Dify 工作流定义。"""

    name: str
    api_key: str
    run_url: str
    input_key: str = DEFAULT_INPUT_KEY
    output_key: str = DEFAULT_OUTPUT_KEY
    extra_inputs: dict[str, Any] = field(default_factory=dict)
    required_inputs: list[dict[str, Any]] = field(default_factory=list)
    description: str = ""
    response_mode: str = "auto"
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS

    @property
    def info_url_base(self) -> str:
        return base_url_from_run_url(self.run_url)

    def info_url(self, run_id: str) -> str:
        return f"{self.info_url_base}/workflows/run/{run_id}"


def _entries_from_raw(raw: Any) -> list[dict[str, Any]]:
    """把配置里的 workflows 解析为条目列表，兼容 JSON 字符串 / 数组 / 映射。"""
    if raw is None or raw == "":
        return []
    data = raw
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            raise DifyConfigError(
                f"workflows 不是合法 JSON：{e.msg}（第 {e.lineno} 行第 {e.colno} 列）"
            ) from e
    if isinstance(data, dict):
        # {"名称": {...}} 形式；也兼容单个工作流对象
        if any(k in data for k in ("name", "id", "api_key", "key", "base_url", "url", "run_url")):
            return [data]
        result = []
        for name, item in data.items():
            if not isinstance(item, dict):
                raise DifyConfigError(f"workflows 中「{name}」的值必须是对象")
            entry = dict(item)
            entry.setdefault("name", name)
            result.append(entry)
        return result
    if isinstance(data, list):
        result = []
        for i, item in enumerate(data):
            if not isinstance(item, dict):
                raise DifyConfigError(f"workflows 第 {i + 1} 项必须是对象")
            result.append(item)
        return result
    raise DifyConfigError("workflows 必须是 JSON 数组或对象")


def build_workflows(
    raw_workflows: Any,
    *,
    base_url: str = "",
    api_key: str = "",
    input_key: str = DEFAULT_INPUT_KEY,
    output_key: str = DEFAULT_OUTPUT_KEY,
    response_mode: str = "auto",
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
) -> list[WorkflowSpec]:
    """合并全局默认值与 workflows 列表，返回工作流定义。

    未配置 workflows 时，用全局 base_url + api_key 生成单个名为 default 的工作流。
    """
    entries = _entries_from_raw(raw_workflows)
    global_mode = (response_mode or "auto").strip().lower()
    if global_mode not in _VALID_MODES:
        global_mode = "auto"

    if not entries:
        if not (base_url or "").strip():
            raise DifyConfigError("未配置 base_url，也没有在 workflows 中为工作流指定地址")
        entries = [{}]

    specs: list[WorkflowSpec] = []
    seen: set[str] = set()
    for i, entry in enumerate(entries):
        name = str(entry.get("name") or entry.get("id") or "").strip()
        if not name:
            name = "default" if len(entries) == 1 else f"workflow{i + 1}"
        if name in seen:
            raise DifyConfigError(f"工作流名称重复：{name}")
        seen.add(name)

        entry_base = entry.get("base_url") or entry.get("url") or entry.get("address") or base_url
        entry_run_url = entry.get("run_url") or entry.get("endpoint") or ""
        run_url = normalize_run_url(entry_run_url or entry_base)
        if not run_url:
            raise DifyConfigError(f"工作流「{name}」未配置 base_url / run_url")

        key = str(entry.get("api_key") or entry.get("key") or entry.get("token") or api_key or "").strip()
        if key.lower().startswith("bearer "):
            key = key[7:].strip()
        if not key:
            raise DifyConfigError(f"工作流「{name}」未配置 api_key")

        mode = str(entry.get("response_mode") or global_mode).strip().lower()
        if mode not in _VALID_MODES:
            mode = global_mode

        extra = entry.get("extra_inputs") or entry.get("inputs") or {}
        if not isinstance(extra, dict):
            raise DifyConfigError(f"工作流「{name}」的 extra_inputs 必须是对象")

        specs.append(
            WorkflowSpec(
                name=name,
                api_key=key,
                run_url=run_url,
                input_key=str(entry.get("input_key") or entry.get("input") or input_key or DEFAULT_INPUT_KEY),
                output_key=str(entry.get("output_key") or output_key or DEFAULT_OUTPUT_KEY),
                extra_inputs=dict(extra),
                description=str(entry.get("description") or entry.get("desc") or "").strip(),
                response_mode=mode,
                timeout_seconds=_as_int(
                    entry.get("timeout_seconds"), _as_int(timeout_seconds, DEFAULT_TIMEOUT_SECONDS, 10, 86400), 10, 86400
                ),
            )
        )
    return specs


def pick_workflow(specs: list[WorkflowSpec], name: str | None = None) -> WorkflowSpec:
    """按名称选择工作流；未指定时返回第一个（默认工作流）。"""
    if not specs:
        raise DifyConfigError("没有可用的 Dify 工作流")
    wanted = (name or "").strip()
    if not wanted:
        return specs[0]
    for spec in specs:
        if spec.name == wanted:
            return spec
    for spec in specs:
        if spec.name.lower() == wanted.lower():
            return spec
    names = "、".join(s.name for s in specs)
    raise DifyConfigError(f"找不到工作流「{wanted}」，可用：{names}")


def describe_workflows(specs: list[WorkflowSpec]) -> str:
    """生成给人和 LLM 看的工作流清单。"""
    lines = []
    for i, spec in enumerate(specs, 1):
        desc = f"：{spec.description}" if spec.description else ""
        parts = []
        if spec.input_key:
            parts.append(f"主输入：{spec.input_key}")
        required = [
            item for item in spec.required_inputs if item.get("required", True)
        ]
        optional = [
            item for item in spec.required_inputs if not item.get("required", True)
        ]

        def render(items: list[dict[str, Any]]) -> str:
            values = []
            for item in items:
                name = str(item.get("name") or "").strip()
                note = str(item.get("description") or "").strip()
                values.append(f"{name}（{note}）" if note else name)
            return "、".join(values)

        if required:
            parts.append("必填参数：" + render(required))
        if optional:
            parts.append("可选参数：" + render(optional))
        suffix = f"（{'；'.join(parts)}）" if parts else ""
        lines.append(f"{i}. {spec.name}{desc}{suffix}")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# 客户端
# --------------------------------------------------------------------------- #


def _payload_error_snippet(resp: httpx.Response, limit: int = 200) -> str:
    try:
        text = resp.text or ""
    except Exception:
        return ""
    text = " ".join(text.split())
    return text[:limit]


def _extract_output(outputs: Any, output_key: str) -> Any:
    """按 output_key 取输出；支持 a.b 嵌套；找不到时退回整个 outputs。"""
    if not isinstance(outputs, dict):
        return outputs
    key = (output_key or "").strip()
    if key:
        if key in outputs:
            return outputs[key]
        cur: Any = outputs
        for part in key.split("."):
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            else:
                cur = None
                break
        if cur is not None:
            return cur
    if len(outputs) == 1:
        return next(iter(outputs.values()))
    return outputs


class DifyClient:
    """调用 Dify 工作流。

    run() 永远返回结果字典，不向上抛协议错误：
        {"ok": bool, "output": Any, "error": str, "workflow_run_id": str,
         "elapsed": float, "mode": "streaming"|"blocking", "note": str|None}
    """

    def __init__(
        self,
        *,
        max_retries: int = 2,
        poll_interval: float = 3.0,
        verify_ssl: bool = True,
        idle_timeout: int = DEFAULT_IDLE_TIMEOUT_SECONDS,
        debug: bool = False,
        trust_env: bool = True,
    ):
        self.max_retries = max(0, min(10, int(max_retries)))
        self.poll_interval = max(1.0, min(60.0, float(poll_interval)))
        self.verify_ssl = bool(verify_ssl)
        self.idle_timeout = _as_int(idle_timeout, DEFAULT_IDLE_TIMEOUT_SECONDS, 10, 3600)
        self.debug = bool(debug)
        # trust_env=False 时忽略 HTTP_PROXY/HTTPS_PROXY，直连内网自建 Dify
        self.trust_env = bool(trust_env)

    # -- public ------------------------------------------------------------ #

    async def run(
        self,
        spec: WorkflowSpec,
        inputs: dict[str, Any],
        user: str,
        *,
        response_mode: str | None = None,
    ) -> dict[str, Any]:
        mode = (response_mode or spec.response_mode or "auto").strip().lower()
        if mode not in _VALID_MODES:
            mode = "auto"
        deadline = time.monotonic() + spec.timeout_seconds
        started = time.monotonic()

        last_error = ""
        for attempt in range(self.max_retries + 1):
            try:
                if mode == "blocking":
                    result = await self._run_blocking(spec, inputs, user, deadline)
                else:
                    try:
                        result = await self._run_streaming(spec, inputs, user, deadline)
                    except StreamingUnsupported as e:
                        if mode == "auto":
                            logger.warning("Dify streaming 不可用，降级 blocking：%s", e)
                            result = await self._run_blocking(spec, inputs, user, deadline)
                            result["note"] = f"streaming 不可用，已降级 blocking：{e}"
                        else:
                            raise
                result["elapsed"] = round(time.monotonic() - started, 2)
                return result
            except RetryableError as e:
                last_error = str(e)
                if attempt >= self.max_retries:
                    break
                wait = e.retry_after or min(10.0 * (2**attempt), 60.0)
                logger.warning(
                    "Dify 请求可重试（第 %s/%s 次），%.0fs 后重试：%s",
                    attempt + 1,
                    self.max_retries,
                    wait,
                    e,
                )
                await asyncio.sleep(wait)
            except AmbiguousSubmit as e:
                return self._fail(
                    f"{e}；任务可能已在 Dify 后台开始执行，请先到 Dify 日志确认再重发（自动重试会双跑）",
                    started,
                    mode,
                )
            except httpx.HTTPError as e:
                return self._fail(f"网络错误：{type(e).__name__}: {e}", started, mode)

        return self._fail(
            f"平台持续限流/不可达，已重试 {self.max_retries} 次（任务确定未执行）：{last_error}",
            started,
            mode,
        )

    # -- streaming --------------------------------------------------------- #

    async def _run_streaming(
        self, spec: WorkflowSpec, inputs: dict[str, Any], user: str, deadline: float
    ) -> dict[str, Any]:
        headers = {
            "Authorization": f"Bearer {spec.api_key}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        }
        body = {"inputs": inputs, "response_mode": "streaming", "user": user}
        timeout = httpx.Timeout(
            connect=30.0, read=float(self.idle_timeout), write=30.0, pool=30.0
        )
        run_id: str | None = None

        if self.debug:
            logger.info("Dify streaming POST %s inputs=%s", spec.run_url, list(inputs))

        async with httpx.AsyncClient(
            timeout=timeout, verify=self.verify_ssl, trust_env=self.trust_env
        ) as client:
            try:
                async with client.stream(
                    "POST", spec.run_url, json=body, headers=headers
                ) as resp:
                    status = resp.status_code
                    if status in (429, 503):
                        text = await resp.aread()
                        retry_after = self._retry_after(resp)
                        raise RetryableError(
                            f"HTTP {status}：{_decode_snippet(text)}", retry_after
                        )
                    if status in (400, 404, 405):
                        text = await resp.aread()
                        raise StreamingUnsupported(
                            f"HTTP {status}：{_decode_snippet(text)}"
                        )
                    if status != 200:
                        text = await resp.aread()
                        raise AmbiguousSubmit(
                            f"提交返回 HTTP {status}：{_decode_snippet(text)}"
                        )

                    pending_event = ""
                    async for line in resp.aiter_lines():
                        if time.monotonic() > deadline:
                            if run_id:
                                return await self._poll(spec, run_id, deadline)
                            return self._fail(
                                f"等待超时（{spec.timeout_seconds}s），未收到工作流开始事件",
                                time.monotonic(),
                                "streaming",
                            )
                        line = (line or "").strip()
                        if not line or line.startswith(":"):
                            continue
                        if line.startswith("event:"):
                            pending_event = line[6:].strip()
                            continue
                        if not line.startswith("data:"):
                            continue
                        payload = line[5:].strip()
                        if not payload or payload == "[DONE]":
                            continue
                        try:
                            ev = json.loads(payload)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(ev, dict):
                            continue
                        data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
                        event = ev.get("event") or pending_event or ""
                        pending_event = ""

                        if event in (
                            "workflow_started",
                            "node_started",
                            "node_finished",
                            "node_execution",
                            "ping",
                            "text_chunk",
                        ):
                            run_id = (
                                ev.get("workflow_run_id")
                                or data.get("id")
                                or run_id
                            )
                            continue
                        if event == "workflow_finished":
                            run_id = (
                                ev.get("workflow_run_id")
                                or data.get("id")
                                or run_id
                            )
                            status_text = str(data.get("status") or "").lower()
                            if status_text and status_text != "succeeded":
                                return {
                                    "ok": False,
                                    "error": str(
                                        data.get("error")
                                        or f"工作流状态：{status_text}"
                                    ),
                                    "workflow_run_id": run_id,
                                    "output": None,
                                    "mode": "streaming",
                                }
                            outputs = data.get("outputs")
                            if outputs is None and isinstance(data.get("result"), dict):
                                outputs = data["result"]
                            return {
                                "ok": True,
                                "output": _extract_output(outputs, spec.output_key),
                                "error": "",
                                "workflow_run_id": run_id,
                                "mode": "streaming",
                            }
                        if event == "error":
                            return {
                                "ok": False,
                                "error": str(
                                    ev.get("message")
                                    or data.get("message")
                                    or data.get("error")
                                    or "Dify 返回 error 事件"
                                ),
                                "workflow_run_id": run_id,
                                "output": None,
                                "mode": "streaming",
                            }
            except (RetryableError, StreamingUnsupported, AmbiguousSubmit):
                raise
            except httpx.ReadTimeout:
                if run_id:
                    logger.info(
                        "Dify streaming 读超时，已有 run_id=%s，转轮询续等", run_id
                    )
                    return await self._poll(spec, run_id, deadline)
                raise RetryableError(
                    f"连接/读取超时（{self.idle_timeout}s 内无数据，任务未受理）"
                )
            except (httpx.ConnectError, httpx.ConnectTimeout) as e:
                raise RetryableError(f"无法连接 Dify：{type(e).__name__}: {e}")
            except (httpx.RemoteProtocolError, httpx.ReadError) as e:
                if run_id:
                    logger.info(
                        "Dify streaming 连接中断，已有 run_id=%s，转轮询续等", run_id
                    )
                    return await self._poll(spec, run_id, deadline)
                return self._fail(
                    f"streaming 连接中断且未拿到 run_id：{type(e).__name__}: {e}；"
                    "任务可能已在 Dify 运行，重发前先查后台",
                    time.monotonic(),
                    "streaming",
                )

        if run_id:
            return await self._poll(spec, run_id, deadline)
        return self._fail(
            "stream 提前结束，未收到 workflow_finished", time.monotonic(), "streaming"
        )

    # -- blocking ---------------------------------------------------------- #

    async def _run_blocking(
        self, spec: WorkflowSpec, inputs: dict[str, Any], user: str, deadline: float
    ) -> dict[str, Any]:
        headers = {
            "Authorization": f"Bearer {spec.api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        body = {"inputs": inputs, "response_mode": "blocking", "user": user}
        remaining = max(30.0, deadline - time.monotonic())
        timeout = httpx.Timeout(
            connect=30.0, read=remaining, write=30.0, pool=30.0
        )

        if self.debug:
            logger.info("Dify blocking POST %s inputs=%s", spec.run_url, list(inputs))

        async with httpx.AsyncClient(
            timeout=timeout, verify=self.verify_ssl, trust_env=self.trust_env
        ) as client:
            try:
                resp = await client.post(spec.run_url, json=body, headers=headers)
            except (httpx.ConnectError, httpx.ConnectTimeout) as e:
                raise RetryableError(f"无法连接 Dify：{type(e).__name__}: {e}")
            except httpx.ReadTimeout:
                return self._fail(
                    f"blocking 等待超时（{int(remaining)}s）；长流程请改用 response_mode=auto/streaming",
                    time.monotonic(),
                    "blocking",
                )

        status = resp.status_code
        if status in (429, 503):
            raise RetryableError(
                f"HTTP {status}：{_payload_error_snippet(resp)}", self._retry_after(resp)
            )
        if status != 200:
            hint = ""
            if status in (502, 504):
                hint = "（blocking 长请求常被网关掐断，建议 response_mode=auto/streaming）"
            return self._fail(
                f"HTTP {status}：{_payload_error_snippet(resp)}{hint}",
                time.monotonic(),
                "blocking",
            )

        content_type = (resp.headers.get("content-type") or "").lower()
        if "json" not in content_type:
            return self._fail(
                f"返回非 JSON（HTTP {status}，{content_type or '无 Content-Type'}）："
                f"{_payload_error_snippet(resp)}；通常是地址写错/被网关拦截",
                time.monotonic(),
                "blocking",
            )
        try:
            data = resp.json()
        except Exception as e:
            return self._fail(f"响应 JSON 解析失败：{e}", time.monotonic(), "blocking")

        payload = data.get("data") if isinstance(data, dict) and isinstance(data.get("data"), dict) else data
        if not isinstance(payload, dict):
            return self._fail("响应格式异常：缺少 data 对象", time.monotonic(), "blocking")

        run_id = payload.get("id")
        if not run_id and isinstance(data, dict):
            run_id = data.get("workflow_run_id")
        status_text = str(payload.get("status") or "").lower()
        if status_text and status_text != "succeeded":
            return {
                "ok": False,
                "error": str(payload.get("error") or f"工作流状态：{status_text}"),
                "workflow_run_id": run_id,
                "output": None,
                "mode": "blocking",
            }
        return {
            "ok": True,
            "output": _extract_output(payload.get("outputs"), spec.output_key),
            "error": "",
            "workflow_run_id": run_id,
            "mode": "blocking",
        }

    # -- polling ----------------------------------------------------------- #

    async def _poll(
        self, spec: WorkflowSpec, run_id: str, deadline: float
    ) -> dict[str, Any]:
        url = spec.info_url(run_id)
        headers = {"Authorization": f"Bearer {spec.api_key}"}
        last = "未知"
        async with httpx.AsyncClient(
            timeout=30.0, verify=self.verify_ssl, trust_env=self.trust_env
        ) as client:
            while time.monotonic() < deadline:
                try:
                    resp = await client.get(url, headers=headers)
                    if resp.status_code == 200:
                        data = resp.json()
                        payload = (
                            data.get("data")
                            if isinstance(data.get("data"), dict)
                            else data
                        )
                        status = str(payload.get("status") or "").lower()
                        if status == "succeeded":
                            return {
                                "ok": True,
                                "output": _extract_output(
                                    payload.get("outputs"), spec.output_key
                                ),
                                "error": "",
                                "workflow_run_id": run_id,
                                "mode": "streaming+poll",
                            }
                        if status in ("failed", "stopped"):
                            return {
                                "ok": False,
                                "error": str(
                                    payload.get("error") or f"工作流状态：{status}"
                                ),
                                "workflow_run_id": run_id,
                                "output": None,
                                "mode": "streaming+poll",
                            }
                        last = status or "running"
                    elif resp.status_code == 404:
                        return self._fail(
                            f"查询接口不可用（GET {url} 返回 404）；"
                            "streaming 已断开且无法续查，请到 Dify 后台确认结果",
                            time.monotonic(),
                            "streaming+poll",
                        )
                    else:
                        last = f"HTTP {resp.status_code}"
                except Exception as e:  # 查询失败继续等，任务仍在跑
                    last = f"{type(e).__name__}: {e}"
                await asyncio.sleep(self.poll_interval)

        return self._fail(
            f"轮询超时（{spec.timeout_seconds}s），workflow_run_id={run_id}，最后状态：{last}",
            time.monotonic(),
            "streaming+poll",
        )

    # -- helpers ----------------------------------------------------------- #

    @staticmethod
    def _retry_after(resp: httpx.Response) -> float | None:
        raw = resp.headers.get("Retry-After", "")
        try:
            return max(1.0, min(300.0, float(raw)))
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _fail(message: str, started: float, mode: str) -> dict[str, Any]:
        return {
            "ok": False,
            "error": message,
            "workflow_run_id": None,
            "output": None,
            "mode": mode,
            "elapsed": round(max(0.0, time.monotonic() - started), 2),
        }


def _decode_snippet(raw: bytes | str, limit: int = 200) -> str:
    if isinstance(raw, bytes):
        text = raw.decode("utf-8", "replace")
    else:
        text = raw
    return " ".join(text.split())[:limit]
