"""WebUI control panel REST API (AstrBot plugin_page) matching bili_tongzhi's design."""

from __future__ import annotations

import inspect
from typing import Any, Callable

try:
    from astrbot.api.web import json_response, request  # type: ignore
except ImportError:
    try:
        from quart import jsonify, request  # type: ignore

        def json_response(data: dict[str, Any], *, status_code: int = 200):
            return jsonify(data), status_code
    except ImportError:
        request = None  # type: ignore[assignment]

        def json_response(data: dict[str, Any], *, status_code: int = 200):
            return data, status_code


class BanshiPanel:
    """Registers and serves the WebUI API routes for `pages/banshi/`."""

    def __init__(self, plugin: Any):
        self.plugin = plugin
        self.routes: dict[str, tuple[str, Callable[..., Any]]] = {}

    def register(self, name: str) -> None:
        context = getattr(self.plugin, "context", None)
        register_fn = getattr(context, "register_web_api", None) if context is not None else None
        specs = [
            ("dashboard", "GET", self.dashboard, "搬史控制台面板数据"),
            ("groups/refresh", "POST", self.refresh_groups, "刷新 QQ 群列表"),
            ("source-groups", "POST", self.source_groups, "添加或移除源 QQ 群"),
            ("target-groups", "POST", self.target_groups, "管理目标 QQ 群"),
            ("settings", "POST", self.save_settings, "保存定时与采集规则"),
            ("refresh-latest", "POST", self.refresh_latest, "主动拉取源群最新消息"),
            ("tick", "POST", self.run_tick, "立即执行一次搬运"),
            ("deliver-now", "POST", self.deliver_now, "向选定目标群立即搬运一条"),
        ]
        for path, method, handler, description in specs:
            full_path = f"/{name}/{path}"
            wrapped = self._endpoint(handler, method == "POST")
            self.routes[full_path] = (method, wrapped)
            if callable(register_fn):
                register_fn(full_path, wrapped, [method], description)

    @staticmethod
    def _endpoint(handler: Callable[..., Any], has_body: bool):
        async def invoke(payload_override: Any = None):
            try:
                if has_body:
                    if payload_override is not None:
                        payload = payload_override
                    elif request is not None:
                        reader = getattr(request, "get_json", None) or getattr(
                            request, "json", None
                        )
                        try:
                            raw = reader() if callable(reader) else reader
                            payload = await raw if inspect.isawaitable(raw) else raw
                        except (TypeError, ValueError):
                            payload = None
                    else:
                        payload = None
                    if not isinstance(payload, dict):
                        raise ValueError("请求内容须为 JSON 对象。")
                    result = await handler(payload)
                else:
                    result = await handler()
            except ValueError as exc:
                return json_response(
                    {"status": "error", "message": str(exc)}, status_code=400
                )
            return json_response({"status": "ok", "data": result})

        return invoke

    def _build_status(self) -> dict[str, Any]:
        stats = self.plugin.db.get_stats()
        instances = self.plugin.onebot_instances()
        return {
            **self.plugin.panel_status,
            "delivery_mode": self.plugin.delivery_mode,
            "schedule_interval_sec": self.plugin.schedule_interval_sec,
            "local_capture_mode": self.plugin.local_capture_mode,
            "source_group_silent": self.plugin.source_group_silent,
            "local_filter_daily_chat": self.plugin.local_filter_daily_chat,
            "local_media_only": self.plugin.local_media_only,
            "local_min_text_length": self.plugin.local_min_text_length,
            "local_filter_ads": self.plugin.local_filter_ads,
            "ad_filter_keywords": list(self.plugin.ad_filter_keywords),
            "ad_filtered_count": (
                getattr(self.plugin.local_onebot_source, "ad_filtered_count", 0)
                if self.plugin.local_onebot_source is not None
                else 0
            ),
            "daily_chat_filtered_count": (
                getattr(self.plugin.local_onebot_source, "daily_chat_filtered_count", 0)
                if self.plugin.local_onebot_source is not None
                else 0
            ),
            "short_text_filtered_count": (
                getattr(self.plugin.local_onebot_source, "short_text_filtered_count", 0)
                if self.plugin.local_onebot_source is not None
                else 0
            ),
            "onebot_count": len(instances),
            "cached_items": stats["cached_items"],
            "sent_records": stats["sent_records"],
            "source_count": len(self.plugin.list_source_group_entries()),
            "target_count": len(self.plugin.list_target_group_entries()),
        }

    async def dashboard(self) -> dict[str, Any]:
        return {
            "status": self._build_status(),
            "settings": self.plugin.get_panel_settings(),
            "source_groups": self.plugin.list_source_group_entries(),
            "target_groups": self.plugin.list_target_group_entries(),
            "groups": self.plugin.discovered_groups(),
            "latest_items": self.plugin.list_latest_source_items(),
            "recent": self.plugin.db.get_recent_deliveries(limit=20),
        }

    async def refresh_groups(self, payload: dict[str, Any]) -> dict[str, Any]:
        del payload
        groups = await self.plugin.refresh_groups()
        return {
            "groups": groups,
            "source_groups": self.plugin.list_source_group_entries(),
            "target_groups": self.plugin.list_target_group_entries(),
            "status": self._build_status(),
        }

    async def source_groups(self, payload: dict[str, Any]) -> dict[str, Any]:
        action = payload.get("action")
        group = payload.get("group")
        updated = self.plugin.update_source_groups(action, group)
        return {
            "source_groups": updated,
            "target_groups": self.plugin.list_target_group_entries(),
            "groups": self.plugin.discovered_groups(),
            "latest_items": self.plugin.list_latest_source_items(),
            "status": self._build_status(),
        }

    async def target_groups(self, payload: dict[str, Any]) -> dict[str, Any]:
        action = payload.get("action")
        target = payload.get("target")
        enabled = payload.get("enabled")
        if enabled is not None and type(enabled) is not bool:
            raise ValueError("启用状态须为布尔值。")
        updated = self.plugin.update_target_groups(action, target, enabled=enabled)
        return {
            "target_groups": updated,
            "groups": self.plugin.discovered_groups(),
            "status": self._build_status(),
        }

    async def save_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        updates: dict[str, Any] = {}
        if "delivery_mode" in payload:
            updates["delivery_mode"] = payload["delivery_mode"]
        if "schedule_interval_sec" in payload:
            raw_int = payload["schedule_interval_sec"]
            if isinstance(raw_int, bool):
                raise ValueError("定时搬运间隔须为整数秒。")
            try:
                val = int(raw_int)
            except (TypeError, ValueError):
                raise ValueError("定时搬运间隔须为整数秒。")
            if not (10 <= val <= 86400):
                raise ValueError("定时搬运间隔须在 10 到 86400 秒之间。")
            updates["schedule_interval_sec"] = val
        if "local_capture_mode" in payload:
            updates["local_capture_mode"] = payload["local_capture_mode"]
        if "source_group_silent" in payload:
            if type(payload["source_group_silent"]) is not bool:
                raise ValueError("源群禁言开关须为布尔值。")
            updates["source_group_silent"] = payload["source_group_silent"]
        if "local_skip_stickers" in payload:
            if type(payload["local_skip_stickers"]) is not bool:
                raise ValueError("过滤 QQ 表情包开关须为布尔值。")
            updates["local_skip_stickers"] = payload["local_skip_stickers"]
        if "local_filter_daily_chat" in payload:
            if type(payload["local_filter_daily_chat"]) is not bool:
                raise ValueError("日常聊天过滤开关须为布尔值。")
            updates["local_filter_daily_chat"] = payload["local_filter_daily_chat"]
        if "local_media_only" in payload:
            if type(payload["local_media_only"]) is not bool:
                raise ValueError("仅搬图片与转发开关须为布尔值。")
            updates["local_media_only"] = payload["local_media_only"]
        if "local_min_text_length" in payload:
            raw_min_len = payload["local_min_text_length"]
            if isinstance(raw_min_len, bool):
                raise ValueError("纯文字最短字数须为整数。")
            try:
                min_len_val = int(raw_min_len)
            except (TypeError, ValueError):
                raise ValueError("纯文字最短字数须为整数。")
            if not (0 <= min_len_val <= 2000):
                raise ValueError("纯文字最短字数须在 0 到 2000 之间。")
            updates["local_min_text_length"] = min_len_val
        if "local_filter_ads" in payload:
            if type(payload["local_filter_ads"]) is not bool:
                raise ValueError("广告过滤开关须为布尔值。")
            updates["local_filter_ads"] = payload["local_filter_ads"]
        if "ad_filter_keywords" in payload:
            raw_kws = payload["ad_filter_keywords"]
            if isinstance(raw_kws, str):
                updates["ad_filter_keywords"] = raw_kws
            elif isinstance(raw_kws, list) and all(isinstance(k, str) for k in raw_kws):
                updates["ad_filter_keywords"] = raw_kws
            else:
                raise ValueError("自定义广告屏蔽词须为字符串或字符串列表。")
        if "local_emoji_threshold" in payload:
            raw_th = payload["local_emoji_threshold"]
            if isinstance(raw_th, bool):
                raise ValueError("贴表情阈值须为整数。")
            try:
                th = int(raw_th)
            except (TypeError, ValueError):
                raise ValueError("贴表情阈值须为整数。")
            if not (1 <= th <= 100):
                raise ValueError("贴表情阈值须在 1 到 100 之间。")
            updates["local_emoji_threshold"] = th
        if "quiet_hours" in payload:
            updates["quiet_hours"] = payload["quiet_hours"]
        if "qq_native_forward" in payload:
            if type(payload["qq_native_forward"]) is not bool:
                raise ValueError("原生合并转发开关须为布尔值。")
            updates["qq_native_forward"] = payload["qq_native_forward"]
        if "official_hub_enabled" in payload:
            if type(payload["official_hub_enabled"]) is not bool:
                raise ValueError("官方 Hub 开关须为布尔值。")
            updates["official_hub_enabled"] = payload["official_hub_enabled"]
        if "llm_comment_prob" in payload:
            try:
                prob = float(payload["llm_comment_prob"])
            except (TypeError, ValueError):
                raise ValueError("LLM 吐槽概率须为数字。")
            updates["llm_comment_prob"] = prob

        saved = self.plugin.apply_runtime_settings(updates)
        return {
            "settings": saved,
            "target_groups": self.plugin.list_target_group_entries(),
            "latest_items": self.plugin.list_latest_source_items(),
            "status": self._build_status(),
        }

    async def refresh_latest(self, payload: dict[str, Any]) -> dict[str, Any]:
        del payload
        captured = await self.plugin.refresh_local_latest()
        return {
            "captured_count": len(captured),
            "latest_items": self.plugin.list_latest_source_items(),
            "status": self._build_status(),
        }

    async def run_tick(self, payload: dict[str, Any]) -> dict[str, Any]:
        del payload
        if self.plugin.delivery_mode == "schedule":
            delivered = await self.plugin.run_scheduled_tick()
        else:
            delivered = await self.plugin.run_ambient_tick()
        return {
            "delivered": delivered,
            "latest_items": self.plugin.list_latest_source_items(),
            "target_groups": self.plugin.list_target_group_entries(),
            "recent": self.plugin.db.get_recent_deliveries(limit=20),
            "status": self._build_status(),
        }

    async def deliver_now(self, payload: dict[str, Any]) -> dict[str, Any]:
        result = await self.plugin.deliver_now_to_target(payload.get("target"))
        return {
            "result": result,
            "latest_items": self.plugin.list_latest_source_items(),
            "target_groups": self.plugin.list_target_group_entries(),
            "recent": self.plugin.db.get_recent_deliveries(limit=20),
            "status": self._build_status(),
        }
