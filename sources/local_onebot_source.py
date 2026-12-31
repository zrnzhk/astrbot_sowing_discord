"""Local OneBot v11 source supporting latest-message capture (realtime + history) and legacy emoji_like mode."""

from __future__ import annotations

import base64
import hashlib
import html
import inspect
import json
import re
import time
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable, Optional

from astrbot.api import logger

try:
    from ..models.meme import (
        ChatContentPart,
        ChatMessageNode,
        DEFAULT_LIMITS,
        MemeAttribution,
        MemeBlock,
        MemeItem,
    )
    from ..pipeline.ad_filter import (
        detect_ad_in_onebot_segments,
        is_ad_meme_item,
        normalize_ad_keywords,
    )
    from ..pipeline.text_filter import (
        DEFAULT_LOCAL_MIN_TEXT_LENGTH,
        DailyChatJudge,
        evaluate_local_chat_rules,
        has_non_text_content,
        is_heuristic_daily_chat,
    )
    from ..storage.db import SowingDB
    from ..utils.host_compat import normalize_chat_node
    from ..utils.net_safety import is_public_http_url_literal
except ImportError:
    from models.meme import (
        ChatContentPart,
        ChatMessageNode,
        DEFAULT_LIMITS,
        MemeAttribution,
        MemeBlock,
        MemeItem,
    )
    from pipeline.ad_filter import (
        detect_ad_in_onebot_segments,
        is_ad_meme_item,
        normalize_ad_keywords,
    )
    from pipeline.text_filter import (
        DEFAULT_LOCAL_MIN_TEXT_LENGTH,
        DailyChatJudge,
        evaluate_local_chat_rules,
        has_non_text_content,
        is_heuristic_daily_chat,
    )
    from storage.db import SowingDB
    from utils.host_compat import normalize_chat_node
    from utils.net_safety import is_public_http_url_literal

from .base import BaseSource, SyncResult

GetMsgCallable = Callable[[str], Awaitable[Optional[dict[str, Any]]]]
GetGroupHistoryCallable = Callable[..., Awaitable[list[dict[str, Any]]]]
GetForwardMsgCallable = Callable[[str], Awaitable[list[dict[str, Any]]]]
GetImageCallable = Callable[[str], Awaitable[Optional[dict[str, Any]]]]

_MAX_INLINE_IMAGE_BYTES = 12 * 1024 * 1024
_QQ_NT_MEDIA_HINTS = ("multimedia.nt.qq.com.cn", "qpic.cn")

_LEADING_AT_RE = re.compile(r"^(?:(?:<qqbot-at-[^>]+/>|<@!?[^>]+>|@\S+)\s*)+")
_CMD_PREFIXES = ("/", "!", "！", ".", "。", "#")
_PLUGIN_COMMANDS = ("来坨史", "搬史", "搬屎", "来坨屎", "投稿", "烂史", "史库")
_MAX_CHAT_DEPTH = int(DEFAULT_LIMITS.get("max_chat_depth", 3))
_MAX_CHAT_NODES = int(DEFAULT_LIMITS.get("max_chat_nodes", 50))


def _normalize_group_id(raw: Any) -> str:
    """Normalize a plain group_id or full session UMO into a bare group ID string."""
    s = str(raw or "").strip()
    if ":" in s:
        return s.rsplit(":", 1)[-1].strip()
    return s


def compute_local_uid(group_id: Any, message_id: Any) -> str:
    """Compute the deterministic `local:<sha256[:24]>` UID for a source-group message."""
    gid = _normalize_group_id(group_id)
    mid = str(message_id or "").strip()
    digest = hashlib.sha256(f"{gid}:{mid}".encode("utf-8")).hexdigest()[:24]
    return f"local:{digest}"


def _alias_for_index(idx: int) -> str:
    letters: list[str] = []
    n = idx
    while True:
        letters.append(chr(ord("A") + (n % 26)))
        n = n // 26 - 1
        if n < 0:
            break
    return "群友" + "".join(reversed(letters))


def _is_plugin_command_text(raw_text: str) -> bool:
    """Return True if the message text is an invocation of this plugin's own commands."""
    text = _LEADING_AT_RE.sub("", (raw_text or "").strip()).strip()
    if not text:
        return False
    for p in _CMD_PREFIXES:
        if text.startswith(p):
            text = text[len(p) :].lstrip()
            break
    else:
        return False
    for cmd in _PLUGIN_COMMANDS:
        if text == cmd or (text.startswith(cmd) and text[len(cmd)].isspace()):
            return True
    return False


def _extract_sender_id_from_payload(msg_payload: dict[str, Any]) -> str:
    if msg_payload.get("user_id") is not None:
        return str(msg_payload.get("user_id") or "").strip()
    sender = msg_payload.get("sender")
    if isinstance(sender, dict) and sender.get("user_id") is not None:
        return str(sender.get("user_id") or "").strip()
    return ""


