# -*- coding: utf-8 -*-
"""Dify 工作流配置存储（面板专用）。

工作流不再放在插件设置里，而是保存在插件数据目录：
    data/plugin_data/astrbot_plugin_dify/workflows.json

文件结构：
    {
      "version": 1,
      "default_workflow": "",
      "settings": {"max_output_chars": 4000, "default_timeout_seconds": 600},
      "workflows": [
        {"name": "...", "description": "...", "base_url": "...", "run_url": "",
         "api_key": "...", "input_key": "query", "output_key": "result",
         "response_mode": "auto", "timeout_seconds": 0,
         "extra_inputs": {}, "enabled": true}
      ]
    }

API Key 只存在服务端文件里；面板接口返回掩码。
"""

from __future__ import annotations

import copy
import json
import os
import threading
from pathlib import Path
from typing import Any

from .dify_client import (
    DEFAULT_INPUT_KEY,
    DEFAULT_OUTPUT_KEY,
    DEFAULT_TIMEOUT_SECONDS,
    DifyConfigError,
    WorkflowSpec,
    normalize_run_url,
)

PLUGIN_NAME = "astrbot_plugin_dify"
STORE_FILENAME = "workflows.json"
STORE_VERSION = 1
VALID_MODES = ("auto", "streaming", "blocking")


def default_settings() -> dict[str, Any]:
    return {
        "max_output_chars": 4000,
        "default_timeout_seconds": DEFAULT_TIMEOUT_SECONDS,
    }


def default_store() -> dict[str, Any]:
    return {
        "version": STORE_VERSION,
        "default_workflow": "",
        "settings": default_settings(),
        "workflows": [],
    }


def resolve_data_dir(plugin_name: str = PLUGIN_NAME) -> Path:
    """优先用 AstrBot 的插件数据目录，失败时退回相对路径。"""
    try:
        from astrbot.api.star import StarTools

        return Path(StarTools.get_data_dir(plugin_name))
    except Exception:
        return Path("data") / "plugin_data" / plugin_name


def _clean_str(value: Any, limit: int = 500) -> str:
    text = str(value if value is not None else "").strip()
    return text[:limit]


def _clean_int(value: Any, default: int, low: int, high: int) -> int:
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def _clean_bool(value: Any, default: bool = True) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on", "是")
    if value is None:
        return default
    return bool(value)


def mask_api_key(key: str) -> str:
    key = (key or "").strip()
    if not key:
        return ""
    if len(key) <= 8:
        return "****"
    return f"{key[:4]}****{key[-4:]}"


def normalize_settings(raw: Any, current: dict[str, Any] | None = None) -> dict[str, Any]:
    base = default_settings()
    if isinstance(current, dict):
        base.update({k: current[k] for k in base if k in current})
    if not isinstance(raw, dict):
        return base
    base["max_output_chars"] = _clean_int(
        raw.get("max_output_chars", base["max_output_chars"]), base["max_output_chars"], 0, 200000
    )
    base["default_timeout_seconds"] = _clean_int(
        raw.get("default_timeout_seconds", base["default_timeout_seconds"]),
        base["default_timeout_seconds"],
        10,
        86400,
    )
    return base


