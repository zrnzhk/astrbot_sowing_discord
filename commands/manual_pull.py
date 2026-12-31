"""Command handler for /来坨史 [tag] (alias /搬史) and ambient pull delivery."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional, Sequence

from astrbot.api import logger

try:
    from ..ambient.air_reader import AirReader
    from ..astrbot_compat import detect_platform_type, format_public_url_for_platform
    from ..models.meme import MemeItem
    from ..pipeline.commentary import CommentaryGenerator
    from ..pipeline.dedup import Deduplicator
    from ..pipeline.filter import MemeFilter
    from ..pipeline.text_filter import DailyChatJudge, has_non_text_content
    from ..sinks.astrbot_sink import AstrBotSink, DeliveryResult
    from ..sources.base import BaseSource
    from ..sources.hub_source import HubSource
    from ..storage.db import SowingDB
except ImportError:
    from ambient.air_reader import AirReader
    from astrbot_compat import detect_platform_type, format_public_url_for_platform
    from models.meme import MemeItem
    from pipeline.commentary import CommentaryGenerator
    from pipeline.dedup import Deduplicator
    from pipeline.filter import MemeFilter
    from pipeline.text_filter import DailyChatJudge, has_non_text_content
    from sinks.astrbot_sink import AstrBotSink, DeliveryResult
    from sources.base import BaseSource
    from sources.hub_source import HubSource
    from storage.db import SowingDB


_EXPIRED_MEDIA_MARKERS = (
    "HTTP status code: 400",
    "HTTP download failed: 400",
    "HTTP status code: 404",
    "HTTP download failed: 404",
    "HTTP status code: 410",
)


def _is_expired_local_media_error(err: Optional[str]) -> bool:
    if not err:
        return False
    return any(marker in err for marker in _EXPIRED_MEDIA_MARKERS)


@dataclass
class PullResult:
    ok: bool
    message: str = ""
    item: Optional[MemeItem] = None
    delivery: Optional[DeliveryResult] = None
    commentary: Optional[str] = None


class ManualPullHandler:
    """Selects an unsent, filtered meme from local cache (or replenishes via /random) and delivers it."""

    def __init__(
        self,
        db: SowingDB,
        dedup: Deduplicator,
        meme_filter: MemeFilter,
        sink: AstrBotSink,
        commentary: CommentaryGenerator,
        sources: Sequence[BaseSource],
        *,
        default_group_settings: Optional[dict[str, Any]] = None,
        air_reader: Optional[AirReader] = None,
        chat_judge: Optional[DailyChatJudge] = None,
        local_filter_daily_chat: bool = False,
    ):
        self.db = db
        self.dedup = dedup
        self.meme_filter = meme_filter
        self.sink = sink
        self.commentary = commentary
        self.sources = list(sources)
        self.default_group_settings = dict(default_group_settings or {})
        self.air_reader = air_reader
        self.chat_judge = chat_judge
        self.local_filter_daily_chat = bool(local_filter_daily_chat)

    def _select_candidate(
        self,
        group_umo: str,
        settings: dict[str, Any],
        tag: Optional[str] = None,
    ) -> Optional[MemeItem]:
        max_nsfw = int(settings.get("max_nsfw", 1))
        blocked_tags = settings.get("blocked_tags") or []

        candidates = self.db.get_unsent_candidates(
            group_umo, max_nsfw=max_nsfw, limit=80
        )
        candidates = self.dedup.filter_unsent_for_group(group_umo, candidates)
        filtered = self.meme_filter.filter_items(
            candidates,
            max_nsfw=max_nsfw,
            blocked_tags=blocked_tags,
            required_tag=tag,
        )
        return filtered[0] if filtered else None

    async def _replenish(
        self, settings: dict[str, Any], tag: Optional[str] = None
    ) -> int:
        max_nsfw = int(settings.get("max_nsfw", 1))
        blocked_tags = list(settings.get("blocked_tags") or [])
        added = 0
        for src in self.sources:
            if not src.enabled:
                continue
            if isinstance(src, HubSource):
                fetched = await src.fetch_random(
                    limit=20,
                    tags=[tag] if tag else None,
                    exclude_tags=blocked_tags or None,
                    max_nsfw=max_nsfw,
                )
                added += len(fetched)
                if not fetched:
                    res = await src.sync()
                    added += len(res.new_items)
            else:
                res = await src.sync()
                added += len(res.new_items)
        return added

    async def deliver_item(
        self,
        item: MemeItem,
        group_umo: str,
        *,
        trigger_type: str = "schedule",
        event: Any = None,
    ) -> PullResult:
        """Deliver a pre-selected MemeItem to group_umo without re-querying caches."""
        settings = self.db.get_group_settings(
            group_umo, defaults=self.default_group_settings
        )
        if not settings.get("enabled", True):
            return PullResult(
                ok=False,
                message="本群已关闭搬史功能，可使用 /史库 开关 开 重新启用。",
            )

        if (
            self.local_filter_daily_chat
            and self.chat_judge is not None
            and item.source_type == "local"
            and not has_non_text_content(item.blocks)
        ):
            origin_label = item.attribution.origin_label if item.attribution else ""
            if not origin_label.endswith((":emoji_like", ":meme_verified")):
                combined_text = "\n".join(
                    b.text for b in item.blocks if b.type == "text" and b.text
                ).strip()
                if combined_text:
                    verdict = await self.chat_judge.judge_pure_text(
                        combined_text, umo=group_umo
                    )
                    if verdict.is_chat:
                        logger.info(
                            "Evicting legacy local daily-chat cache item %s (%s)",
                            item.uid,
                            verdict.reason,
                        )
                        self.db.delete_item(item.uid)
                        return PullResult(
                            ok=False,
                            message="已跳过源群日常聊天缓存条目。",
                            item=item,
                        )
                    if (
                        verdict.reason == "llm_meme"
                        and item.attribution is not None
                        and not origin_label.endswith(":meme_verified")
                    ):
                        item.attribution.origin_label = (
                            f"{origin_label}:meme_verified"
                            if origin_label
                            else "source_group:unknown:meme_verified"
                        )
                        self.db.upsert_item(item, source_id="local:onebot")

        comment = await self.commentary.generate(
            item,
            probability=float(settings.get("llm_comment_prob", 0.0)),
            umo=group_umo,
        )
        delivery = await self.sink.deliver(
            item, group_umo, commentary=comment, event=event
        )
        if not delivery.ok:
            return PullResult(
                ok=False,
                message=f"发送失败：{delivery.error or '未知错误'}",
                item=item,
                delivery=delivery,
                commentary=comment,
            )

        self.dedup.mark_sent(
            group_umo=group_umo,
            item=item,
            bot_msg_id=delivery.bot_msg_id,
            trigger_type=trigger_type,
        )
        # Only update AirReader state for ambient deliveries so manual/scheduled sends
        # do not pollute cooldown or lock the group in last_sender_is_bot.
        if self.air_reader is not None and trigger_type == "ambient":
            self.air_reader.record_bot_message(group_umo, is_meme=True)

        return PullResult(
            ok=True,
            message="",
            item=item,
            delivery=delivery,
            commentary=comment,
        )

    async def pull_and_deliver(
        self,
        group_umo: str,
        *,
        tag: Optional[str] = None,
        trigger_type: str = "manual",
        event: Any = None,
    ) -> PullResult:
        settings = self.db.get_group_settings(
            group_umo, defaults=self.default_group_settings
        )
        if not settings.get("enabled", True):
            return PullResult(ok=False, message="本群已关闭搬史功能，可使用 /史库 开关 开 重新启用。")

        clean_tag = tag.strip() if tag and tag.strip() else None
        last_res: Optional[PullResult] = None
        evicted_daily_chat = False
        for _ in range(5):
            item = self._select_candidate(group_umo, settings, tag=clean_tag)
            if item is None:
                await self._replenish(settings, tag=clean_tag)
                item = self._select_candidate(group_umo, settings, tag=clean_tag)

            if item is None:
                if last_res is not None:
                    return last_res
                hint = f"（标签：{clean_tag}）" if clean_tag else ""
                platform = detect_platform_type(
                    group_umo, context=getattr(self.sink, "context", None), event=event
                )
                portal_url = format_public_url_for_platform(
                    "https://banshi.ankaanka.org", platform
                )
                return PullResult(
                    ok=False,
                    message=f"史库暂时掏空了{hint}，稍后再试，或使用 /投稿 / 前往 {portal_url} 投喂新史吧~",
                )

            res = await self.deliver_item(
                item, group_umo, trigger_type=trigger_type, event=event
            )
            if res.ok:
                return res
            err_text = (res.delivery.error if res.delivery else None) or res.message
            if res.message == "已跳过源群日常聊天缓存条目。":
                evicted_daily_chat = True
                continue
            if item.source_type == "local" and _is_expired_local_media_error(err_text):
                logger.warning(
                    "Evicting stale local item %s due to expired media URL: %s",
                    item.uid,
                    err_text,
                )
                self.db.delete_item(item.uid)
                last_res = res
                continue
            return res

        if last_res is None and evicted_daily_chat:
            return PullResult(
                ok=False,
                message="源群近期缓存均为日常聊天，已自动清理，稍后再试~",
            )
        return last_res or PullResult(ok=False, message="发送失败：连续遇到过期图片缓存，请稍后重试。")