def _build_chat_nodes_from_raw(
    raw_nodes: list[Any],
    *,
    max_depth: int = _MAX_CHAT_DEPTH,
    max_nodes: int = _MAX_CHAT_NODES,
) -> list[ChatMessageNode]:
    """Convert OneBot forward nodes into anonymized, depth-bounded ChatMessageNode trees."""
    alias_map: dict[str, tuple[str, int]] = {}
    node_count = 0

    def _alias_for(sender_key: str) -> tuple[str, int]:
        if sender_key not in alias_map:
            idx = len(alias_map)
            alias_map[sender_key] = (_alias_for_index(idx), idx % 8)
        return alias_map[sender_key]

    def _convert(items: list[Any], depth: int) -> list[ChatMessageNode]:
        nonlocal node_count
        out: list[ChatMessageNode] = []
        for raw in items:
            if node_count >= max_nodes:
                break
            norm = normalize_chat_node(raw)
            if not norm:
                continue
            sender_key = str(
                norm.get("sender_id")
                or norm.get("user_id")
                or norm.get("uin")
                or norm.get("nickname")
                or norm.get("sender_alias")
                or "unknown"
            )
            alias, color_idx = _alias_for(sender_key)
            parts: list[ChatContentPart] = []
            for p in norm.get("content") or []:
                if not isinstance(p, dict):
                    txt = str(p).strip()
                    if txt:
                        parts.append(ChatContentPart(type="text", text=txt))
                    continue
                ptype = str(p.get("type", "text")).lower()
                if ptype == "text":
                    txt = str(p.get("text", "") or "").strip()
                    if txt:
                        parts.append(ChatContentPart(type="text", text=txt))
                elif ptype in ("image", "gif"):
                    url = html.unescape(str(p.get("url") or "").strip())
                    if is_public_http_url_literal(url):
                        parts.append(ChatContentPart(type=ptype, url=url))
            nested_raw = norm.get("nested_nodes") or []
            if nested_raw and depth < max_depth:
                nested_msgs = _convert(nested_raw, depth + 1)
                if nested_msgs:
                    parts.append(
                        ChatContentPart(
                            type="forward_quote",
                            title="嵌套聊天记录",
                            messages=nested_msgs,
                        )
                    )
            elif nested_raw:
                parts.append(ChatContentPart(type="text", text="[嵌套聊天记录已折叠]"))
            if not parts:
                continue
            node_count += 1
            out.append(
                ChatMessageNode(
                    sender_alias=alias,
                    avatar_color_idx=color_idx,
                    time_label=str(norm.get("time_label") or ""),
                    content=parts,
                )
            )
        return out

    return _convert(raw_nodes, 0)


_STICKER_SUMMARY_EXACT = frozenset({"[表情]", "[贴纸]", "[超级表情]"})


def _is_qq_sticker_segment(sdata: dict[str, Any]) -> bool:
    """Return True if an OneBot image segment represents a QQ sticker/meme emoji."""
    raw_sub = sdata.get("sub_type")
    if raw_sub is None or str(raw_sub).strip() == "":
        raw_sub = sdata.get("subType")
    if raw_sub is not None and str(raw_sub).strip() not in ("", "0"):
        return True
    summary = str(sdata.get("summary") or "").strip()
    if summary and ("动画表情" in summary or summary in _STICKER_SUMMARY_EXACT):
        return True
    if sdata.get("emoji_id") or sdata.get("emoji_package_id"):
        return True
    return False


def _has_reply_segment(segments: list[Any], msg_payload: dict[str, Any]) -> bool:
    """Return True if an OneBot message is a quoted reply."""
    for seg in segments:
        if isinstance(seg, dict):
            stype = str(seg.get("type") or "").lower()
            if stype == "reply":
                return True
            if stype == "text":
                sdata = seg.get("data") or {}
                if "[cq:reply," in str(sdata.get("text") or "").lower():
                    return True
    raw_msg = msg_payload.get("raw_message")
    if isinstance(raw_msg, str) and "[cq:reply," in raw_msg.lower():
        return True
    return False


def _has_at_segment(segments: list[Any], msg_payload: dict[str, Any]) -> bool:
    """Return True if an OneBot message contains an @mention segment."""
    for seg in segments:
        if isinstance(seg, dict):
            stype = str(seg.get("type") or "").lower()
            if stype == "at":
                return True
            if stype == "text":
                sdata = seg.get("data") or {}
                if "[cq:at," in str(sdata.get("text") or "").lower():
                    return True
    raw_msg = msg_payload.get("raw_message")
    if isinstance(raw_msg, str) and "[cq:at," in raw_msg.lower():
        return True
    return False