def normalize_entry(
    raw: Any,
    *,
    existing: dict[str, dict[str, Any]] | None = None,
    settings: dict[str, Any] | None = None,
    index: int = 0,
) -> dict[str, Any]:
    """校验并规范化单个工作流；非法时抛 ValueError（中文）。"""
    if not isinstance(raw, dict):
        raise ValueError(f"第 {index + 1} 个工作流格式错误")

    name = _clean_str(raw.get("name"), 64)
    if not name:
        raise ValueError(f"第 {index + 1} 个工作流缺少名称")
    if name in (".", "..") or "/" in name or "\\" in name:
        raise ValueError(f"工作流名称不能包含 / 或 \\：{name}")

    base_url = _clean_str(raw.get("base_url"), 500)
    run_url = _clean_str(raw.get("run_url"), 500)
    if not base_url and not run_url:
        raise ValueError(f"工作流「{name}」缺少 Dify 地址")
    try:
        normalized = normalize_run_url(run_url or base_url)
    except Exception:
        normalized = ""
    if not normalized.lower().startswith(("http://", "https://")):
        raise ValueError(f"工作流「{name}」的地址必须以 http:// 或 https:// 开头")

    api_key = _clean_str(raw.get("api_key"), 500)
    if api_key.lower().startswith("bearer "):
        api_key = api_key[7:].strip()
    enabled = _clean_bool(raw.get("enabled"), True)
    if not api_key:
        old = (existing or {}).get(_clean_str(raw.get("original_name"), 64)) or (existing or {}).get(name)
        if old:
            api_key = str(old.get("api_key") or "").strip()
    if not api_key and enabled:
        raise ValueError(f"工作流「{name}」缺少 API Key")

    mode = _clean_str(raw.get("response_mode"), 20).lower() or "auto"
    if mode not in VALID_MODES:
        raise ValueError(f"工作流「{name}」的响应模式只能是 auto / streaming / blocking")

    extra = raw.get("extra_inputs", {})
    if isinstance(extra, str):
        text = extra.strip()
        if not text:
            extra = {}
        else:
            try:
                extra = json.loads(text)
            except json.JSONDecodeError as e:
                raise ValueError(f"工作流「{name}」的固定输入不是合法 JSON：{e.msg}") from e
    if extra is None:
        extra = {}
    if not isinstance(extra, dict):
        raise ValueError(f"工作流「{name}」的固定输入必须是 JSON 对象")
    if len(extra) > 50:
        raise ValueError(f"工作流「{name}」的固定输入过多")

    raw_required = raw.get("required_inputs") or raw.get("params") or []
    if isinstance(raw_required, str):
        text = raw_required.strip()
        if text:
            try:
                raw_required = json.loads(text)
            except json.JSONDecodeError as e:
                raise ValueError(f"工作流「{name}」的调用参数不是合法 JSON：{e.msg}") from e
        else:
            raw_required = []
    if raw_required is None:
        raw_required = []
    if not isinstance(raw_required, list):
        raise ValueError(f"工作流「{name}」的调用参数必须是数组")
    if len(raw_required) > 20:
        raise ValueError(f"工作流「{name}」的调用参数过多（最多 20 个）")
    required_inputs: list[dict[str, Any]] = []
    seen_required: set[str] = set()
    for j, item in enumerate(raw_required):
        if isinstance(item, str):
            item = {"name": item}
        if not isinstance(item, dict):
            raise ValueError(f"工作流「{name}」第 {j + 1} 个调用参数格式错误")
        param_name = _clean_str(item.get("name"), 64)
        if not param_name:
            raise ValueError(f"工作流「{name}」第 {j + 1} 个调用参数缺少变量名")
        if param_name in seen_required:
            raise ValueError(f"工作流「{name}」的调用参数重复：{param_name}")
        seen_required.add(param_name)
        required_inputs.append(
            {
                "name": param_name,
                "description": _clean_str(item.get("description"), 200),
                "required": _clean_bool(item.get("required"), True),
            }
        )

    settings = settings or default_settings()
    timeout = _clean_int(
        raw.get("timeout_seconds", 0), 0, 0, 86400
    )

    return {
        "name": name,
        "description": _clean_str(raw.get("description"), 500),
        "base_url": base_url,
        "run_url": run_url,
        "api_key": api_key,
        "input_key": _clean_str(raw.get("input_key", DEFAULT_INPUT_KEY), 64),
        "output_key": _clean_str(raw.get("output_key", DEFAULT_OUTPUT_KEY), 64),
        "response_mode": mode,
        "timeout_seconds": timeout,
        "extra_inputs": {str(k)[:64]: v for k, v in extra.items()},
        "required_inputs": required_inputs,
        "enabled": enabled,
    }


def normalize_store(raw: Any) -> dict[str, Any]:
    """把磁盘上的数据整理成合法结构；坏数据尽量保留可恢复部分。"""
    store = default_store()
    if not isinstance(raw, dict):
        return store
    store["settings"] = normalize_settings(raw.get("settings"))
    store["default_workflow"] = ""
    workflows: list[dict[str, Any]] = []
    seen: set[str] = set()
    existing: dict[str, dict[str, Any]] = {}
    for item in raw.get("workflows") or []:
        if not isinstance(item, dict):
            continue
        try:
            entry = normalize_entry(item, existing=existing, settings=store["settings"], index=len(workflows))
        except ValueError:
            # 文件被手改坏时跳过坏条目，不让整个插件起不来
            continue
        if entry["name"] in seen:
            continue
        seen.add(entry["name"])
        existing[entry["name"]] = entry
        workflows.append(entry)
    store["workflows"] = workflows
    return store


def build_store_from_payload(payload: Any, existing_store: dict[str, Any] | None = None) -> dict[str, Any]:
    """面板保存：全量校验并合并旧密钥。"""
    if not isinstance(payload, dict):
        raise ValueError("请求体必须是 JSON 对象")
    raw_workflows = payload.get("workflows")
    if not isinstance(raw_workflows, list):
        raise ValueError("workflows 必须是数组")
    if len(raw_workflows) > 100:
        raise ValueError("工作流数量过多（最多 100 个）")

    old_store = existing_store or default_store()
    old_by_name: dict[str, dict[str, Any]] = {}
    for item in old_store.get("workflows") or []:
        if isinstance(item, dict) and item.get("name"):
            old_by_name[str(item["name"])] = item

    settings = normalize_settings(payload.get("settings"), old_store.get("settings"))
    workflows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for i, item in enumerate(raw_workflows):
        entry = normalize_entry(item, existing=old_by_name, settings=settings, index=i)
        if entry["name"] in seen:
            raise ValueError(f"工作流名称重复：{entry['name']}")
        seen.add(entry["name"])
        workflows.append(entry)

    return {
        "version": STORE_VERSION,
        "default_workflow": "",
        "settings": settings,
        "workflows": workflows,
    }


