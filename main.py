"""AstrBot Star entry point for astrbot_sowing_discord v2."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from datetime import datetime
import json
import math
import time
from pathlib import Path
from typing import Any, Callable, Optional

from astrbot.api import logger

try:
    from .astrbot_compat import (
        ASTRBOT_AVAILABLE,
        AstrBotConfig,
        AstrMessageEvent,
        Context,
        PLUGIN_NAME,
        Star,
        build_onebot_get_forward_msg_fn,
        build_onebot_get_group_msg_history_fn,
        build_onebot_get_image_fn,
        build_onebot_get_msg_fn,
        call_onebot_action,
        clear_event_result,
        consume_cached_migration_report,
        detect_platform_type,
        extract_command_tail,
        extract_event_umo,
        extract_onebot_notice,
        extract_quoted_msg_id,
        extract_sender_id,
        extract_submission_parts,
        extract_submission_parts_async,
        filter,
        get_platform_meta_pair,
        is_bot_admin,
        is_group_or_bot_admin,
        list_platform_instances,
        pre_migrate_disk_config_if_needed,
        resolve_astrbot_temp_dirs,
        resolve_plugin_data_dir,
        resolve_session_umo,
        save_plugin_config,
        stop_event_propagation,
    )
    from .ambient.air_reader import AirReader, is_in_quiet_hours, parse_quiet_hours
    from .commands.admin import AdminHandler
    from .commands.manual_pull import ManualPullHandler
    from .commands.report import ReportHandler
    from .commands.submit import SubmitHandler
    from .feedback.collector import FeedbackCollector
    from .migration import MigrationReport, migrate_v1_to_v2
    from .panel import BanshiPanel
    from .pipeline.ad_filter import normalize_ad_keywords
    from .pipeline.commentary import CommentaryGenerator
    from .pipeline.dedup import Deduplicator
    from .pipeline.filter import MemeFilter
    from .pipeline.text_filter import DEFAULT_LOCAL_MIN_TEXT_LENGTH, DailyChatJudge
    from .sinks.astrbot_sink import AstrBotSink
    from .sinks.media_cache import MediaCache
    from .sources.base import BaseSource
    from .sources.hub_source import HubSource
    from .sources.local_onebot_source import LocalOneBotSource
    from .sources.rss_source import RssSource
    from .storage.db import SowingDB
except ImportError:
    from astrbot_compat import (
        ASTRBOT_AVAILABLE,
        AstrBotConfig,
        AstrMessageEvent,
        Context,
        PLUGIN_NAME,
        Star,
        build_onebot_get_forward_msg_fn,
        build_onebot_get_group_msg_history_fn,
        build_onebot_get_image_fn,
        build_onebot_get_msg_fn,
        call_onebot_action,
        clear_event_result,
        consume_cached_migration_report,
        detect_platform_type,
        extract_command_tail,
        extract_event_umo,
        extract_onebot_notice,
        extract_quoted_msg_id,
        extract_sender_id,
        extract_submission_parts,
        extract_submission_parts_async,
        filter,
        get_platform_meta_pair,
        is_bot_admin,
        is_group_or_bot_admin,
        list_platform_instances,
        pre_migrate_disk_config_if_needed,
        resolve_astrbot_temp_dirs,
        resolve_plugin_data_dir,
        resolve_session_umo,
        save_plugin_config,
        stop_event_propagation,
    )
    from ambient.air_reader import AirReader, is_in_quiet_hours, parse_quiet_hours
    from commands.admin import AdminHandler
    from commands.manual_pull import ManualPullHandler
    from commands.report import ReportHandler
    from commands.submit import SubmitHandler
    from feedback.collector import FeedbackCollector
    from migration import MigrationReport, migrate_v1_to_v2
    from panel import BanshiPanel
    from pipeline.ad_filter import normalize_ad_keywords
    from pipeline.commentary import CommentaryGenerator
    from pipeline.dedup import Deduplicator
    from pipeline.filter import MemeFilter
    from pipeline.text_filter import DEFAULT_LOCAL_MIN_TEXT_LENGTH, DailyChatJudge
    from sinks.astrbot_sink import AstrBotSink
    from sinks.media_cache import MediaCache
    from sources.base import BaseSource
    from sources.hub_source import HubSource
    from sources.local_onebot_source import LocalOneBotSource
    from sources.rss_source import RssSource
    from storage.db import SowingDB

# When imported by AstrBot PluginManager, pre-migrate any legacy v1 config JSON on disk
# before AstrBotConfig.__init__ strips unknown `banshi_*` keys against _conf_schema.json.
if ASTRBOT_AVAILABLE:
    pre_migrate_disk_config_if_needed(plugin_name=PLUGIN_NAME)


def _parse_extra_hub_entry(entry: Any, idx: int) -> Optional[dict[str, Any]]:
    if isinstance(entry, dict):
        url = str(entry.get("url", "")).strip()
        if not url:
            return None
        return {
            "id": str(entry.get("id") or f"custom-hub-{idx}"),
            "url": url,
            "enabled": bool(entry.get("enabled", True)),
            "user_token": str(entry.get("user_token", "") or ""),
            "tags": list(entry.get("tags") or []),
            "exclude_tags": list(entry.get("exclude_tags") or []),
            "max_nsfw": int(entry.get("max_nsfw", 1)),
        }
    if isinstance(entry, str):
        raw = entry.strip()
        if not raw:
            return None
        if raw.startswith("{"):
            try:
                return _parse_extra_hub_entry(json.loads(raw), idx)
            except json.JSONDecodeError:
                return None
        return {
            "id": f"custom-hub-{idx}",
            "url": raw,
            "enabled": True,
            "user_token": "",
            "tags": [],
            "exclude_tags": [],
            "max_nsfw": 1,
        }
    return None


def _is_bot_admin(event: Any, context: Any = None) -> bool:
    """Return True strictly if sender is an AstrBot bot administrator."""
    return is_bot_admin(event, context=context)


def _is_group_or_bot_admin(event: Any, context: Any = None) -> bool:
    """Return True if sender is an AstrBot bot admin OR verified group owner/admin."""
    return is_group_or_bot_admin(event, context=context)


class CommandRateLimiter:
    """Lightweight bounded LRU in-memory per-user & per-group cooldown tracker."""

    def __init__(
        self,
        *,
        user_cooldown_sec: float = 10.0,
        group_cooldown_sec: float = 5.0,
        max_entries: int = 2048,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.user_cooldown_sec = max(0.0, float(user_cooldown_sec))
        self.group_cooldown_sec = max(0.0, float(group_cooldown_sec))
        self.max_entries = max(64, int(max_entries))
        self._clock = clock
        self._user_last: OrderedDict[tuple[str, str], float] = OrderedDict()
        self._group_last: OrderedDict[tuple[str, str], float] = OrderedDict()

    def _prune(self, store: OrderedDict[tuple[str, str], float], now: float, ttl: float) -> None:
        if len(store) <= self.max_entries:
            return
        cutoff = now - max(ttl, 60.0)
        stale = [k for k, ts in store.items() if ts < cutoff]
        for k in stale:
            store.pop(k, None)
        while len(store) > self.max_entries:
            store.popitem(last=False)

    def check_and_record(
        self,
        command: str,
        *,
        group_umo: str = "",
        user_id: str = "",
        bypass: bool = False,
    ) -> float:
        """
        Check cooldowns and record invocation if allowed.

        Returns remaining wait seconds (> 0.0 if rate-limited, 0.0 if allowed).
        """
        if bypass:
            return 0.0
        now = self._clock()
        rem_user = 0.0
        rem_group = 0.0

        if user_id and self.user_cooldown_sec > 0:
            ukey = (command, user_id)
            last_u = self._user_last.get(ukey)
            if last_u is not None:
                rem_user = max(0.0, self.user_cooldown_sec - (now - last_u))

        if group_umo and self.group_cooldown_sec > 0:
            gkey = (command, group_umo)
            last_g = self._group_last.get(gkey)
            if last_g is not None:
                rem_group = max(0.0, self.group_cooldown_sec - (now - last_g))

        remaining = max(rem_user, rem_group)
        if remaining > 0.0:
            return remaining

        if user_id and self.user_cooldown_sec > 0:
            ukey = (command, user_id)
            self._user_last[ukey] = now
            self._user_last.move_to_end(ukey)
            self._prune(self._user_last, now, self.user_cooldown_sec)
        if group_umo and self.group_cooldown_sec > 0:
            gkey = (command, group_umo)
            self._group_last[gkey] = now
            self._group_last.move_to_end(gkey)
            self._prune(self._group_last, now, self.group_cooldown_sec)
        return 0.0


def _extract_quoted_msg_id(event: Any) -> str:
    """Best-effort extraction of quoted/replied message ID from an AstrBot event."""
    return extract_quoted_msg_id(event)


def _extract_submission_parts(event: Any) -> dict[str, Any]:
    """Extract text, images, videos, and chat_nodes from an AstrBot message event."""
    return extract_submission_parts(event, command_names=("投稿",))


def _extract_group_id_from_umo(group_umo: str) -> str:
    s = str(group_umo or "").strip()
    if ":" in s:
        return s.rsplit(":", 1)[-1].strip()
    return s


def _build_onebot_payload_from_event(event: Any, group_id: str) -> Optional[dict[str, Any]]:
    """Build an OneBot-style message payload dict from an AstrBot event."""
    msg_obj = getattr(event, "message_obj", None)
    if msg_obj is not None:
        raw = getattr(msg_obj, "raw_message", None)
        if isinstance(raw, dict) and raw.get("message") is not None:
            payload = dict(raw)
            payload.setdefault("group_id", group_id)
            return payload

        components = getattr(msg_obj, "message", None) or []
        segments: list[dict[str, Any]] = []
        for comp in components:
            cname = type(comp).__name__.lower()
            if cname == "plain":
                txt = str(getattr(comp, "text", "") or "")
                if txt:
                    segments.append({"type": "text", "data": {"text": txt}})
            elif cname == "image":
                url = str(
                    getattr(comp, "url", "")
                    or getattr(comp, "file", "")
                    or getattr(comp, "path", "")
                    or ""
                ).strip()
                img_data: dict[str, Any] = {}
                if url:
                    img_data["url"] = url
                for attr in ("sub_type", "subType", "summary", "emoji_id", "emoji_package_id"):
                    val = getattr(comp, attr, None)
                    if val is not None and str(val).strip() != "":
                        img_data[attr] = val
                if img_data:
                    segments.append({"type": "image", "data": img_data})
            elif cname == "reply":
                segments.append(
                    {
                        "type": "reply",
                        "data": {"id": str(getattr(comp, "id", "") or "").strip()},
                    }
                )
            elif cname == "at":
                qq_val = str(
                    getattr(comp, "qq", "") or getattr(comp, "target", "") or ""
                ).strip()
                segments.append({"type": "at", "data": {"qq": qq_val}})
            elif cname == "forward":
                fid = str(getattr(comp, "id", "") or "").strip()
                nodes = (
                    getattr(comp, "nodes", None)
                    or getattr(comp, "content", None)
                    or []
                )
                data: dict[str, Any] = {}
                if fid:
                    data["id"] = fid
                if nodes:
                    data["content"] = nodes
                if data:
                    segments.append({"type": "forward", "data": data})
            elif cname == "json":
                jdata = getattr(comp, "data", None)
                if jdata is not None:
                    segments.append({"type": "json", "data": {"data": jdata}})
            elif cname == "xml":
                xdata = getattr(comp, "data", None)
                if xdata is not None:
                    segments.append({"type": "xml", "data": {"data": xdata}})
            elif cname == "share":
                sdata: dict[str, Any] = {}
                for k in ("url", "title", "content"):
                    v = str(getattr(comp, k, "") or "").strip()
                    if v:
                        sdata[k] = v
                if sdata:
                    segments.append({"type": "share", "data": sdata})
            elif cname == "node":
                content = getattr(comp, "content", None) or []
                segments.append({"type": "node", "data": {"content": content}})
            elif cname == "nodes":
                nodes = (
                    getattr(comp, "nodes", None)
                    or getattr(comp, "content", None)
                    or []
                )
                if nodes:
                    segments.append({"type": "forward", "data": {"content": nodes}})
        if segments:
            mid = getattr(msg_obj, "message_id", None) or ""
            sender_id = extract_sender_id(event)
            ts = getattr(msg_obj, "timestamp", None) or time.time()
            return {
                "group_id": group_id,
                "message_id": str(mid),
                "user_id": sender_id,
                "time": ts,
                "message": segments,
            }
    return None


class SowingDiscordPlugin(Star):
    """AstrBot v2 plugin implementing Source -> Pipeline -> Sink & 5-state AirReader."""

    def __init__(
        self,
        context: Context = None,
        config: Optional[dict[str, Any]] = None,
        *,
        data_dir: Optional[str | Path] = None,
        start_background_tasks: bool = True,
    ):
        super().__init__(context, config)
        self.data_dir = resolve_plugin_data_dir(
            PLUGIN_NAME, explicit_data_dir=data_dir
        )

        # 1. Detect & migrate legacy v1 config if present (either in-memory or pre-migrated on disk)
        self._config_store = config
        raw_cfg = dict(config or {})
        pre_report = consume_cached_migration_report(config, PLUGIN_NAME)
        migrated_cfg, report = migrate_v1_to_v2(raw_cfg, self.data_dir)
        self.config: dict[str, Any] = migrated_cfg
        if report.migrated:
            self.migration_report: MigrationReport = report
            logger.info(report.summary)
            save_plugin_config(config, migrated_cfg)
        elif isinstance(pre_report, MigrationReport) and pre_report.migrated:
            self.migration_report = pre_report
            logger.info(pre_report.summary)
        else:
            self.migration_report = report

        # 2. Storage & Cache (allow admin-configured Hub base URLs as trusted origins for LAN/self-hosted Hubs)
        self.db = SowingDB(self.data_dir / "sowing_v2.db")
        self.trusted_origins: tuple[str, ...] = self._collect_trusted_hub_origins()
        cache_max_bytes = int(self.config.get("media_cache_max_mb", 200)) * 1024 * 1024
        self.media_cache = MediaCache(
            self.data_dir / "media_cache",
            max_bytes=cache_max_bytes,
            trusted_origins=self.trusted_origins,
        )

        # 3. Default group settings & delivery/capture modes
        raw_delivery_mode = str(self.config.get("delivery_mode", "schedule") or "schedule").strip().lower()
        self.delivery_mode: str = raw_delivery_mode if raw_delivery_mode in ("schedule", "ambient") else "schedule"
        self.schedule_interval_sec: int = max(10, int(self.config.get("schedule_interval_sec", 1800)))
        raw_capture_mode = str(self.config.get("local_capture_mode", "latest") or "latest").strip().lower()
        self.local_capture_mode: str = raw_capture_mode if raw_capture_mode in ("latest", "emoji_like") else "latest"
        self.source_group_silent: bool = bool(self.config.get("source_group_silent", True))
        self.local_skip_stickers: bool = bool(self.config.get("local_skip_stickers", True))
        self.local_filter_daily_chat: bool = bool(
            self.config.get("local_filter_daily_chat", True)
        )
        self.local_media_only: bool = bool(self.config.get("local_media_only", False))
        raw_min_len = self.config.get(
            "local_min_text_length", DEFAULT_LOCAL_MIN_TEXT_LENGTH
        )
        if raw_min_len is None or isinstance(raw_min_len, bool):
            parsed_min_len = DEFAULT_LOCAL_MIN_TEXT_LENGTH
        else:
            try:
                parsed_min_len = int(raw_min_len)
            except (TypeError, ValueError):
                parsed_min_len = DEFAULT_LOCAL_MIN_TEXT_LENGTH
        self.local_min_text_length: int = max(0, min(2000, parsed_min_len))
        self.local_filter_ads: bool = bool(self.config.get("local_filter_ads", True))
        self.ad_filter_keywords: list[str] = normalize_ad_keywords(
            self.config.get("ad_filter_keywords") or []
        )
        self.chat_judge = DailyChatJudge(
            context=context,
            timeout_sec=float(self.config.get("llm_timeout_sec", 5.0)),
        )

        self.default_group_settings: dict[str, Any] = {
            "enabled": True,
            "ambient_enabled": bool(self.config.get("ambient_enabled", True)),
            "quiet_hours": str(self.config.get("quiet_hours", "") or ""),
            "cooldown_sec": int(self.config.get("cooldown_sec", 5400)),
            "max_nsfw": int(self.config.get("default_max_nsfw", 1)),
            "blocked_tags": list(self.config.get("default_blocked_tags") or []),
            "llm_comment_prob": float(self.config.get("llm_comment_prob", 0.0)),
        }

        # 4. Sources (Official Hub + Extra Federated Hubs + RSS + Local OneBot)
        self.sources: list[BaseSource] = []
        self.hub_sources: dict[str, HubSource] = {}
        self.local_onebot_source: Optional[LocalOneBotSource] = None
        self._init_sources()

        # 5. Pipeline, Sink, Ambient AirReader, Feedback
        self.dedup = Deduplicator(self.db)
        self.meme_filter = MemeFilter(
            filter_ads=self.local_filter_ads,
            ad_keywords=self.ad_filter_keywords,
            local_media_only=self.local_media_only,
            local_filter_daily_chat=self.local_filter_daily_chat,
            local_min_text_length=self.local_min_text_length,
            chat_judge=self.chat_judge,
        )
        self.commentary = CommentaryGenerator(
            context=context,
            timeout_sec=float(self.config.get("llm_timeout_sec", 5.0)),
        )
        self.sink = AstrBotSink(
            context=context,
            media_cache=self.media_cache,
            qq_native_forward=bool(self.config.get("qq_native_forward", True)),
            trusted_origins=self.trusted_origins,
            blocked_group_checker=self.should_silence_source_group,
        )
        self.air_reader = AirReader(
            default_quiet_hours=self.default_group_settings["quiet_hours"],
            default_cooldown_sec=self.default_group_settings["cooldown_sec"],
            active_chat_threshold_5m=int(self.config.get("active_chat_threshold_5m", 6)),
            lull_min_sec=int(self.config.get("lull_min_sec", 900)),
            lull_max_sec=int(self.config.get("lull_max_sec", 2700)),
            dead_group_sec=int(self.config.get("dead_group_sec", 86400)),
        )
        self.feedback_collector = FeedbackCollector(self.db)

        # 6. Command handlers
        self.manual_pull_handler = ManualPullHandler(
            db=self.db,
            dedup=self.dedup,
            meme_filter=self.meme_filter,
            sink=self.sink,
            commentary=self.commentary,
            sources=self.sources,
            default_group_settings=self.default_group_settings,
            air_reader=self.air_reader,
            chat_judge=self.chat_judge,
            local_filter_daily_chat=self.local_filter_daily_chat,
        )
        primary_hub = self._get_submit_hub()
        allowed_local_dirs = [
            *resolve_astrbot_temp_dirs(),
            *(self.config.get("submit_allowed_local_dirs") or []),
        ]
        self.submit_handler: Optional[SubmitHandler] = (
            SubmitHandler(
                primary_hub,
                allowed_local_dirs=allowed_local_dirs,
                trusted_origins=self.trusted_origins,
            )
            if primary_hub is not None
            else None
        )
        self.report_handler = ReportHandler(self.feedback_collector, self.hub_sources)
        self.admin_handler = AdminHandler(
            db=self.db,
            air_reader=self.air_reader,
            sources=self.sources,
            default_group_settings=self.default_group_settings,
            migration_report=self.migration_report,
            delivery_mode=self.delivery_mode,
            schedule_interval_sec=self.schedule_interval_sec,
            local_capture_mode=self.local_capture_mode,
            local_filter_ads=self.local_filter_ads,
            ad_filter_keywords=self.ad_filter_keywords,
            local_filter_daily_chat=self.local_filter_daily_chat,
            local_media_only=self.local_media_only,
            local_min_text_length=self.local_min_text_length,
        )
        self.pull_rate_limiter = CommandRateLimiter(
            user_cooldown_sec=float(self.config.get("manual_pull_user_cooldown_sec", 10.0)),
            group_cooldown_sec=float(self.config.get("manual_pull_group_cooldown_sec", 5.0)),
        )
        self.submit_rate_limiter = CommandRateLimiter(
            user_cooldown_sec=float(self.config.get("submit_user_cooldown_sec", 10.0)),
            group_cooldown_sec=float(self.config.get("submit_group_cooldown_sec", 5.0)),
        )

        # 7. WebUI control panel runtime state & route registration
        self._schedule_wake = asyncio.Event()
        self.group_names: dict[str, str] = {}
        self._group_lock = asyncio.Lock()
        self.panel_status: dict[str, Any] = {
            "last_tick_at": 0,
            "last_tick_error": "",
            "last_tick_delivered": 0,
            "last_capture_at": 0,
            "last_capture_error": "",
        }
        self.panel = BanshiPanel(self)
        self.panel.register(PLUGIN_NAME)

        # 8. Background asyncio tasks (started in __init__ if a loop is active, or in initialize())
        self._should_start_bg_tasks = bool(start_background_tasks)
        self._bg_tasks: list[asyncio.Task[Any]] = []
        if self._should_start_bg_tasks:
            self._maybe_start_background_tasks()

    async def initialize(self) -> None:
        """AstrBot lifecycle hook (v3.4 ~ v4.x+): ensure background tasks are running."""
        if self._should_start_bg_tasks:
            self._maybe_start_background_tasks()

    def _collect_trusted_hub_origins(self) -> tuple[str, ...]:
        """Collect exact admin-configured Hub base URLs for LAN/self-hosted media fetches."""
        origins: list[str] = []
        if bool(self.config.get("official_hub_enabled", False)):
            official_url = str(
                self.config.get("official_hub_url", "https://banshi-api.ankaanka.org")
            ).strip()
            if official_url:
                origins.append(official_url)
        for idx, raw_hub in enumerate(self.config.get("extra_hubs") or [], start=1):
            parsed = _parse_extra_hub_entry(raw_hub, idx)
            if parsed and parsed.get("url"):
                origins.append(parsed["url"])
        return tuple(dict.fromkeys(origins))

    def _init_sources(self) -> None:
        if bool(self.config.get("official_hub_enabled", False)):
            official_url = str(
                self.config.get("official_hub_url", "https://banshi-api.ankaanka.org")
            ).strip()
            if official_url:
                official = HubSource(
                    source_id="hub:official-main",
                    base_url=official_url,
                    db=self.db,
                    hub_id="official-main",
                    enabled=True,
                    user_token=str(self.config.get("user_token", "") or ""),
                    max_nsfw=int(self.config.get("default_max_nsfw", 1)),
                    media_cache=self.media_cache,
                )
                self.sources.append(official)
                self.hub_sources[official.hub_id] = official

        for idx, raw_hub in enumerate(self.config.get("extra_hubs") or [], start=1):
            parsed = _parse_extra_hub_entry(raw_hub, idx)
            if not parsed:
                continue
            hub = HubSource(
                source_id=f"hub:{parsed['id']}",
                base_url=parsed["url"],
                db=self.db,
                hub_id=parsed["id"],
                enabled=parsed["enabled"],
                user_token=parsed["user_token"],
                tags=parsed["tags"],
                exclude_tags=parsed["exclude_tags"],
                max_nsfw=parsed["max_nsfw"],
                media_cache=self.media_cache,
            )
            self.sources.append(hub)
            self.hub_sources[hub.hub_id] = hub

        for idx, raw_rss in enumerate(self.config.get("rss_sources") or [], start=1):
            if isinstance(raw_rss, dict):
                url = str(raw_rss.get("url", "")).strip()
                sid = str(raw_rss.get("id") or f"rss:{idx}")
                tags = list(raw_rss.get("tags") or ["RSS"])
            else:
                url = str(raw_rss or "").strip()
                sid = f"rss:{idx}"
                tags = ["RSS"]
            if url:
                self.sources.append(
                    RssSource(
                        source_id=sid,
                        feed_url=url,
                        db=self.db,
                        default_tags=tags,
                        trusted_origins=self.trusted_origins,
                    )
                )

        local_groups = [str(g).strip() for g in (self.config.get("local_onebot_groups") or []) if str(g).strip()]
        if local_groups:
            self.local_onebot_source = LocalOneBotSource(
                db=self.db,
                source_groups=local_groups,
                emoji_threshold=int(self.config.get("local_emoji_threshold", 3)),
                capture_mode=self.local_capture_mode,
                media_cache=self.media_cache,
                skip_stickers=self.local_skip_stickers,
                media_only=self.local_media_only,
                filter_daily_chat=self.local_filter_daily_chat,
                min_text_length=self.local_min_text_length,
                chat_judge=self.chat_judge,
                filter_ads=self.local_filter_ads,
                ad_keywords=self.ad_filter_keywords,
            )
            self.sources.append(self.local_onebot_source)

    def _get_submit_hub(self) -> Optional[HubSource]:
        target_id = str(self.config.get("submit_hub_id", "official-main") or "official-main")
        if target_id in self.hub_sources:
            return self.hub_sources[target_id]
        for hub in self.hub_sources.values():
            if hub.enabled:
                return hub
        return None

    def _maybe_start_background_tasks(self) -> None:
        if any(not t.done() for t in self._bg_tasks):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._bg_tasks = [
            loop.create_task(self._sync_loop(), name="sowing_v2_sync"),
            loop.create_task(self._ambient_loop(), name="sowing_v2_ambient"),
            loop.create_task(self._feedback_loop(), name="sowing_v2_feedback"),
        ]

    async def sync_all_sources(self) -> list[Any]:
        results = []
        for src in self.sources:
            if not src.enabled:
                continue
            results.append(await src.sync())
        return results

    # ------------------------------------------------------------------
    # Control panel helpers (group discovery, hot config reload, manual triggers)
    # ------------------------------------------------------------------
    def persist_config(self) -> None:
        save_plugin_config(self._config_store, self.config)

    def onebot_instances(self) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for inst in list_platform_instances(self.context):
            pid, pname = get_platform_meta_pair(inst)
            if pname.lower() == "aiocqhttp" and pid:
                result[str(pid)] = inst
        return result

    def _normalize_group_spec(self, raw: Any) -> str:
        text = str(raw or "").strip()
        if not text:
            raise ValueError("请填写 QQ 群号或完整群会话标识。")
        if ":" in text:
            parts = text.split(":", 2)
            if len(parts) != 3 or parts[1] != "GroupMessage" or not parts[2].isdigit():
                raise ValueError(
                    "群会话标识格式无效，例如：napcat:GroupMessage:123456789。"
                )
            return f"{parts[0].strip()}:GroupMessage:{parts[2].strip()}"
        if not text.isdigit() or int(text) <= 0:
            raise ValueError("请输入有效的纯数字 QQ 群号或完整群会话标识。")
        return text

    def discovered_groups(self) -> list[dict[str, str]]:
        known: dict[str, str] = dict(self.group_names)

        def _ensure_entry(raw_spec: str) -> None:
            spec = str(raw_spec or "").strip()
            if not spec:
                return
            umo = resolve_session_umo(spec, context=self.context)
            gid = _extract_group_id_from_umo(umo)
            if umo not in known:
                known[umo] = f"QQ群 {gid}" if gid else umo

        for g in self.config.get("local_onebot_groups") or []:
            _ensure_entry(g)
        for g in self.config.get("target_groups") or []:
            _ensure_entry(g)

        items: list[dict[str, str]] = []
        for target, name in known.items():
            parts = target.split(":", 2)
            platform_id = parts[0] if len(parts) == 3 else "aiocqhttp"
            group_id = parts[2] if len(parts) == 3 else target
            items.append(
                {
                    "target": target,
                    "group_id": group_id,
                    "platform_id": platform_id,
                    "name": name,
                    "label": f"{name} · {platform_id}" if platform_id else name,
                }
            )
        items.sort(key=lambda row: (row["name"], row["target"]))
        return items

    async def refresh_groups(self) -> list[dict[str, str]]:
        async with self._group_lock:
            instances = self.onebot_instances()
            if not instances:
                raise ValueError("请先在 AstrBot 中连接 aiocqhttp 机器人。")

            async def _fetch_one(pid: str, inst: Any) -> dict[str, str]:
                getter = getattr(inst, "get_client", None)
                client = getter() if callable(getter) else getattr(inst, "bot", None)
                if not client:
                    raise RuntimeError("OneBot 实例尚未连接")
                rows = await asyncio.wait_for(
                    call_onebot_action(client, "get_group_list"), timeout=8
                )
                if not isinstance(rows, list):
                    raise RuntimeError("OneBot 返回的群列表格式异常")
                found: dict[str, str] = {}
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    gid = str(row.get("group_id", "")).strip()
                    if gid.isascii() and gid.isdecimal() and int(gid) > 0:
                        gname = str(row.get("group_name") or f"QQ群 {gid}")[:128]
                        found[f"{pid}:GroupMessage:{gid}"] = gname
                return found

            pids = list(instances.keys())
            results = await asyncio.gather(
                *(_fetch_one(pid, instances[pid]) for pid in pids),
                return_exceptions=True,
            )
            if not any(isinstance(r, dict) for r in results):
                raise ValueError("无法取得 QQ 群列表，请检查 OneBot 连接。")
            for pid, res in zip(pids, results):
                if not isinstance(res, dict):
                    logger.warning("Failed to load group list from %s: %s", pid, res)
                    continue
                self.group_names = {
                    k: v
                    for k, v in self.group_names.items()
                    if not k.startswith(f"{pid}:")
                }
                self.group_names.update(res)
        return self.discovered_groups()

    def _sync_local_source_from_config(self) -> None:
        raw_groups = [
            str(g).strip()
            for g in (self.config.get("local_onebot_groups") or [])
            if str(g).strip()
        ]
        normalized = {_extract_group_id_from_umo(g) for g in raw_groups if g}
        threshold = max(1, int(self.config.get("local_emoji_threshold", 3)))
        if self.local_onebot_source is None:
            if normalized:
                self.local_onebot_source = LocalOneBotSource(
                    db=self.db,
                    source_groups=raw_groups,
                    emoji_threshold=threshold,
                    capture_mode=self.local_capture_mode,
                    media_cache=self.media_cache,
                    skip_stickers=self.local_skip_stickers,
                    media_only=self.local_media_only,
                    filter_daily_chat=self.local_filter_daily_chat,
                    min_text_length=self.local_min_text_length,
                    chat_judge=self.chat_judge,
                    filter_ads=self.local_filter_ads,
                    ad_keywords=self.ad_filter_keywords,
                )
                self.sources.append(self.local_onebot_source)
                self.manual_pull_handler.sources = list(self.sources)
                self.admin_handler.sources = list(self.sources)
        else:
            self.local_onebot_source.source_groups = normalized
            self.local_onebot_source.capture_mode = self.local_capture_mode
            self.local_onebot_source.emoji_threshold = threshold
            self.local_onebot_source.media_cache = self.media_cache
            self.local_onebot_source.skip_stickers = self.local_skip_stickers
            self.local_onebot_source.media_only = self.local_media_only
            self.local_onebot_source.filter_daily_chat = self.local_filter_daily_chat
            self.local_onebot_source.min_text_length = self.local_min_text_length
            self.local_onebot_source.chat_judge = self.chat_judge
            self.local_onebot_source.filter_ads = self.local_filter_ads
            self.local_onebot_source.ad_keywords = list(self.ad_filter_keywords)
            self.local_onebot_source.enabled = bool(normalized)

    def _sync_official_hub_from_config(self, enabled: bool) -> None:
        official = self.hub_sources.get("official-main")
        if enabled:
            if official is None:
                official_url = str(
                    self.config.get("official_hub_url", "https://banshi-api.ankaanka.org")
                ).strip()
                if official_url:
                    official = HubSource(
                        source_id="hub:official-main",
                        base_url=official_url,
                        db=self.db,
                        hub_id="official-main",
                        enabled=True,
                        user_token=str(self.config.get("user_token", "") or ""),
                        max_nsfw=int(self.config.get("default_max_nsfw", 1)),
                        media_cache=self.media_cache,
                    )
                    self.sources.append(official)
                    self.hub_sources[official.hub_id] = official
                    self.manual_pull_handler.sources = list(self.sources)
                    self.admin_handler.sources = list(self.sources)
            else:
                official.enabled = True
        elif official is not None:
            official.enabled = False

    def is_source_group(self, group_umo: str, event: Any = None) -> bool:
        """Return True strictly when the message/target belongs to a configured source QQ group."""
        umo_str = str(group_umo or "").strip()
        if ":" in umo_str:
            parts = umo_str.split(":", 2)
            if len(parts) == 3 and parts[1] not in ("GroupMessage", "OtherMessage"):
                return False

        gid = ""
        if event is not None and callable(getattr(event, "get_group_id", None)):
            try:
                raw_gid = event.get_group_id()
                if raw_gid:
                    gid = _extract_group_id_from_umo(str(raw_gid))
            except Exception:
                gid = ""
        if not gid:
            gid = _extract_group_id_from_umo(umo_str)
        if not gid:
            return False

        source_gids = {
            _extract_group_id_from_umo(g)
            for g in (self.config.get("local_onebot_groups") or [])
            if str(g).strip()
        }
        if self.local_onebot_source is not None:
            source_gids.update(self.local_onebot_source.source_groups)
        return gid in source_gids

    def should_silence_source_group(self, group_umo: str, event: Any = None) -> bool:
        """Return True when source-group absolute silence protection applies."""
        return bool(self.source_group_silent and self.is_source_group(group_umo, event=event))

    def _prune_source_groups_from_targets(self) -> None:
        if not self.source_group_silent:
            return
        source_gids = {
            _extract_group_id_from_umo(g)
            for g in (self.config.get("local_onebot_groups") or [])
            if str(g).strip()
        }
        if not source_gids:
            return
        raw_targets = [
            str(g).strip()
            for g in (self.config.get("target_groups") or [])
            if str(g).strip()
        ]
        filtered = [
            g for g in raw_targets if _extract_group_id_from_umo(g) not in source_gids
        ]
        if len(filtered) != len(raw_targets):
            self.config["target_groups"] = filtered

    def get_panel_settings(self) -> dict[str, Any]:
        return {
            "delivery_mode": self.delivery_mode,
            "schedule_interval_sec": self.schedule_interval_sec,
            "local_capture_mode": self.local_capture_mode,
            "source_group_silent": self.source_group_silent,
            "local_skip_stickers": self.local_skip_stickers,
            "local_filter_daily_chat": self.local_filter_daily_chat,
            "local_media_only": self.local_media_only,
            "local_min_text_length": self.local_min_text_length,
            "local_filter_ads": self.local_filter_ads,
            "ad_filter_keywords": list(self.ad_filter_keywords),
            "local_emoji_threshold": int(self.config.get("local_emoji_threshold", 3)),
            "quiet_hours": str(self.config.get("quiet_hours", "") or ""),
            "qq_native_forward": bool(self.config.get("qq_native_forward", True)),
            "official_hub_enabled": bool(self.config.get("official_hub_enabled", False)),
            "llm_comment_prob": float(self.config.get("llm_comment_prob", 0.0)),
        }

    def apply_runtime_settings(self, updates: dict[str, Any]) -> dict[str, Any]:
        if "delivery_mode" in updates:
            mode = str(updates["delivery_mode"]).strip().lower()
            if mode not in ("schedule", "ambient"):
                raise ValueError("自动搬运模式仅支持 schedule 或 ambient。")
            self.delivery_mode = mode
            self.config["delivery_mode"] = mode

        if "schedule_interval_sec" in updates:
            interval = int(updates["schedule_interval_sec"])
            if not (10 <= interval <= 86400):
                raise ValueError("定时搬运间隔须在 10 到 86400 秒之间。")
            self.schedule_interval_sec = interval
            self.config["schedule_interval_sec"] = interval

        if "local_capture_mode" in updates:
            cmode = str(updates["local_capture_mode"]).strip().lower()
            if cmode not in ("latest", "emoji_like"):
                raise ValueError("本地采集模式仅支持 latest 或 emoji_like。")
            self.local_capture_mode = cmode
            self.config["local_capture_mode"] = cmode

        if "source_group_silent" in updates:
            self.source_group_silent = bool(updates["source_group_silent"])
            self.config["source_group_silent"] = self.source_group_silent
            if self.source_group_silent:
                self._prune_source_groups_from_targets()

        clear_latest_cache = False
        if "local_skip_stickers" in updates:
            new_skip = bool(updates["local_skip_stickers"])
            if new_skip != self.local_skip_stickers:
                clear_latest_cache = True
            self.local_skip_stickers = new_skip
            self.config["local_skip_stickers"] = new_skip

        if "local_filter_daily_chat" in updates:
            new_filter_chat = bool(updates["local_filter_daily_chat"])
            if new_filter_chat != self.local_filter_daily_chat:
                clear_latest_cache = True
            self.local_filter_daily_chat = new_filter_chat
            self.config["local_filter_daily_chat"] = new_filter_chat

        if "local_media_only" in updates:
            new_media = bool(updates["local_media_only"])
            if new_media != self.local_media_only:
                clear_latest_cache = True
            self.local_media_only = new_media
            self.config["local_media_only"] = new_media

        if "local_min_text_length" in updates:
            raw_min_len = updates["local_min_text_length"]
            if isinstance(raw_min_len, bool):
                raise ValueError("纯文字最短字数须为整数。")
            min_len = int(raw_min_len)
            if not (0 <= min_len <= 2000):
                raise ValueError("纯文字最短字数须在 0 到 2000 之间。")
            if min_len != self.local_min_text_length:
                clear_latest_cache = True
            self.local_min_text_length = min_len
            self.config["local_min_text_length"] = min_len

        if "local_filter_ads" in updates:
            new_filter_ads = bool(updates["local_filter_ads"])
            if new_filter_ads != self.local_filter_ads:
                clear_latest_cache = True
            self.local_filter_ads = new_filter_ads
            self.config["local_filter_ads"] = new_filter_ads

        if "ad_filter_keywords" in updates:
            new_kws = normalize_ad_keywords(updates["ad_filter_keywords"])
            if new_kws != self.ad_filter_keywords:
                clear_latest_cache = True
            self.ad_filter_keywords = new_kws
            self.config["ad_filter_keywords"] = list(new_kws)

        if clear_latest_cache and self.local_onebot_source is not None:
            self.local_onebot_source._latest_items.clear()

        if "local_emoji_threshold" in updates:
            threshold = int(updates["local_emoji_threshold"])
            if not (1 <= threshold <= 100):
                raise ValueError("贴表情阈值须在 1 到 100 之间。")
            self.config["local_emoji_threshold"] = threshold

        if "quiet_hours" in updates:
            qh = str(updates["quiet_hours"] or "").strip()
            if qh and parse_quiet_hours(qh) is None:
                raise ValueError("免打扰时段格式无效，请留空或填写 HH:MM-HH:MM（如 01:00-08:00）。")
            self.config["quiet_hours"] = qh
            self.default_group_settings["quiet_hours"] = qh
            self.air_reader.default_quiet_hours = qh

        if "qq_native_forward" in updates:
            val = bool(updates["qq_native_forward"])
            self.config["qq_native_forward"] = val
            self.sink.qq_native_forward = val

        if "official_hub_enabled" in updates:
            val = bool(updates["official_hub_enabled"])
            self.config["official_hub_enabled"] = val
            self._sync_official_hub_from_config(val)

        if "llm_comment_prob" in updates:
            prob = float(updates["llm_comment_prob"])
            if not (0.0 <= prob <= 1.0):
                raise ValueError("LLM 吐槽概率须在 0.0 到 1.0 之间。")
            self.config["llm_comment_prob"] = prob
            self.default_group_settings["llm_comment_prob"] = prob

        self.meme_filter.filter_ads = self.local_filter_ads
        self.meme_filter.ad_keywords = list(self.ad_filter_keywords)
        self.meme_filter.local_media_only = self.local_media_only
        self.meme_filter.local_filter_daily_chat = self.local_filter_daily_chat
        self.meme_filter.local_min_text_length = self.local_min_text_length
        self.manual_pull_handler.default_group_settings = dict(self.default_group_settings)
        self.manual_pull_handler.local_filter_daily_chat = self.local_filter_daily_chat
        self.admin_handler.default_group_settings = dict(self.default_group_settings)
        self.admin_handler.delivery_mode = self.delivery_mode
        self.admin_handler.schedule_interval_sec = self.schedule_interval_sec
        self.admin_handler.local_capture_mode = self.local_capture_mode
        self.admin_handler.local_filter_ads = self.local_filter_ads
        self.admin_handler.ad_filter_keywords = list(self.ad_filter_keywords)
        self.admin_handler.local_filter_daily_chat = self.local_filter_daily_chat
        self.admin_handler.local_media_only = self.local_media_only
        self.admin_handler.local_min_text_length = self.local_min_text_length
        self._sync_local_source_from_config()
        self.persist_config()
        self._schedule_wake.set()
        return self.get_panel_settings()

    def list_source_group_entries(self) -> list[dict[str, str]]:
        known_by_target = {g["target"]: g for g in self.discovered_groups()}
        entries: list[dict[str, str]] = []
        seen_gid: set[str] = set()
        for raw in self.config.get("local_onebot_groups") or []:
            spec = str(raw or "").strip()
            if not spec:
                continue
            gid = _extract_group_id_from_umo(spec)
            if gid in seen_gid:
                continue
            seen_gid.add(gid)
            umo = resolve_session_umo(spec, context=self.context)
            info = known_by_target.get(umo)
            entries.append(
                {
                    "spec": spec,
                    "group_id": gid,
                    "target": umo,
                    "name": info["name"] if info else f"QQ群 {gid}",
                }
            )
        return entries

    def update_source_groups(self, action: str, group: Any) -> list[dict[str, str]]:
        act = str(action or "").strip().lower()
        raw_list = [
            str(g).strip()
            for g in (self.config.get("local_onebot_groups") or [])
            if str(g).strip()
        ]
        if act == "add":
            spec = self._normalize_group_spec(group)
            gid = _extract_group_id_from_umo(spec)
            if any(_extract_group_id_from_umo(g) == gid for g in raw_list):
                raise ValueError(f"源群 {gid} 已在列表中。")
            raw_list.append(spec)
        elif act == "remove":
            spec = str(group or "").strip()
            gid = _extract_group_id_from_umo(spec)
            raw_list = [g for g in raw_list if _extract_group_id_from_umo(g) != gid]
        else:
            raise ValueError("未知的源群操作。")
        self.config["local_onebot_groups"] = raw_list
        if act == "add" and self.source_group_silent:
            self._prune_source_groups_from_targets()
        self._sync_local_source_from_config()
        self.persist_config()
        self._schedule_wake.set()
        return self.list_source_group_entries()

    def list_target_group_entries(self) -> list[dict[str, Any]]:
        known_by_target = {g["target"]: g for g in self.discovered_groups()}
        entries: list[dict[str, Any]] = []
        seen_umo: set[str] = set()
        for raw in self.config.get("target_groups") or []:
            spec = str(raw or "").strip()
            if not spec:
                continue
            umo = resolve_session_umo(spec, context=self.context)
            if umo in seen_umo:
                continue
            seen_umo.add(umo)
            gid = _extract_group_id_from_umo(umo)
            cfg = self.db.get_group_settings(umo, defaults=self.default_group_settings)
            info = known_by_target.get(umo)
            entries.append(
                {
                    "spec": spec,
                    "target": umo,
                    "group_id": gid,
                    "name": info["name"] if info else f"QQ群 {gid}",
                    "enabled": bool(cfg.get("enabled", True)),
                    "quiet_hours": str(cfg.get("quiet_hours", "") or ""),
                    "last_sent_at": self.db.get_last_sent_time(umo) or 0,
                }
            )
        return entries

    def update_target_groups(
        self, action: str, target: Any, *, enabled: Optional[bool] = None
    ) -> list[dict[str, Any]]:
        act = str(action or "").strip().lower()
        raw_list = [
            str(g).strip()
            for g in (self.config.get("target_groups") or [])
            if str(g).strip()
        ]
        if act == "add":
            spec = self._normalize_group_spec(target)
            new_umo = resolve_session_umo(spec, context=self.context)
            if self.should_silence_source_group(new_umo):
                raise ValueError("该群已是搬屎源群，已开启源群禁言保护，禁止设为目标群。")
            if any(resolve_session_umo(g, context=self.context) == new_umo for g in raw_list):
                raise ValueError("该目标群已在列表中。")
            raw_list.append(spec)
            self.config["target_groups"] = raw_list
            self.db.upsert_group_settings(
                new_umo, defaults=self.default_group_settings, enabled=True
            )
        elif act == "remove":
            spec = str(target or "").strip()
            rem_umo = resolve_session_umo(spec, context=self.context)
            rem_gid = _extract_group_id_from_umo(spec)
            raw_list = [
                g
                for g in raw_list
                if resolve_session_umo(g, context=self.context) != rem_umo
                and _extract_group_id_from_umo(g) != rem_gid
            ]
            self.config["target_groups"] = raw_list
        elif act == "toggle":
            spec = str(target or "").strip()
            tgt_umo = resolve_session_umo(spec, context=self.context)
            cfg = self.db.get_group_settings(tgt_umo, defaults=self.default_group_settings)
            new_enabled = (not cfg.get("enabled", True)) if enabled is None else bool(enabled)
            self.db.upsert_group_settings(
                tgt_umo, defaults=self.default_group_settings, enabled=new_enabled
            )
        else:
            raise ValueError("未知的目标群操作。")
        self.persist_config()
        self._schedule_wake.set()
        return self.list_target_group_entries()

    def list_latest_source_items(self) -> list[dict[str, Any]]:
        if self.local_onebot_source is None:
            return []
        known_by_gid = {
            g["group_id"]: g["name"] for g in self.discovered_groups()
        }
        rows: list[dict[str, Any]] = []
        for gid, ts, item in self.local_onebot_source.get_latest_items():
            img_count = 0
            for block in item.blocks:
                if block.type in ("image", "gif"):
                    img_count += 1
                elif block.type == "chat_record":
                    for node in block.messages:
                        for part in node.content:
                            if part.type in ("image", "gif"):
                                img_count += 1
            rows.append(
                {
                    "group_id": gid,
                    "group_name": known_by_gid.get(gid, f"QQ群 {gid}"),
                    "msg_ts": int(ts),
                    "uid": item.uid,
                    "summary": (
                        item.summary.strip()
                        or item.title.strip()
                        or item.plain_text_preview(100)
                        or "（图片/转发消息）"
                    )[:100],
                    "types": sorted(item.content_types()),
                    "image_count": img_count,
                }
            )
        return rows

    async def deliver_now_to_target(self, target: Any) -> dict[str, Any]:
        spec = self._normalize_group_spec(target)
        group_umo = resolve_session_umo(spec, context=self.context)
        if self.should_silence_source_group(group_umo):
            raise ValueError("该群是搬屎源群，已开启源群禁言保护，禁止向源群发言。")
        use_local_latest = (
            self.local_onebot_source is not None
            and self.local_onebot_source.enabled
            and self.local_onebot_source.capture_mode == "latest"
        )
        if use_local_latest and self.local_onebot_source is not None:
            await self.refresh_local_latest()
            target_gid = _extract_group_id_from_umo(group_umo)
            cfg = self.db.get_group_settings(group_umo, defaults=self.default_group_settings)
            max_nsfw = int(cfg.get("max_nsfw", 1))
            blocked_tags = cfg.get("blocked_tags") or []
            candidate = None
            for src_gid, _ts, item in self.local_onebot_source.get_latest_items():
                if src_gid == target_gid:
                    continue
                if self.dedup.is_sent_to_group(group_umo, item):
                    continue
                if not self.meme_filter.matches(
                    item, max_nsfw=max_nsfw, blocked_tags=blocked_tags
                ):
                    continue
                candidate = item
                break
            if candidate is None:
                history_fn = build_onebot_get_group_msg_history_fn(
                    context=self.context, group_umo=group_umo
                )
                fwd_fn = build_onebot_get_forward_msg_fn(
                    context=self.context, group_umo=group_umo
                )
                img_fn = build_onebot_get_image_fn(
                    context=self.context, group_umo=group_umo
                )
                candidate = await self.local_onebot_source.find_next_unsent_from_history(
                    history_fn,
                    is_already_sent=lambda uid: self.db.is_sent(group_umo, uid),
                    exclude_group_id=target_gid,
                    get_forward_msg=fwd_fn,
                    get_image=img_fn,
                )
                if candidate is not None and not self.meme_filter.matches(
                    candidate, max_nsfw=max_nsfw, blocked_tags=blocked_tags
                ):
                    candidate = None
            if candidate is not None:
                res = await self.manual_pull_handler.deliver_item(
                    candidate, group_umo, trigger_type="panel"
                )
                if not res.ok:
                    raise ValueError(res.message or "发送失败，请检查机器人连接和群权限。")
                return {"target": group_umo, "item_uid": candidate.uid}

            has_remote_source = any(
                src.enabled and src.source_type != "local" for src in self.sources
            )
            if not has_remote_source:
                raise ValueError("源群近期消息都已搬运过啦，等源群发新消息后再试。")

        # Fallback: pick any unsent cached item (or replenish)
        res = await self.manual_pull_handler.pull_and_deliver(
            group_umo, trigger_type="panel"
        )
        if not res.ok:
            raise ValueError(res.message or "源群暂无新的未发消息可搬运。")
        return {"target": group_umo, "item_uid": res.item.uid if res.item else ""}

    async def refresh_local_latest(
        self,
        *,
        get_group_msg_history: Optional[Any] = None,
        get_forward_msg: Optional[Any] = None,
        get_image: Optional[Any] = None,
        self_id: str = "",
        count: int = 50,
    ) -> list[Any]:
        """Actively refresh latest message from configured OneBot source groups."""
        if (
            self.local_onebot_source is None
            or not self.local_onebot_source.enabled
            or self.local_onebot_source.capture_mode != "latest"
        ):
            return []
        history_fn = get_group_msg_history or build_onebot_get_group_msg_history_fn(
            context=self.context
        )
        if history_fn is None:
            self.panel_status["last_capture_error"] = "未检测到已连接的 OneBot (aiocqhttp) 客户端"
            return []
        fwd_fn = get_forward_msg or build_onebot_get_forward_msg_fn(context=self.context)
        img_fn = get_image or build_onebot_get_image_fn(context=self.context)
        try:
            items = await self.local_onebot_source.refresh_latest_from_history(
                history_fn,
                get_forward_msg=fwd_fn,
                get_image=img_fn,
                self_id=self_id,
                count=count,
            )
            self.panel_status["last_capture_at"] = int(time.time())
            self.panel_status["last_capture_error"] = ""
            return items
        except Exception as exc:
            self.panel_status["last_capture_at"] = int(time.time())
            self.panel_status["last_capture_error"] = str(exc)
            raise

    async def run_scheduled_tick(
        self,
        *,
        now_dt: Optional[datetime] = None,
        get_group_msg_history: Optional[Any] = None,
        get_forward_msg: Optional[Any] = None,
        self_id: str = "",
    ) -> list[str]:
        """Fixed-interval scheduled delivery: bypasses AirReader and delivers the latest unsent message."""
        dt = now_dt if now_dt is not None else datetime.now()
        delivered_groups: list[str] = []
        raw_targets = [
            str(g).strip() for g in (self.config.get("target_groups") or []) if str(g).strip()
        ]
        target_groups = list(
            dict.fromkeys(
                resolve_session_umo(g, context=self.context) for g in raw_targets if g
            )
        )
        if not target_groups:
            return delivered_groups

        use_local_latest = (
            self.local_onebot_source is not None
            and self.local_onebot_source.enabled
            and self.local_onebot_source.capture_mode == "latest"
        )
        if use_local_latest:
            await self.refresh_local_latest(
                get_group_msg_history=get_group_msg_history,
                get_forward_msg=get_forward_msg,
                self_id=self_id,
            )

        for group_umo in target_groups:
            if self.should_silence_source_group(group_umo):
                continue
            cfg = self.db.get_group_settings(group_umo, defaults=self.default_group_settings)
            if not cfg.get("enabled", True):
                continue
            quiet_spec = str(cfg.get("quiet_hours", "") or "").strip()
            if quiet_spec and is_in_quiet_hours(dt, quiet_spec):
                continue

            if use_local_latest and self.local_onebot_source is not None:
                target_gid = _extract_group_id_from_umo(group_umo)
                max_nsfw = int(cfg.get("max_nsfw", 1))
                blocked_tags = cfg.get("blocked_tags") or []
                candidate = None
                for src_gid, _ts, item in self.local_onebot_source.get_latest_items():
                    if src_gid == target_gid:
                        continue
                    if self.dedup.is_sent_to_group(group_umo, item):
                        continue
                    if not self.meme_filter.matches(
                        item, max_nsfw=max_nsfw, blocked_tags=blocked_tags
                    ):
                        continue
                    candidate = item
                    break
                if candidate is None:
                    continue
                res = await self.manual_pull_handler.deliver_item(
                    candidate, group_umo, trigger_type="schedule"
                )
                if res.ok:
                    logger.info(
                        "Scheduled delivery succeeded: %s -> %s", candidate.uid, group_umo
                    )
                    delivered_groups.append(group_umo)
                else:
                    logger.warning(
                        "Scheduled delivery failed for %s -> %s: %s",
                        candidate.uid,
                        group_umo,
                        res.message,
                    )
            else:
                res = await self.manual_pull_handler.pull_and_deliver(
                    group_umo, trigger_type="schedule"
                )
                if res.ok:
                    delivered_groups.append(group_umo)
        self.panel_status["last_tick_at"] = int(time.time())
        self.panel_status["last_tick_delivered"] = len(delivered_groups)
        self.panel_status["last_tick_error"] = ""
        return delivered_groups

    async def run_ambient_tick(self) -> list[str]:
        """Evaluate all target groups with AirReader and deliver to LULL_READY groups."""
        delivered_groups: list[str] = []
        raw_targets = [
            str(g).strip() for g in (self.config.get("target_groups") or []) if str(g).strip()
        ]
        target_groups = list(
            dict.fromkeys(
                resolve_session_umo(g, context=self.context) for g in raw_targets if g
            )
        )
        for group_umo in target_groups:
            if self.should_silence_source_group(group_umo):
                continue
            cfg = self.db.get_group_settings(group_umo, defaults=self.default_group_settings)
            if not cfg.get("enabled", True) or not cfg.get("ambient_enabled", True):
                continue
            air = self.air_reader.evaluate(
                group_umo,
                quiet_hours=cfg["quiet_hours"],
                cooldown_sec=int(cfg["cooldown_sec"]),
            )
            if not air.can_send:
                continue
            res = await self.manual_pull_handler.pull_and_deliver(
                group_umo, trigger_type="ambient"
            )
            if res.ok:
                delivered_groups.append(group_umo)
        self.panel_status["last_tick_at"] = int(time.time())
        self.panel_status["last_tick_delivered"] = len(delivered_groups)
        self.panel_status["last_tick_error"] = ""
        return delivered_groups

    async def _sync_loop(self) -> None:
        interval = max(30, int(self.config.get("sync_interval_sec", 300)))
        while True:
            try:
                await self.sync_all_sources()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Background sync error: %s", exc)
            await asyncio.sleep(interval)

    async def _wait_schedule(self, timeout_sec: float) -> None:
        try:
            await asyncio.wait_for(
                self._schedule_wake.wait(), timeout=max(1.0, float(timeout_sec))
            )
        except asyncio.TimeoutError:
            pass
        finally:
            self._schedule_wake.clear()

    async def _ambient_loop(self) -> None:
        initial_delay = min(10, self.schedule_interval_sec) if self.delivery_mode == "schedule" else 15
        await self._wait_schedule(initial_delay)
        while True:
            if self.delivery_mode == "schedule":
                try:
                    await self.run_scheduled_tick()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self.panel_status["last_tick_at"] = int(time.time())
                    self.panel_status["last_tick_error"] = str(exc)
                    logger.warning("Scheduled tick error: %s", exc)
                await self._wait_schedule(self.schedule_interval_sec)
            else:
                interval = max(15, int(self.config.get("ambient_check_interval_sec", 60)))
                try:
                    await self.run_ambient_tick()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self.panel_status["last_tick_at"] = int(time.time())
                    self.panel_status["last_tick_error"] = str(exc)
                    logger.warning("Ambient tick error: %s", exc)
                await self._wait_schedule(interval)

    async def _feedback_loop(self) -> None:
        interval = max(30, int(self.config.get("feedback_flush_interval_sec", 120)))
        while True:
            await asyncio.sleep(interval)
            try:
                await self.feedback_collector.flush(self.hub_sources)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Feedback flush error: %s", exc)

    # ------------------------------------------------------------------
    # Commands
    # ------------------------------------------------------------------
    @filter.command("来坨史", alias={"搬史", "搬屎", "来坨屎"})
    async def cmd_manual_pull(self, event: AstrMessageEvent, tag: str = ""):
        group_umo = extract_event_umo(event)
        if self.should_silence_source_group(group_umo, event=event):
            clear_event_result(event)
            stop_event_propagation(event)
            return
        user_id = extract_sender_id(event)
        is_admin = _is_bot_admin(event, self.context)
        resolved_tag = extract_command_tail(
            event, ("来坨史", "搬史", "搬屎", "来坨屎"), fallback_arg=tag
        )
        wait_sec = self.pull_rate_limiter.check_and_record(
            "manual_pull", group_umo=group_umo, user_id=user_id, bypass=is_admin
        )
        if wait_sec > 0.0:
            yield event.plain_result(f"手速太快啦，请 {math.ceil(wait_sec)} 秒后再来坨史~")
            stop_event_propagation(event)
            return
        if (
            not resolved_tag
            and self.local_onebot_source is not None
            and self.local_onebot_source.enabled
            and self.local_onebot_source.capture_mode == "latest"
        ):
            try:
                self_id = ""
                if callable(getattr(event, "get_self_id", None)):
                    try:
                        self_id = str(event.get_self_id() or "").strip()
                    except Exception:
                        self_id = ""
                history_fn = build_onebot_get_group_msg_history_fn(
                    context=self.context, group_umo=group_umo, event=event
                )
                fwd_fn = build_onebot_get_forward_msg_fn(
                    context=self.context, group_umo=group_umo, event=event
                )
                img_fn = build_onebot_get_image_fn(
                    context=self.context, group_umo=group_umo, event=event
                )
                await self.refresh_local_latest(
                    get_group_msg_history=history_fn,
                    get_forward_msg=fwd_fn,
                    get_image=img_fn,
                    self_id=self_id,
                )
                target_gid = _extract_group_id_from_umo(group_umo)
                cfg = self.db.get_group_settings(
                    group_umo, defaults=self.default_group_settings
                )
                max_nsfw = int(cfg.get("max_nsfw", 1))
                blocked_tags = cfg.get("blocked_tags") or []
                for src_gid, _ts, item in self.local_onebot_source.get_latest_items():
                    if src_gid == target_gid:
                        continue
                    if self.dedup.is_sent_to_group(group_umo, item):
                        continue
                    if not self.meme_filter.matches(
                        item, max_nsfw=max_nsfw, blocked_tags=blocked_tags
                    ):
                        continue
                    res = await self.manual_pull_handler.deliver_item(
                        item, group_umo, trigger_type="manual", event=event
                    )
                    if not res.ok and res.message:
                        yield event.plain_result(res.message)
                    stop_event_propagation(event)
                    return
                next_item = await self.local_onebot_source.find_next_unsent_from_history(
                    history_fn,
                    is_already_sent=lambda uid: self.db.is_sent(group_umo, uid),
                    exclude_group_id=target_gid,
                    get_forward_msg=fwd_fn,
                    get_image=img_fn,
                    self_id=self_id,
                )
                if next_item is not None and self.meme_filter.matches(
                    next_item, max_nsfw=max_nsfw, blocked_tags=blocked_tags
                ):
                    res = await self.manual_pull_handler.deliver_item(
                        next_item, group_umo, trigger_type="manual", event=event
                    )
                    if not res.ok and res.message:
                        yield event.plain_result(res.message)
                    stop_event_propagation(event)
                    return
            except Exception as exc:
                logger.debug("Manual latest refresh skipped/failed: %s", exc)
        res = await self.manual_pull_handler.pull_and_deliver(
            group_umo, tag=resolved_tag, trigger_type="manual", event=event
        )
        if not res.ok and res.message:
            yield event.plain_result(res.message)
        stop_event_propagation(event)

    @filter.command("投稿")
    async def cmd_submit(self, event: AstrMessageEvent, tags_or_note: str = ""):
        group_umo = extract_event_umo(event)
        if self.should_silence_source_group(group_umo, event=event):
            clear_event_result(event)
            stop_event_propagation(event)
            return
        if self.submit_handler is None:
            yield event.plain_result("当前未启用任何 Hub，无法使用 /投稿。")
            stop_event_propagation(event)
            return
        user_id = extract_sender_id(event)
        is_admin = _is_bot_admin(event, self.context)
        wait_sec = self.submit_rate_limiter.check_and_record(
            "submit", group_umo=group_umo, user_id=user_id, bypass=is_admin
        )
        if wait_sec > 0.0:
            yield event.plain_result(f"投稿太频繁啦，请 {math.ceil(wait_sec)} 秒后再试~")
            stop_event_propagation(event)
            return
        full_args = extract_command_tail(
            event, ("投稿",), fallback_arg=tags_or_note
        )
        parts = await extract_submission_parts_async(
            event,
            context=self.context,
            command_names=("投稿",),
            log_debug=logger.debug,
        )
        tags = [t.lstrip("#") for t in full_args.split() if t.startswith("#")]
        note = " ".join(t for t in full_args.split() if not t.startswith("#")).strip()
        text = parts["text"] or note
        res = await self.submit_handler.submit(
            text=text,
            title=note[:60] if note else "",
            tags=tags,
            images=parts["images"],
            chat_nodes=parts["chat_nodes"],
            videos=parts["videos"],
            is_bot_admin=is_admin,
        )
        yield event.plain_result(res.message)
        stop_event_propagation(event)

    @filter.command("烂史")
    async def cmd_report(self, event: AstrMessageEvent, reason: str = ""):
        group_umo = extract_event_umo(event)
        if self.should_silence_source_group(group_umo, event=event):
            clear_event_result(event)
            stop_event_propagation(event)
            return
        user_id = extract_sender_id(event)
        quoted_id = _extract_quoted_msg_id(event)
        full_reason = extract_command_tail(
            event, ("烂史",), fallback_arg=reason
        )
        res = self.report_handler.handle_report(
            group_umo=group_umo,
            user_id=user_id,
            quoted_bot_msg_id=quoted_id,
            raw_reason=full_reason,
        )
        yield event.plain_result(res.message)
        stop_event_propagation(event)

    @filter.command("史库")
    async def cmd_admin(self, event: AstrMessageEvent, args: str = ""):
        group_umo = extract_event_umo(event)
        if self.should_silence_source_group(group_umo, event=event):
            clear_event_result(event)
            stop_event_propagation(event)
            return
        authorized = _is_group_or_bot_admin(event, self.context)
        full_args = extract_command_tail(
            event, ("史库",), fallback_arg=args
        )
        platform_name = detect_platform_type(
            group_umo, context=self.context, event=event
        )
        reply = self.admin_handler.handle(
            group_umo,
            full_args,
            is_authorized=authorized,
            platform_name=platform_name,
        )
        yield event.plain_result(reply)
        stop_event_propagation(event)

    # ------------------------------------------------------------------
    # Passive group message & OneBot notice hooks
    # ------------------------------------------------------------------
    @filter.on_decorating_result(priority=100000)
    async def on_decorating_result_source_guard(self, event: AstrMessageEvent):
        """Final send-stage guard: never allow any reply/result to be sent into silenced source groups."""
        group_umo = extract_event_umo(event)
        if self.should_silence_source_group(group_umo, event=event):
            clear_event_result(event)
            stop_event_propagation(event)

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE, priority=100000)
    async def on_group_message(self, event: AstrMessageEvent):
        group_umo = extract_event_umo(event)
        if not group_umo:
            return

        silenced = self.should_silence_source_group(group_umo, event=event)

        # Route OneBot v11 notice events (e.g. group_msg_emoji_like) without counting as chat
        notice = extract_onebot_notice(event)
        if notice is not None:
            if notice.get("notice_type") == "group_msg_emoji_like":
                get_msg_fn = build_onebot_get_msg_fn(
                    context=self.context, group_umo=group_umo, event=event
                )
                await self.handle_onebot_notice(
                    notice, group_umo=group_umo, get_msg=get_msg_fn
                )
            if silenced:
                clear_event_result(event)
                stop_event_propagation(event)
            return

        self.air_reader.record_human_message(group_umo)

        # Real-time capture of the latest message from configured OneBot source groups
        if (
            self.local_onebot_source is not None
            and self.local_onebot_source.enabled
            and self.local_onebot_source.capture_mode == "latest"
        ):
            gid = _extract_group_id_from_umo(group_umo)
            if self.local_onebot_source.matches_group(gid):
                payload = _build_onebot_payload_from_event(event, gid)
                if payload is not None:
                    self_id = ""
                    if callable(getattr(event, "get_self_id", None)):
                        try:
                            self_id = str(event.get_self_id() or "").strip()
                        except Exception:
                            self_id = ""
                    fwd_fn = build_onebot_get_forward_msg_fn(
                        context=self.context, group_umo=group_umo, event=event
                    )
                    img_fn = build_onebot_get_image_fn(
                        context=self.context, group_umo=group_umo, event=event
                    )
                    try:
                        await self.local_onebot_source.capture_latest_message(
                            gid,
                            payload,
                            self_id=self_id,
                            get_forward_msg=fwd_fn,
                            get_image=img_fn,
                        )
                    except Exception as exc:
                        logger.debug("Realtime latest capture failed for %s: %s", gid, exc)

        # Hard silence guard for source groups: stop propagation AFTER passive capture
        if silenced:
            clear_event_result(event)
            stop_event_propagation(event)
            return

        quoted_id = _extract_quoted_msg_id(event)
        if quoted_id:
            user_id = extract_sender_id(event)
            msg_text = str(event.get_message_str()) if hasattr(event, "get_message_str") else ""
            # Skip explicit plugin commands (e.g. `/烂史 火星`) so they are not double-counted as reply text
            is_plugin_cmd = bool(
                msg_text
                and extract_command_tail(
                    event, ("来坨史", "搬史", "搬屎", "来坨屎", "投稿", "烂史", "史库"), fallback_arg="__NONE__"
                )
                != "__NONE__"
            )
            if user_id and msg_text and not is_plugin_cmd:
                self.feedback_collector.collect_reply_text(
                    group_umo=group_umo,
                    quoted_bot_msg_id=quoted_id,
                    user_id=user_id,
                    reply_text=msg_text,
                    hub_sources=self.hub_sources,
                )

    async def handle_onebot_notice(
        self,
        raw_event: dict[str, Any],
        *,
        group_umo: str = "",
        get_msg: Optional[Any] = None,
    ) -> None:
        """Process OneBot v11 notice.group_msg_emoji_like for local collection & crowd feedback."""
        if raw_event.get("notice_type") != "group_msg_emoji_like":
            return

        effective_get_msg = get_msg or build_onebot_get_msg_fn(
            context=self.context, group_umo=group_umo
        )
        if self.local_onebot_source is not None:
            await self.local_onebot_source.handle_emoji_like_event(
                raw_event, get_msg=effective_get_msg
            )

        # Also check if group members reacted to a bot-sent meme for anonymous feedback
        gid = str(raw_event.get("group_id", "")).strip()
        umo = group_umo or (resolve_session_umo(gid, context=self.context) if gid else "")
        mid = str(raw_event.get("message_id", "")).strip()
        uid = str(raw_event.get("user_id", "")).strip()
        is_add = bool(raw_event.get("is_add", True))
        if umo and mid and uid:
            for like_item in raw_event.get("likes") or []:
                if isinstance(like_item, dict):
                    emoji_id = str(like_item.get("emoji_id", ""))
                    self.feedback_collector.collect_emoji_like(
                        group_umo=umo,
                        bot_msg_id=mid,
                        user_id=uid,
                        emoji_id=emoji_id,
                        is_add=is_add,
                        hub_sources=self.hub_sources,
                    )

    async def terminate(self) -> None:
        """Gracefully cancel background loops and release sockets/DB."""
        for task in self._bg_tasks:
            task.cancel()
        if self._bg_tasks:
            await asyncio.gather(*self._bg_tasks, return_exceptions=True)
        self._bg_tasks.clear()

        for src in self.sources:
            await src.close()
        await self.media_cache.close()
        self.db.close()