class LocalOneBotSource(BaseSource):
    """
    Local OneBot v11 source group collector.

    Supports two modes:
    - `latest` (default): captures the latest valid message from each source group
      (realtime group message hook + periodic `get_group_msg_history` refresh),
      supporting text, public HTTP images/GIFs, and merged forward (`forward`) cards
      with no emoji/tag threshold required.
    - `emoji_like` (legacy): passive listening on `notice.group_msg_emoji_like`
      (`is_add=true/false` net counter), calling `get_msg` once when threshold is hit.
    """

    source_type = "local"

    def __init__(
        self,
        db: SowingDB,
        source_groups: Iterable[str] = (),
        *,
        source_id: str = "local:onebot",
        emoji_threshold: int = 3,
        capture_mode: str = "latest",
        media_cache: Optional[Any] = None,
        skip_stickers: bool = True,
        media_only: bool = False,
        filter_daily_chat: bool = True,
        min_text_length: int = DEFAULT_LOCAL_MIN_TEXT_LENGTH,
        chat_judge: Optional[DailyChatJudge] = None,
        max_llm_checks_per_scan: int = 3,
        filter_ads: bool = True,
        ad_keywords: Iterable[str] = (),
        enabled: bool = True,
        max_tracked_messages: int = 5000,
    ):
        super().__init__(source_id=source_id, enabled=enabled)
        self.db = db
        self.source_groups: set[str] = {
            gid for g in source_groups if (gid := _normalize_group_id(g))
        }
        self.emoji_threshold = max(1, int(emoji_threshold))
        mode = str(capture_mode or "latest").strip().lower()
        self.capture_mode = mode if mode in ("latest", "emoji_like") else "latest"
        self.media_cache = media_cache
        self.skip_stickers = bool(skip_stickers)
        self.media_only = bool(media_only)
        self.filter_daily_chat = bool(filter_daily_chat)
        self.min_text_length = max(0, int(min_text_length))
        self.chat_judge = chat_judge
        self.max_llm_checks_per_scan = max(1, int(max_llm_checks_per_scan))
        self.filter_ads = bool(filter_ads)
        self.ad_keywords: list[str] = normalize_ad_keywords(ad_keywords)
        self.ad_filtered_count: int = 0
        self.daily_chat_filtered_count: int = 0
        self.max_tracked_messages = max_tracked_messages

        # In-memory bounded state for legacy emoji_like mode
        self._reaction_counts: OrderedDict[tuple[str, str], int] = OrderedDict()
        self._captured: OrderedDict[tuple[str, str], bool] = OrderedDict()
        # Latest valid message per normalized source group: group_id -> (msg_ts, MemeItem)
        self._latest_items: dict[str, tuple[float, MemeItem]] = {}

    @property
    def short_text_filtered_count(self) -> int:
        return self.daily_chat_filtered_count

    def matches_group(self, group_id: Any) -> bool:
        gid = _normalize_group_id(group_id)
        return bool(gid and gid in self.source_groups)

    def _evict_if_needed(self) -> None:
        while len(self._reaction_counts) > self.max_tracked_messages:
            self._reaction_counts.popitem(last=False)
        while len(self._captured) > self.max_tracked_messages:
            self._captured.popitem(last=False)

    def get_net_count(self, group_id: str, message_id: str) -> int:
        return self._reaction_counts.get((_normalize_group_id(group_id), str(message_id)), 0)

    def is_captured(self, group_id: str, message_id: str) -> bool:
        return (_normalize_group_id(group_id), str(message_id)) in self._captured

    def get_latest_items(self) -> list[tuple[str, float, MemeItem]]:
        """Return captured latest messages across source groups sorted newest-first."""
        items = [(gid, ts, item) for gid, (ts, item) in self._latest_items.items()]
        items.sort(key=lambda entry: entry[1], reverse=True)
        return items

    async def sync(self) -> SyncResult:
        # Active history refresh is invoked directly by the plugin scheduler with OneBot RPC.
        return SyncResult(source_id=self.source_id, not_modified=True)

    async def _cache_image_from_onebot(
        self,
        raw_url: str,
        raw_file: str,
        *,
        get_image: Optional[GetImageCallable] = None,
    ) -> str:
        """Resolve and eagerly cache QQ NT images via OneBot get_image / MediaCache."""
        resolved_url = raw_url
        cache_keys: list[str] = []
        if raw_url:
            cache_keys.append(raw_url)
        if raw_file:
            cache_keys.append(f"onebot://{raw_file}")

        if self.media_cache is None or not cache_keys:
            return resolved_url

        should_resolve_via_onebot = (
            get_image is not None
            and bool(raw_file)
            and (
                not resolved_url
                or any(hint in resolved_url.lower() for hint in _QQ_NT_MEDIA_HINTS)
            )
        )
        if should_resolve_via_onebot and get_image is not None:
            try:
                info = get_image(raw_file)
                if inspect.isawaitable(info):
                    info = await info
            except Exception as exc:
                logger.debug("OneBot get_image(%s) failed: %s", raw_file, exc)
                info = None

            if isinstance(info, dict):
                b64_data = str(info.get("base64") or "").strip()
                if b64_data:
                    try:
                        decoded = base64.b64decode(b64_data, validate=False)
                        if 0 < len(decoded) <= _MAX_INLINE_IMAGE_BYTES:
                            for ck in cache_keys:
                                self.media_cache.put_url_bytes(ck, decoded)
                            return resolved_url
                    except Exception as exc:
                        logger.debug("Failed to decode get_image base64: %s", exc)

                file_path_raw = str(info.get("file") or "").strip()
                if file_path_raw and not file_path_raw.lower().startswith(("http://", "https://", "base64://")):
                    fp = Path(file_path_raw)
                    try:
                        if fp.is_file() and fp.stat().st_size <= _MAX_INLINE_IMAGE_BYTES:
                            raw_bytes = fp.read_bytes()
                            ext = fp.suffix.lower() if fp.suffix else ""
                            for ck in cache_keys:
                                self.media_cache.put_url_bytes(ck, raw_bytes, ext=ext)
                            return resolved_url
                    except OSError:
                        pass

                new_url = html.unescape(str(info.get("url") or "").strip())
                if new_url and is_public_http_url_literal(new_url):
                    resolved_url = new_url
                    if new_url not in cache_keys:
                        cache_keys.insert(0, new_url)

        if resolved_url and is_public_http_url_literal(resolved_url):
            try:
                saved = await self.media_cache.get_or_download(resolved_url)
                if raw_file and saved.is_file():
                    self.media_cache.put_url_bytes(
                        f"onebot://{raw_file}",
                        saved.read_bytes(),
                        ext=saved.suffix.lower(),
                    )
            except Exception as exc:
                logger.debug("Eager MediaCache download skipped for %s: %s", resolved_url, exc)
        return resolved_url

    async def capture_latest_message(
        self,
        group_id: Any,
        msg_payload: dict[str, Any],
        *,
        self_id: str = "",
        get_forward_msg: Optional[GetForwardMsgCallable] = None,
        get_image: Optional[GetImageCallable] = None,
        llm_budget: Optional[list[int]] = None,
    ) -> Optional[MemeItem]:
        """Parse and record a source-group message as the latest candidate if valid."""
        if not self.enabled or not isinstance(msg_payload, dict):
            return None
        gid = _normalize_group_id(group_id)
        if not gid or gid not in self.source_groups:
            return None

        sender_id = _extract_sender_id_from_payload(msg_payload)
        clean_self_id = str(self_id or "").strip()
        if clean_self_id and sender_id and sender_id == clean_self_id:
            return None

        raw_mid = msg_payload.get("message_id")
        if raw_mid is not None and str(raw_mid).strip():
            message_id = str(raw_mid).strip()
        else:
            fallback_src = json.dumps(
                {
                    "gid": gid,
                    "time": msg_payload.get("time"),
                    "message": msg_payload.get("message"),
                },
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            )
            message_id = hashlib.sha256(fallback_src.encode("utf-8")).hexdigest()[:16]

        try:
            msg_ts = float(msg_payload.get("time") or time.time())
        except (TypeError, ValueError):
            msg_ts = time.time()

        item = await self._parse_onebot_message_async(
            gid,
            message_id,
            msg_payload,
            get_forward_msg=get_forward_msg,
            get_image=get_image,
            llm_budget=llm_budget,
        )
        if item is None:
            return None

        prev = self._latest_items.get(gid)
        if prev is None or msg_ts > prev[0] or (
            msg_ts == prev[0] and item.uid != prev[1].uid
        ):
            self._latest_items[gid] = (msg_ts, item)
        self.db.upsert_item(item, source_id=self.source_id, fetched_at=int(msg_ts))
        return item

    async def refresh_latest_from_history(
        self,
        get_group_msg_history: Optional[GetGroupHistoryCallable],
        *,
        get_forward_msg: Optional[GetForwardMsgCallable] = None,
        get_image: Optional[GetImageCallable] = None,
        self_id: str = "",
        count: int = 50,
    ) -> list[MemeItem]:
        """Fetch recent history for each source group and keep the newest valid message."""
        if not self.enabled or get_group_msg_history is None:
            return []

        captured: list[MemeItem] = []
        for gid in sorted(self.source_groups):
            try:
                raw_msgs = get_group_msg_history(gid, count=count)
                if inspect.isawaitable(raw_msgs):
                    raw_msgs = await raw_msgs
            except TypeError:
                try:
                    raw_msgs = get_group_msg_history(gid, count)
                    if inspect.isawaitable(raw_msgs):
                        raw_msgs = await raw_msgs
                except Exception as exc:
                    logger.warning(
                        "get_group_msg_history(%s) failed in LocalOneBotSource: %s",
                        gid,
                        exc,
                    )
                    continue
            except Exception as exc:
                logger.warning(
                    "get_group_msg_history(%s) failed in LocalOneBotSource: %s",
                    gid,
                    exc,
                )
                continue

            if not isinstance(raw_msgs, list):
                continue

            indexed = [
                (idx, m) for idx, m in enumerate(raw_msgs) if isinstance(m, dict)
            ]

            def _sort_key(pair: tuple[int, dict[str, Any]]) -> tuple[int, int, int]:
                idx, msg = pair
                try:
                    t = int(msg.get("time") or 0)
                except (TypeError, ValueError):
                    t = 0
                try:
                    seq = int(msg.get("message_seq") or 0)
                except (TypeError, ValueError):
                    seq = 0
                return (t, seq, idx)

            indexed.sort(key=_sort_key, reverse=True)
            llm_budget = [self.max_llm_checks_per_scan]
            for _, msg in indexed:
                item = await self.capture_latest_message(
                    gid,
                    msg,
                    self_id=self_id,
                    get_forward_msg=get_forward_msg,
                    get_image=get_image,
                    llm_budget=llm_budget,
                )
                if item is not None:
                    captured.append(item)
                    break
        return captured

    async def find_next_unsent_from_history(
        self,
        get_group_msg_history: Optional[GetGroupHistoryCallable],
        *,
        is_already_sent: Callable[[str], bool],
        exclude_group_id: str = "",
        get_forward_msg: Optional[GetForwardMsgCallable] = None,
        get_image: Optional[GetImageCallable] = None,
        self_id: str = "",
        count: int = 50,
    ) -> Optional[MemeItem]:
        """Scan recent live history across source groups and return the newest unsent valid item."""
        if not self.enabled or get_group_msg_history is None:
            return None
        excluded = _normalize_group_id(exclude_group_id)
        clean_self_id = str(self_id or "").strip()

        for gid in sorted(self.source_groups):
            if excluded and gid == excluded:
                continue
            try:
                raw_msgs = get_group_msg_history(gid, count=count)
                if inspect.isawaitable(raw_msgs):
                    raw_msgs = await raw_msgs
            except TypeError:
                try:
                    raw_msgs = get_group_msg_history(gid, count)
                    if inspect.isawaitable(raw_msgs):
                        raw_msgs = await raw_msgs
                except Exception as exc:
                    logger.warning(
                        "get_group_msg_history(%s) failed in find_next_unsent_from_history: %s",
                        gid,
                        exc,
                    )
                    continue
            except Exception as exc:
                logger.warning(
                    "get_group_msg_history(%s) failed in find_next_unsent_from_history: %s",
                    gid,
                    exc,
                )
                continue

            if not isinstance(raw_msgs, list):
                continue

            indexed = [(idx, m) for idx, m in enumerate(raw_msgs) if isinstance(m, dict)]

            def _sort_key(pair: tuple[int, dict[str, Any]]) -> tuple[int, int, int]:
                idx, msg = pair
                try:
                    t = int(msg.get("time") or 0)
                except (TypeError, ValueError):
                    t = 0
                try:
                    seq = int(msg.get("message_seq") or 0)
                except (TypeError, ValueError):
                    seq = 0
                return (t, seq, idx)

            indexed.sort(key=_sort_key, reverse=True)
            llm_budget = [self.max_llm_checks_per_scan]
            for _, msg in indexed:
                sender_id = _extract_sender_id_from_payload(msg)
                if clean_self_id and sender_id and sender_id == clean_self_id:
                    continue
                raw_mid = msg.get("message_id")
                message_id = str(raw_mid).strip() if raw_mid is not None else ""
                if message_id and is_already_sent(compute_local_uid(gid, message_id)):
                    continue
                if not message_id:
                    fallback_src = json.dumps(
                        {
                            "gid": gid,
                            "time": msg.get("time"),
                            "message": msg.get("message"),
                        },
                        ensure_ascii=False,
                        sort_keys=True,
                        default=str,
                    )
                    message_id = hashlib.sha256(fallback_src.encode("utf-8")).hexdigest()[:16]
                    if is_already_sent(compute_local_uid(gid, message_id)):
                        continue
                item = await self._parse_onebot_message_async(
                    gid,
                    message_id,
                    msg,
                    get_forward_msg=get_forward_msg,
                    get_image=get_image,
                    llm_budget=llm_budget,
                )
                if item is None:
                    continue
                if is_already_sent(item.uid):
                    continue
                try:
                    msg_ts = float(msg.get("time") or time.time())
                except (TypeError, ValueError):
                    msg_ts = time.time()
                self.db.upsert_item(item, source_id=self.source_id, fetched_at=int(msg_ts))
                return item
        return None

    async def handle_emoji_like_event(
        self,
        raw_event: dict[str, Any],
        get_msg: Optional[GetMsgCallable] = None,
    ) -> Optional[MemeItem]:
        """
        Process a OneBot v11 `notice.group_msg_emoji_like` payload (legacy `emoji_like` mode).

        Expected fields:
        - `notice_type`: "group_msg_emoji_like"
        - `group_id`: int | str
        - `message_id`: int | str
        - `likes`: [{"emoji_id": "...", "count": 1}, ...]
        - `is_add`: bool (default True)
        """
        if not self.enabled:
            return None
        if raw_event.get("notice_type") != "group_msg_emoji_like":
            return None

        group_id = _normalize_group_id(raw_event.get("group_id", ""))
        message_id = str(raw_event.get("message_id", "")).strip()
        if not group_id or not message_id or group_id not in self.source_groups:
            return None

        likes = raw_event.get("likes") or []
        delta = 0
        for entry in likes:
            if isinstance(entry, dict):
                delta += max(1, int(entry.get("count", 1) or 1))
        if delta == 0:
            delta = 1

        is_add = bool(raw_event.get("is_add", True))
        key = (group_id, message_id)
        prev = self._reaction_counts.get(key, 0)
        new_count = prev + delta if is_add else max(0, prev - delta)
        self._reaction_counts[key] = new_count
        self._reaction_counts.move_to_end(key)
        self._evict_if_needed()

        if new_count < self.emoji_threshold:
            return None
        if key in self._captured:
            return None

        # Mark captured BEFORE awaiting get_msg to guarantee single fetch
        self._captured[key] = True
        self._captured.move_to_end(key)
        self._evict_if_needed()

        if get_msg is None:
            return None

        try:
            msg_payload = get_msg(message_id)
            if inspect.isawaitable(msg_payload):
                msg_payload = await msg_payload
        except Exception as exc:
            logger.warning("get_msg(%s) failed in LocalOneBotSource: %s", message_id, exc)
            # Allow retry if RPC transiently failed
            self._captured.pop(key, None)
            return None

        if not isinstance(msg_payload, dict):
            return None

        item = self._parse_onebot_message(
            group_id, message_id, msg_payload, from_emoji_like=True
        )
        if item is None:
            return None

        self.db.upsert_item(item, source_id=self.source_id)
        return item

    def _build_item_from_blocks(
        self,
        group_id: str,
        message_id: str,
        blocks: list[MemeBlock],
        text_parts: list[str],
        msg_payload: dict[str, Any],
        *,
        is_reply: bool = False,
        has_mention: bool = False,
        from_emoji_like: bool = False,
        meme_verified: bool = False,
        skip_chat_filter: bool = False,
    ) -> Optional[MemeItem]:
        if not blocks:
            return None

        has_media = has_non_text_content(blocks)
        if not has_media and not skip_chat_filter:
            combined_text = "\n".join(text_parts).strip() if text_parts else ""
            if combined_text and _is_plugin_command_text(combined_text):
                return None
            if self.media_only:
                return None
            if not from_emoji_like and (self.filter_daily_chat or self.min_text_length > 0):
                rule_res = evaluate_local_chat_rules(
                    combined_text,
                    min_length=self.min_text_length,
                    is_reply=is_reply if self.filter_daily_chat else False,
                    has_mention=has_mention if self.filter_daily_chat else False,
                    check_chat_patterns=self.filter_daily_chat,
                )
                if rule_res.is_chat:
                    self.daily_chat_filtered_count += 1
                    logger.info(
                        "Daily-chat rule skipped message %s in source group %s (%s)",
                        message_id,
                        group_id,
                        rule_res.reason,
                    )
                    return None
                if self.filter_daily_chat and is_heuristic_daily_chat(combined_text):
                    self.daily_chat_filtered_count += 1
                    logger.info(
                        "Daily-chat heuristic skipped message %s in source group %s",
                        message_id,
                        group_id,
                    )
                    return None

        digest = hashlib.sha256(f"{group_id}:{message_id}".encode("utf-8")).hexdigest()[:24]
        summary = " ".join(text_parts)[:120]
        raw_ts = msg_payload.get("time")
        try:
            dt = (
                datetime.fromtimestamp(float(raw_ts), tz=timezone.utc)
                if raw_ts
                else datetime.now(timezone.utc)
            )
        except (TypeError, ValueError, OSError):
            dt = datetime.now(timezone.utc)

        if from_emoji_like:
            origin_label = f"source_group:{group_id}:emoji_like"
        elif meme_verified:
            origin_label = f"source_group:{group_id}:meme_verified"
        else:
            origin_label = f"source_group:{group_id}"
        item = MemeItem(
            id=digest,
            source_type="local",
            hub_id="local",
            title="",
            summary=summary,
            tags=["本地源群"],
            nsfw_level=0,
            score=100.0,
            attribution=MemeAttribution(
                submitter_name="匿名群友",
                origin_label=origin_label,
            ),
            published_at=dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            blocks=blocks,
        )
        if self.filter_ads:
            ad_match = is_ad_meme_item(item, custom_keywords=self.ad_keywords)
            if ad_match.is_ad:
                self.ad_filtered_count += 1
                logger.info(
                    "Ad filter skipped message %s in source group %s (%s)",
                    message_id,
                    group_id,
                    ad_match.reason,
                )
                return None
        return item

    async def _expand_forward_nodes_async(
        self,
        raw_nodes: list[Any],
        get_forward_msg: Optional[GetForwardMsgCallable],
        *,
        depth: int = 0,
        max_depth: int = _MAX_CHAT_DEPTH,
        budget: Optional[list[int]] = None,
    ) -> list[Any]:
        """Return shallow-copied forward nodes with nested forward IDs resolved within budget."""
        if not raw_nodes or get_forward_msg is None or depth >= max_depth:
            return raw_nodes
        if budget is None:
            budget = [5]
        if budget[0] <= 0:
            return raw_nodes

        async def _expand_segment_list(seg_list: list[Any], cur_depth: int) -> list[Any]:
            out_segs: list[Any] = []
            for seg in seg_list:
                if (
                    isinstance(seg, dict)
                    and str(seg.get("type") or "").lower() == "forward"
                    and budget[0] > 0
                    and cur_depth < max_depth
                ):
                    sdata = seg.get("data") if isinstance(seg.get("data"), dict) else {}
                    inner = sdata.get("content") or sdata.get("messages") or []
                    if isinstance(inner, list) and inner:
                        expanded_inner = await self._expand_forward_nodes_async(
                            inner,
                            get_forward_msg,
                            depth=cur_depth + 1,
                            max_depth=max_depth,
                            budget=budget,
                        )
                        out_segs.append(
                            {**seg, "data": {**sdata, "content": expanded_inner}}
                        )
                        continue
                    fid = str(sdata.get("id") or "").strip()
                    if fid:
                        budget[0] -= 1
                        fetched_nodes: list[Any] = []
                        try:
                            fetched = get_forward_msg(fid)
                            if inspect.isawaitable(fetched):
                                fetched = await fetched
                            if isinstance(fetched, list):
                                fetched_nodes = fetched
                        except Exception as exc:
                            logger.warning(
                                "get_forward_msg(%s) failed during nested expand: %s",
                                fid,
                                exc,
                            )
                        if fetched_nodes:
                            expanded_inner = await self._expand_forward_nodes_async(
                                fetched_nodes,
                                get_forward_msg,
                                depth=cur_depth + 1,
                                max_depth=max_depth,
                                budget=budget,
                            )
                            out_segs.append(
                                {**seg, "data": {**sdata, "content": expanded_inner}}
                            )
                            continue
                out_segs.append(seg)
            return out_segs

        out_nodes: list[Any] = []
        for node in raw_nodes:
            if not isinstance(node, dict):
                out_nodes.append(node)
                continue
            if str(node.get("type") or "").lower() == "node" and isinstance(
                node.get("data"), dict
            ):
                ndata = node["data"]
                key = "content" if isinstance(ndata.get("content"), list) else (
                    "message" if isinstance(ndata.get("message"), list) else ""
                )
                if key:
                    expanded_list = await _expand_segment_list(ndata[key], depth)
                    out_nodes.append({**node, "data": {**ndata, key: expanded_list}})
                    continue
            elif isinstance(node.get("content"), list):
                expanded_list = await _expand_segment_list(node["content"], depth)
                out_nodes.append({**node, "content": expanded_list})
                continue
            elif isinstance(node.get("message"), list):
                expanded_list = await _expand_segment_list(node["message"], depth)
                out_nodes.append({**node, "message": expanded_list})
                continue
            out_nodes.append(node)
        return out_nodes

    def _parse_onebot_message(
        self,
        group_id: str,
        message_id: str,
        msg_payload: dict[str, Any],
        *,
        from_emoji_like: bool = False,
    ) -> Optional[MemeItem]:
        """Convert OneBot `get_msg` response into a privacy-scrubbed MemeItem (sync helper)."""
        segments = msg_payload.get("message")
        if isinstance(segments, str):
            segments = [{"type": "text", "data": {"text": segments}}]
        if not isinstance(segments, list):
            return None

        is_reply = _has_reply_segment(segments, msg_payload)
        has_mention = _has_at_segment(segments, msg_payload)

        if self.filter_ads:
            ad_match = detect_ad_in_onebot_segments(
                segments, custom_keywords=self.ad_keywords
            )
            if ad_match.is_ad:
                self.ad_filtered_count += 1
                logger.info(
                    "Ad filter skipped message %s in source group %s (%s)",
                    message_id,
                    group_id,
                    ad_match.reason,
                )
                return None

        blocks: list[MemeBlock] = []
        text_parts: list[str] = []
        for seg in segments:
            if not isinstance(seg, dict):
                continue
            stype = str(seg.get("type", ""))
            sdata = seg.get("data") or {}
            if stype == "text":
                txt = str(sdata.get("text", "")).strip()
                if txt:
                    text_parts.append(txt)
            elif stype == "image":
                if self.skip_stickers and _is_qq_sticker_segment(sdata):
                    continue
                url = html.unescape(str(sdata.get("url") or sdata.get("file") or "").strip())
                if not is_public_http_url_literal(url):
                    if url:
                        logger.warning("Skipping unsafe/non-public image source in LocalOneBotSource")
                    continue
                is_gif = url.lower().split("?", 1)[0].endswith(".gif") or str(
                    sdata.get("sub_type", "")
                ) == "1"
                if is_gif:
                    blocks.append(MemeBlock(type="gif", url=url, mime="image/gif"))
                else:
                    blocks.append(MemeBlock(type="image", url=url, mime="image/jpeg"))
            elif stype == "video":
                # MVP explicitly disallows raw local video ingestion
                continue

        if text_parts:
            blocks.insert(0, MemeBlock(type="text", text="\n".join(text_parts)))

        return self._build_item_from_blocks(
            group_id,
            message_id,
            blocks,
            text_parts,
            msg_payload,
            is_reply=is_reply,
            has_mention=has_mention,
            from_emoji_like=from_emoji_like,
        )

    async def _parse_onebot_message_async(
        self,
        group_id: str,
        message_id: str,
        msg_payload: dict[str, Any],
        *,
        get_forward_msg: Optional[GetForwardMsgCallable] = None,
        get_image: Optional[GetImageCallable] = None,
        llm_budget: Optional[list[int]] = None,
    ) -> Optional[MemeItem]:
        """Async parser supporting text, public HTTP image/gif (with OneBot cache), and merged forward cards."""
        segments = msg_payload.get("message")
        if isinstance(segments, str):
            segments = [{"type": "text", "data": {"text": segments}}]
        if not isinstance(segments, list):
            return None

        is_reply = _has_reply_segment(segments, msg_payload)
        has_mention = _has_at_segment(segments, msg_payload)

        # Pass 1: expand forward segments once and run ad filter BEFORE downloading any images.
        expanded_segments: list[Any] = []
        expanded_forwards: dict[int, list[Any]] = {}
        fwd_budget = [5]
        for idx, seg in enumerate(segments):
            if not isinstance(seg, dict):
                expanded_segments.append(seg)
                continue
            stype = str(seg.get("type", "")).lower()
            sdata = seg.get("data") if isinstance(seg.get("data"), dict) else {}
            if stype == "forward":
                raw_nodes: Any = sdata.get("content") or sdata.get("messages") or []
                if not raw_nodes and get_forward_msg is not None:
                    fid = str(sdata.get("id") or "").strip()
                    if fid:
                        try:
                            fetched = get_forward_msg(fid)
                            if inspect.isawaitable(fetched):
                                fetched = await fetched
                            if isinstance(fetched, list):
                                raw_nodes = fetched
                        except Exception as exc:
                            logger.warning(
                                "get_forward_msg(%s) failed in LocalOneBotSource: %s",
                                fid,
                                exc,
                            )
                if isinstance(raw_nodes, list) and raw_nodes:
                    raw_nodes = await self._expand_forward_nodes_async(
                        raw_nodes,
                        get_forward_msg,
                        depth=0,
                        max_depth=_MAX_CHAT_DEPTH,
                        budget=fwd_budget,
                    )
                    expanded_forwards[idx] = raw_nodes
                    expanded_segments.append(
                        {**seg, "data": {**sdata, "content": raw_nodes}}
                    )
                else:
                    expanded_segments.append(seg)
            else:
                expanded_segments.append(seg)

        if self.filter_ads:
            ad_match = detect_ad_in_onebot_segments(
                expanded_segments, custom_keywords=self.ad_keywords
            )
            if ad_match.is_ad:
                self.ad_filtered_count += 1
                logger.info(
                    "Ad filter skipped message %s in source group %s (%s)",
                    message_id,
                    group_id,
                    ad_match.reason,
                )
                return None

        # Pass 2: build blocks and cache images only for non-ad messages.
        blocks: list[MemeBlock] = []
        text_parts: list[str] = []
        for idx, seg in enumerate(segments):
            if not isinstance(seg, dict):
                continue
            stype = str(seg.get("type", ""))
            sdata = seg.get("data") or {}
            if stype == "text":
                txt = str(sdata.get("text", "")).strip()
                if txt:
                    text_parts.append(txt)
            elif stype == "image":
                if self.skip_stickers and _is_qq_sticker_segment(sdata):
                    continue
                raw_file = str(sdata.get("file") or "").strip()
                raw_url = html.unescape(str(sdata.get("url") or "").strip())
                if not raw_url and raw_file.lower().startswith(("http://", "https://")):
                    raw_url = html.unescape(raw_file)
                resolved_url = await self._cache_image_from_onebot(
                    raw_url, raw_file, get_image=get_image
                )
                safe_url = (
                    resolved_url
                    if (resolved_url and is_public_http_url_literal(resolved_url))
                    else ""
                )
                has_cached = bool(
                    self.media_cache is not None
                    and (
                        (safe_url and self.media_cache.find_cached(safe_url))
                        or (raw_file and self.media_cache.find_cached(f"onebot://{raw_file}"))
                    )
                )
                if not safe_url and not has_cached and not raw_file:
                    if resolved_url:
                        logger.warning("Skipping unsafe/non-public image source in LocalOneBotSource")
                    continue
                check_str = (safe_url or raw_file).lower().split("?", 1)[0]
                is_gif = check_str.endswith(".gif") or str(sdata.get("sub_type", "")) == "1"
                blocks.append(
                    MemeBlock(
                        type="gif" if is_gif else "image",
                        url=safe_url,
                        media_id=raw_file,
                        mime="image/gif" if is_gif else "image/jpeg",
                    )
                )
            elif stype == "forward":
                raw_nodes = expanded_forwards.get(idx) or []
                if isinstance(raw_nodes, list) and raw_nodes:
                    chat_nodes = _build_chat_nodes_from_raw(raw_nodes)
                    if chat_nodes:
                        blocks.append(
                            MemeBlock(type="chat_record", messages=chat_nodes)
                        )
            elif stype == "video":
                continue

        if text_parts:
            blocks.insert(0, MemeBlock(type="text", text="\n".join(text_parts)))

        if not blocks:
            return None

        meme_verified = False
        if not has_non_text_content(blocks):
            combined_text = "\n".join(text_parts).strip() if text_parts else ""
            if combined_text and _is_plugin_command_text(combined_text):
                return None
            if self.media_only:
                return None
            if self.filter_daily_chat or self.min_text_length > 0:
                rule_res = evaluate_local_chat_rules(
                    combined_text,
                    min_length=self.min_text_length,
                    is_reply=is_reply if self.filter_daily_chat else False,
                    has_mention=has_mention if self.filter_daily_chat else False,
                    check_chat_patterns=self.filter_daily_chat,
                )
                if rule_res.is_chat:
                    self.daily_chat_filtered_count += 1
                    logger.info(
                        "Daily-chat rule skipped message %s in source group %s (%s)",
                        message_id,
                        group_id,
                        rule_res.reason,
                    )
                    return None
            if self.filter_daily_chat:
                if self.chat_judge is not None:
                    cached = self.chat_judge.get_cached_verdict(combined_text)
                    if cached is not None:
                        if cached[0]:
                            self.daily_chat_filtered_count += 1
                            logger.info(
                                "Daily-chat cache skipped message %s in source group %s (%s)",
                                message_id,
                                group_id,
                                cached[1],
                            )
                            return None
                        meme_verified = True
                    else:
                        if llm_budget is not None and llm_budget[0] <= 0:
                            return None
                        if llm_budget is not None:
                            llm_budget[0] -= 1
                        llm_res = await self.chat_judge.judge_pure_text(
                            combined_text,
                            umo=f"aiocqhttp:GroupMessage:{group_id}",
                        )
                        if llm_res.is_chat:
                            self.daily_chat_filtered_count += 1
                            logger.info(
                                "Daily-chat LLM skipped message %s in source group %s (%s)",
                                message_id,
                                group_id,
                                llm_res.reason,
                            )
                            return None
                        if llm_res.reason == "llm_meme":
                            meme_verified = True
                elif is_heuristic_daily_chat(combined_text):
                    self.daily_chat_filtered_count += 1
                    logger.info(
                        "Daily-chat heuristic skipped message %s in source group %s",
                        message_id,
                        group_id,
                    )
                    return None

        return self._build_item_from_blocks(
            group_id,
            message_id,
            blocks,
            text_parts,
            msg_payload,
            is_reply=is_reply,
            has_mention=has_mention,
            from_emoji_like=False,
            meme_verified=meme_verified,
            skip_chat_filter=True,
        )