def public_store(store: dict[str, Any]) -> dict[str, Any]:
    """给面板的视图：密钥打码，不返回原文。"""
    workflows = []
    for item in store.get("workflows") or []:
        entry = dict(item)
        key = str(entry.pop("api_key", "") or "")
        entry["api_key"] = ""
        entry["api_key_masked"] = mask_api_key(key)
        entry["has_api_key"] = bool(key)
        entry["original_name"] = item.get("name", "")
        workflows.append(entry)
    return {
        "version": STORE_VERSION,
        "settings": store.get("settings") or default_settings(),
        "workflows": workflows,
    }


def entry_to_spec(entry: dict[str, Any], settings: dict[str, Any] | None = None) -> WorkflowSpec:
    settings = settings or default_settings()
    run_url = normalize_run_url(entry.get("run_url") or entry.get("base_url"))
    if not run_url:
        raise DifyConfigError(f"工作流「{entry.get('name')}」地址为空")
    default_timeout = _clean_int(
        settings.get("default_timeout_seconds"), DEFAULT_TIMEOUT_SECONDS, 10, 86400
    )
    timeout = _clean_int(entry.get("timeout_seconds"), 0, 0, 86400) or default_timeout
    return WorkflowSpec(
        name=str(entry.get("name") or "default"),
        api_key=str(entry.get("api_key") or ""),
        run_url=run_url,
        input_key=str(entry.get("input_key") or ""),
        output_key=str(entry.get("output_key") or ""),
        extra_inputs=dict(entry.get("extra_inputs") or {}),
        required_inputs=list(entry.get("required_inputs") or []),
        description=str(entry.get("description") or ""),
        response_mode=str(entry.get("response_mode") or "auto"),
        timeout_seconds=timeout,
    )


def store_to_specs(store: dict[str, Any]) -> list[WorkflowSpec]:
    """把存储转换为可调用工作流；禁用/不完整的条目跳过。"""
    settings = store.get("settings") or default_settings()
    specs: list[WorkflowSpec] = []
    for entry in store.get("workflows") or []:
        if not entry.get("enabled", True):
            continue
        if not entry.get("api_key"):
            continue
        try:
            specs.append(entry_to_spec(entry, settings))
        except DifyConfigError:
            continue
    return specs


def store_from_legacy_config(config: Any) -> dict[str, Any]:
    """把 1.0.0 插件设置里的旧配置迁移为面板存储（尽力而为）。"""

    def get(key: str, default: Any = None) -> Any:
        if isinstance(config, dict):
            return config.get(key, default)
        return getattr(config, key, default)

    base_url = _clean_str(get("base_url"), 500)
    api_key = _clean_str(get("api_key"), 500)
    raw_workflows = get("workflows", [])
    if not raw_workflows and not (base_url and api_key):
        return default_store()

    try:
        from .dify_client import build_workflows

        specs = build_workflows(
            raw_workflows,
            base_url=base_url,
            api_key=api_key,
            input_key=_clean_str(get("input_key", DEFAULT_INPUT_KEY), 64) or DEFAULT_INPUT_KEY,
            output_key=_clean_str(get("output_key", DEFAULT_OUTPUT_KEY), 64) or DEFAULT_OUTPUT_KEY,
            response_mode=_clean_str(get("response_mode", "auto"), 20) or "auto",
            timeout_seconds=_clean_int(get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS), DEFAULT_TIMEOUT_SECONDS, 10, 86400),
        )
    except Exception:
        return default_store()

    workflows = []
    for spec in specs:
        workflows.append(
            {
                "name": spec.name,
                "description": spec.description,
                "base_url": "",
                "run_url": spec.run_url,
                "api_key": spec.api_key,
                "input_key": spec.input_key,
                "output_key": spec.output_key,
                "response_mode": spec.response_mode,
                "timeout_seconds": spec.timeout_seconds,
                "extra_inputs": dict(spec.extra_inputs),
                "required_inputs": [],
                "enabled": True,
            }
        )
    store = default_store()
    store["settings"] = normalize_settings(
        {"max_output_chars": get("max_output_chars", 4000)}
    )
    store["workflows"] = workflows
    return normalize_store(store)


class WorkflowStore:
    """带 mtime 缓存与原子写入的小文件存储。"""

    def __init__(self, path: Path | str | None = None):
        self.path = Path(path) if path else (resolve_data_dir() / STORE_FILENAME)
        self._cache: dict[str, Any] | None = None
        self._mtime: int | None = None
        self._lock = threading.Lock()

    def exists(self) -> bool:
        try:
            return self.path.is_file()
        except OSError:
            return False

    def load(self) -> dict[str, Any]:
        with self._lock:
            try:
                mtime = self.path.stat().st_mtime_ns
            except OSError:
                return default_store()
            if self._cache is not None and self._mtime == mtime:
                return copy.deepcopy(self._cache)
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                return default_store()
            store = normalize_store(raw)
            self._cache = store
            self._mtime = mtime
            return copy.deepcopy(store)

    def save(self, store: dict[str, Any]) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            text = json.dumps(store, ensure_ascii=False, indent=2)
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, self.path)
            self._cache = copy.deepcopy(store)
            try:
                self._mtime = self.path.stat().st_mtime_ns
            except OSError:
                self._mtime = None
