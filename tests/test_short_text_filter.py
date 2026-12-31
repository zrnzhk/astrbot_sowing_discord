"""Tests for two-stage daily-chat filtering (local rules + AstrBot LLM judge)."""

from __future__ import annotations

from pathlib import Path
import base64
import json
import re
import sys
import tempfile
from types import SimpleNamespace
from typing import Any
import unittest

PLUGIN_DIR = Path(__file__).resolve().parents[1]
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

try:
    import astrbot.api  # type: ignore  # noqa: F401
except ImportError:
    import tests.conftest  # noqa: F401

from main import SowingDiscordPlugin
from models.meme import MemeAttribution, MemeBlock, MemeItem
from panel import BanshiPanel
from pipeline.filter import MemeFilter
from pipeline.text_filter import (
    DEFAULT_LOCAL_MIN_TEXT_LENGTH,
    DailyChatJudge,
    evaluate_local_chat_rules,
    extract_substantive_chars,
    is_filtered_local_text_item,
    parse_llm_chat_verdict,
)
from sinks.astrbot_sink import AstrBotSink, Image, Plain
from sources.local_onebot_source import LocalOneBotSource
from storage.db import SowingDB


class _FakeConfig(dict):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.save_count = 0

    def save_config(self) -> None:
        self.save_count += 1


class _FakeProvider:
    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.calls: list[str] = []

    async def text_chat(self, *, prompt: str, system_prompt: str = "") -> str:
        self.calls.append(prompt)
        return self.reply


class _FakeContext:
    def __init__(self, provider: Any) -> None:
        self._provider = provider

    def get_using_provider(self) -> Any:
        return self._provider


class TestDailyChatRulesAndParser(unittest.TestCase):
    def test_extract_substantive_chars_strips_noise(self) -> None:
        raw = "@张三 [CQ:at,qq=123] 看看这个 https://example.com/very/long/url/path/12345 [动画表情] ？？？"
        self.assertEqual(extract_substantive_chars(raw), "看看这个")

    def test_stage1_blocks_replies_mentions_short_spam_and_meta_group_chat(self) -> None:
        self.assertTrue(evaluate_local_chat_rules("大色迷群").is_chat)
        self.assertTrue(evaluate_local_chat_rules("@某人 大色迷群").is_chat)
        self.assertTrue(
            evaluate_local_chat_rules(
                "看看这个 https://example.com/very/long/url/path/12345"
            ).is_chat
        )
        self.assertTrue(evaluate_local_chat_rules("？？？！！！😂😂😂").is_chat)
        self.assertTrue(evaluate_local_chat_rules("哈" * 30).is_chat)
        self.assertTrue(evaluate_local_chat_rules("6" * 30).is_chat)
        self.assertTrue(
            evaluate_local_chat_rules(
                "确实如此，昨天群里那位老哥也是这么折腾了大半天，结果最后才发现原来是电源线根本没插紧",
                is_reply=True,
            ).is_chat
        )
        self.assertTrue(
            evaluate_local_chat_rules(
                "群里有没有人晚上一起来打游戏开黑啊缺一等四"
            ).is_chat
        )
        self.assertTrue(
            evaluate_local_chat_rules(
                "各位群友请问一下这个配置怎么改名片"
            ).is_chat
        )
        self.assertTrue(
            evaluate_local_chat_rules(
                "求个出处老哥们刚才那张图太顶了谁有原图发一下"
            ).is_chat
        )

    def test_parse_llm_chat_verdict_strips_think_blocks(self) -> None:
        self.assertIs(
            parse_llm_chat_verdict(
                "<think>Let me analyze whether MEME or CHAT: this is ordinary work complaint</think>\nCHAT"
            ),
            False,
        )
        self.assertIs(
            parse_llm_chat_verdict("<think>thinking... MEME or CHAT?"),
            None,
        )
        self.assertIs(parse_llm_chat_verdict("MEME"), True)
        self.assertIs(parse_llm_chat_verdict("日常聊天"), False)


class TestLocalOneBotTwoStageDailyChatFilter(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.db = SowingDB(self.tmp_path / "local.db")

    async def asyncTearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()

    async def test_stage1_blocks_without_invoking_llm(self) -> None:
        judge = DailyChatJudge(
            llm_invoker=lambda _p: self.fail("Stage-1 block must not invoke LLM")
        )
        src = LocalOneBotSource(
            db=self.db,
            source_groups=["10001"],
            chat_judge=judge,
        )
        self.assertEqual(src.min_text_length, DEFAULT_LOCAL_MIN_TEXT_LENGTH)

        cases = [
            {"message_id": "m1", "time": 101, "message": [{"type": "text", "data": {"text": "大色迷群"}}]},
            {
                "message_id": "m2",
                "time": 102,
                "message": [
                    {"type": "text", "data": {"text": "大色迷群"}},
                    {"type": "image", "data": {"sub_type": 1, "summary": "[动画表情]", "url": "https://img.example.org/s.gif"}},
                ],
            },
            {
                "message_id": "m3",
                "time": 103,
                "message": [
                    {"type": "at", "data": {"qq": "123456"}},
                    {"type": "text", "data": {"text": "刚才那个段子写得太长了我就不念了你自己看吧"}},
                ],
            },
            {
                "message_id": "m4",
                "time": 104,
                "message": [
                    {"type": "reply", "data": {"id": "99"}},
                    {"type": "text", "data": {"text": "我也觉得是这样的，昨天讨论了半天结果还是老样子没啥变化"}},
                ],
            },
            {
                "message_id": "m5",
                "time": 105,
                "message": [{"type": "text", "data": {"text": "群里有没有人晚上一起来打游戏开黑啊缺一等四"}}],
            },
            {
                "message_id": "m6",
                "time": 106,
                "message": [{"type": "text", "data": {"text": "求个出处老哥们刚才那张图太顶了谁有原图发一下"}}],
            },
        ]

        for payload in cases:
            item = await src.capture_latest_message("10001", payload)
            self.assertIsNone(item, f"{payload['message_id']} should be blocked in Stage 1")

        self.assertEqual(judge.llm_calls, 0)
        self.assertEqual(src.daily_chat_filtered_count, len(cases))

    async def test_image_plus_caption_kept_intact_with_zero_llm_calls(self) -> None:
        judge = DailyChatJudge(
            llm_invoker=lambda _p: self.fail("Image+text message must not invoke LLM")
        )
        src = LocalOneBotSource(
            db=self.db,
            source_groups=["10001"],
            chat_judge=judge,
        )
        payload = {
            "message_id": "m_img_cap",
            "time": 150,
            "message": [
                {"type": "text", "data": {"text": "大色迷群"}},
                {"type": "image", "data": {"url": "https://img.example.org/meme.jpg"}},
            ],
        }
        item = await src.capture_latest_message("10001", payload)
        self.assertIsNotNone(item)
        assert item is not None
        self.assertEqual(judge.llm_calls, 0)

        sent: list[Any] = []

        async def fake_send(umo: str, chain: Any) -> dict[str, str]:
            sent.append((umo, chain))
            return {"message_id": "42"}

        sink = AstrBotSink(send_fn=fake_send)
        res = await sink.deliver(item, "aiocqhttp:GroupMessage:20002")
        self.assertTrue(res.ok)
        elems = sent[0][1].chain
        self.assertTrue(any(isinstance(e, Plain) and "大色迷群" in e.text for e in elems))
        self.assertTrue(any(isinstance(e, Image) and e.url == "https://img.example.org/meme.jpg" for e in elems))

    async def test_stage2_llm_judge_filters_long_daily_chat_and_caches_verdicts(self) -> None:
        daily_chat = "我今天早上出门上班路上堵了整整四十分钟，到了公司发现忘带工牌真是服了"
        joke_text = "今天去肯德基点餐，服务员问我要点什么，我说疯狂星期四谁V我50，结果后面排队大哥把付款码递过来了"

        async def fake_llm(prompt: str) -> str:
            if "忘带工牌" in prompt:
                return "<think>ordinary daily commute complaint, could be MEME or CHAT</think>\nCHAT"
            return "MEME"

        judge = DailyChatJudge(llm_invoker=fake_llm)
        src = LocalOneBotSource(
            db=self.db,
            source_groups=["10001"],
            chat_judge=judge,
        )

        # 1. Long daily chat blocked by LLM and cached
        blocked = await src.capture_latest_message(
            "10001",
            {"message_id": "m_chat_1", "time": 200, "message": [{"type": "text", "data": {"text": daily_chat}}]},
        )
        self.assertIsNone(blocked)
        self.assertEqual(judge.llm_calls, 1)
        self.assertEqual(src.daily_chat_filtered_count, 1)

        # Second time hits LRU cache -> 0 extra LLM calls
        blocked_again = await src.capture_latest_message(
            "10001",
            {"message_id": "m_chat_2", "time": 201, "message": [{"type": "text", "data": {"text": daily_chat}}]},
        )
        self.assertIsNone(blocked_again)
        self.assertEqual(judge.llm_calls, 1)
        self.assertEqual(src.daily_chat_filtered_count, 2)

        # 2. Standalone joke approved by LLM with :meme_verified
        kept = await src.capture_latest_message(
            "10001",
            {"message_id": "m_joke_1", "time": 202, "message": [{"type": "text", "data": {"text": joke_text}}]},
        )
        self.assertIsNotNone(kept)
        assert kept is not None
        self.assertTrue(kept.attribution.origin_label.endswith(":meme_verified"))
        self.assertEqual(judge.llm_calls, 2)
        self.assertFalse(
            is_filtered_local_text_item(
                kept, filter_daily_chat=True, min_text_length=20, chat_judge=judge
            ).is_chat
        )

    async def test_history_scan_llm_budget_caps_at_3_and_reaches_meme_image(self) -> None:
        async def always_chat(_prompt: str) -> str:
            return "CHAT"

        judge = DailyChatJudge(llm_invoker=always_chat)
        src = LocalOneBotSource(
            db=self.db,
            source_groups=["10001"],
            chat_judge=judge,
            max_llm_checks_per_scan=3,
        )

        meme_msg = {
            "message_id": "m_img",
            "time": 100,
            "message": [{"type": "image", "data": {"url": "https://img.example.org/deep.jpg"}}],
        }
        chat_msgs = [
            {
                "message_id": f"m_c_{i}",
                "time": 200 + i,
                "message": [
                    {
                        "type": "text",
                        "data": {
                            "text": f"我今天下班顺路去菜市场买了两斤排骨和一棵大白菜准备回家炖汤喝第{i}段"
                        },
                    }
                ],
            }
            for i in range(8)
        ]

        async def fake_history(_gid: str, count: int = 50) -> list[dict[str, Any]]:
            self.assertEqual(count, 50)
            return [meme_msg, *chat_msgs]

        captured = await src.refresh_latest_from_history(fake_history)
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0].blocks[0].url, "https://img.example.org/deep.jpg")
        self.assertEqual(judge.llm_calls, 3)

    async def test_emoji_like_mode_preserves_short_upvoted_remarks(self) -> None:
        src = LocalOneBotSource(
            db=self.db, source_groups=["10001"], media_only=False, min_text_length=20
        )

        async def fake_get_msg(_mid: str) -> dict[str, Any]:
            return {
                "message_id": "m_like",
                "message": [{"type": "text", "data": {"text": "本地源群高赞神评"}}],
            }

        liked = await src.handle_emoji_like_event(
            {
                "notice_type": "group_msg_emoji_like",
                "group_id": 10001,
                "message_id": "m_like",
                "likes": [{"emoji_id": "128077", "count": 3}],
                "is_add": True,
            },
            get_msg=fake_get_msg,
        )
        self.assertIsNotNone(liked)
        assert liked is not None
        self.assertTrue(liked.attribution.origin_label.endswith(":emoji_like"))
        self.assertFalse(
            is_filtered_local_text_item(
                liked, media_only=False, filter_daily_chat=True, min_text_length=20
            ).is_chat
        )


class TestLegacyCacheGuardSinkAndPanel(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)

    async def asyncTearDown(self) -> None:
        self._tmp.cleanup()

    async def test_legacy_cached_long_daily_chat_evicted_by_manual_pull_and_meme_delivered(self) -> None:
        provider = _FakeProvider("CHAT")
        ctx = _FakeContext(provider)
        cfg = _FakeConfig(
            {
                "local_onebot_groups": ["10001"],
                "target_groups": ["aiocqhttp:GroupMessage:20002"],
            }
        )
        plugin = SowingDiscordPlugin(
            context=ctx,
            config=cfg,
            data_dir=self.tmp_path / "plugin_data",
            start_background_tasks=False,
        )
        sent: list[Any] = []

        async def fake_send(umo: str, chain: Any) -> dict[str, str]:
            sent.append((umo, chain))
            return {"message_id": "999"}

        plugin.sink._send_fn = fake_send
        try:
            self.assertTrue(plugin.local_filter_daily_chat)
            self.assertEqual(plugin.local_min_text_length, 20)

            legacy_short = MemeItem(
                id="legacy-short",
                source_type="local",
                hub_id="local",
                summary="大色迷群",
                tags=["本地源群"],
                attribution=MemeAttribution(origin_label="source_group:10001"),
                blocks=[MemeBlock(type="text", text="大色迷群")],
            )
            legacy_long_chat = MemeItem(
                id="legacy-long-chat",
                source_type="local",
                hub_id="local",
                summary="我今天早上出门上班路上堵了整整四十分钟，到了公司发现忘带工牌真是服了",
                tags=["本地源群"],
                score=200.0,
                attribution=MemeAttribution(origin_label="source_group:10001"),
                blocks=[
                    MemeBlock(
                        type="text",
                        text="我今天早上出门上班路上堵了整整四十分钟，到了公司发现忘带工牌真是服了",
                    )
                ],
            )
            valid_img_meme = MemeItem(
                id="valid-img-1",
                source_type="local",
                hub_id="local",
                tags=["本地源群"],
                score=100.0,
                attribution=MemeAttribution(origin_label="source_group:10001"),
                blocks=[MemeBlock(type="image", url="https://img.example.org/valid.jpg")],
            )

            plugin.db.upsert_item(legacy_short, source_id="local:onebot", fetched_at=100)
            plugin.db.upsert_item(legacy_long_chat, source_id="local:onebot", fetched_at=101)
            plugin.db.upsert_item(valid_img_meme, source_id="local:onebot", fetched_at=102)

            # Stage 1 blocks legacy_short synchronously
            self.assertFalse(plugin.meme_filter.matches(legacy_short))
            self.assertTrue(MemeFilter().matches(legacy_short))

            # pull_and_deliver hits legacy_long_chat -> LLM judges CHAT -> evicts it -> skips to valid_img_meme
            res = await plugin.manual_pull_handler.pull_and_deliver(
                "aiocqhttp:GroupMessage:20002", trigger_type="manual"
            )
            self.assertTrue(res.ok)
            assert res.item is not None
            self.assertEqual(res.item.uid, valid_img_meme.uid)
            self.assertIsNone(plugin.db.get_item(legacy_long_chat.uid))
            self.assertEqual(len(provider.calls), 1)
            self.assertEqual(len(sent), 1)

            # Panel validation & hot-reload
            with self.assertRaises(ValueError):
                await plugin.panel.save_settings({"local_filter_daily_chat": "yes"})
            with self.assertRaises(ValueError):
                await plugin.panel.save_settings({"local_min_text_length": True})
            with self.assertRaises(ValueError):
                await plugin.panel.save_settings({"local_min_text_length": 2001})

            panel_res = await plugin.panel.save_settings(
                {"local_filter_daily_chat": False, "local_min_text_length": 35}
            )
            self.assertFalse(panel_res["settings"]["local_filter_daily_chat"])
            self.assertEqual(panel_res["settings"]["local_min_text_length"], 35)
            self.assertIn("daily_chat_filtered_count", panel_res["status"])
            self.assertFalse(plugin.local_onebot_source.filter_daily_chat)  # type: ignore[union-attr]
            self.assertFalse(plugin.meme_filter.local_filter_daily_chat)
            self.assertFalse(plugin.manual_pull_handler.local_filter_daily_chat)

            status_off = plugin.admin_handler.handle("aiocqhttp:GroupMessage:20002", "状态")
            self.assertIn("日常聊天过滤：仅字数过滤（至少 35 字）", status_off)

            await plugin.panel.save_settings({"local_filter_daily_chat": True})
            status_on = plugin.admin_handler.handle("aiocqhttp:GroupMessage:20002", "状态")
            self.assertIn("日常聊天过滤：开启（规则 + LLM 识别，段子至少 35 字）", status_on)
        finally:
            await plugin.terminate()

    async def test_sink_drops_orphan_caption_when_all_images_fail(self) -> None:
        sent: list[Any] = []

        async def fake_send(umo: str, chain: Any) -> dict[str, str]:
            sent.append((umo, chain))
            return {"message_id": "1"}

        sink = AstrBotSink(send_fn=fake_send)
        broken_item = MemeItem(
            id="broken-img-1",
            source_type="local",
            blocks=[
                MemeBlock(type="text", text="大色迷群"),
                MemeBlock(type="image", url="file:///etc/passwd"),
            ],
        )
        self.assertEqual(await sink.build_chains(broken_item, "aiocqhttp:GroupMessage:20002"), [])
        res = await sink.deliver(broken_item, "aiocqhttp:GroupMessage:20002")
        self.assertFalse(res.ok)
        self.assertEqual(res.error, "empty_meme_content")
        self.assertEqual(sent, [])


class TestFullStackJointIntegration(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)

    async def asyncTearDown(self) -> None:
        self._tmp.cleanup()

    async def test_webui_html_js_panel_and_schema_contract_parity(self) -> None:
        plugin_dir = PLUGIN_DIR
        index_html = (plugin_dir / "pages" / "banshi" / "index.html").read_text(
            encoding="utf-8"
        )
        app_js = (plugin_dir / "pages" / "banshi" / "app.js").read_text(
            encoding="utf-8"
        )
        schema = json.loads(
            (plugin_dir / "_conf_schema.json").read_text(encoding="utf-8")
        )

        # 1. Every DOM id referenced via get("...") in app.js must exist in index.html
        html_ids = set(re.findall(r'\bid="([^"]+)"', index_html))
        js_ids = set(re.findall(r'\bget\("([^"]+)"\)', app_js))
        self.assertTrue(js_ids, "Expected DOM IDs referenced in app.js")
        missing_ids = sorted(js_ids - html_ids)
        self.assertEqual(missing_ids, [], f"Missing HTML IDs referenced by app.js: {missing_ids}")

        # 2. Every settings payload key submitted by app.js must align with schema, dashboard, and panel route
        payload = {
            "delivery_mode": "schedule",
            "local_capture_mode": "latest",
            "schedule_interval_sec": 300,
            "quiet_hours": "",
            "local_emoji_threshold": 3,
            "source_group_silent": True,
            "local_skip_stickers": True,
            "local_filter_daily_chat": True,
            "local_media_only": False,
            "local_min_text_length": 20,
            "local_filter_ads": True,
            "ad_filter_keywords": ["promo.example"],
            "qq_native_forward": True,
            "official_hub_enabled": False,
        }
        for key in payload:
            self.assertIn(key, schema, f"Key {key} missing from _conf_schema.json")

        cfg = _FakeConfig({"local_onebot_groups": ["10001"], "target_groups": ["20002"]})
        plugin = SowingDiscordPlugin(
            context=None,
            config=cfg,
            data_dir=self.tmp_path / "panel_contract",
            start_background_tasks=False,
        )
        try:
            dash = await plugin.panel.dashboard()
            for key in payload:
                self.assertIn(key, dash["settings"], f"Key {key} missing from dashboard settings")
            self.assertIn("ad_filtered_count", dash["status"])
            self.assertIn("daily_chat_filtered_count", dash["status"])

            # Invoke registered panel route handler directly
            method, route_fn = plugin.panel.routes["/astrbot_sowing_discord/settings"]
            self.assertEqual(method, "POST")
            save_resp = await route_fn(payload)
            if isinstance(save_resp, tuple):
                body, status_code = save_resp
                self.assertEqual(status_code, 200)
            else:
                body = save_resp
            self.assertEqual(body["status"], "ok")
            self.assertTrue(body["data"]["settings"]["local_filter_daily_chat"])
            self.assertEqual(body["data"]["settings"]["local_min_text_length"], 20)
        finally:
            await plugin.terminate()

    async def test_end_to_end_onebot_llm_panel_schedule_and_manual_delivery(self) -> None:
        tiny_png_b64 = base64.b64encode(
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
        ).decode("ascii")

        history_messages = [
            {
                "message_id": "m_100",
                "time": 100,
                "message_seq": 100,
                "user_id": "111",
                "message": [
                    {
                        "type": "text",
                        "data": {
                            "text": "今天去肯德基点餐，服务员问我要点什么，我说疯狂星期四谁V我50，结果后面排队大哥把付款码递过来了"
                        },
                    }
                ],
            },
            {
                "message_id": "m_110",
                "time": 110,
                "message_seq": 110,
                "user_id": "222",
                "message": [{"type": "forward", "data": {"id": "fwd-100"}}],
            },
            {
                "message_id": "m_111",
                "time": 111,
                "message_seq": 111,
                "user_id": "222",
                "message": [{"type": "text", "data": {"text": "大色迷群"}}],
            },
            {
                "message_id": "m_120",
                "time": 120,
                "message_seq": 120,
                "user_id": "333",
                "message": [
                    {"type": "text", "data": {"text": "大色迷群"}},
                    {
                        "type": "image",
                        "data": {
                            "file": "nt1.png",
                            "url": "https://multimedia.nt.qq.com.cn/pic1",
                        },
                    },
                ],
            },
            {
                "message_id": "m_130",
                "time": 130,
                "message_seq": 130,
                "user_id": "444",
                "message": [{"type": "text", "data": {"text": "领券 https://e.tb.cn/h.Ad999"}}],
            },
            {
                "message_id": "m_140",
                "time": 140,
                "message_seq": 140,
                "user_id": "555",
                "message": [
                    {"type": "text", "data": {"text": "大色迷群"}},
                    {
                        "type": "image",
                        "data": {
                            "sub_type": 1,
                            "summary": "[动画表情]",
                            "url": "https://img.example.org/sticker.gif",
                        },
                    },
                ],
            },
            {
                "message_id": "m_150",
                "time": 150,
                "message_seq": 150,
                "user_id": "666",
                "message": [
                    {
                        "type": "text",
                        "data": {
                            "text": "我今天早上出门上班路上堵了整整四十分钟，到了公司发现忘带工牌真是服了"
                        },
                    }
                ],
            },
            {
                "message_id": "m_160",
                "time": 160,
                "message_seq": 160,
                "user_id": "777",
                "message": [
                    {"type": "reply", "data": {"id": "88"}},
                    {
                        "type": "text",
                        "data": {
                            "text": "确实如此，昨天那位老哥也是这么折腾了大半天才发现原因"
                        },
                    },
                ],
            },
            {
                "message_id": "m_161",
                "time": 161,
                "message_seq": 161,
                "user_id": "888",
                "message": [
                    {"type": "at", "data": {"qq": "77"}},
                    {"type": "text", "data": {"text": "晚上有人一起上号打游戏吗"}},
                ],
            },
        ]

        sent_group_msgs: list[tuple[str, Any]] = []
        sent_forwards: list[tuple[str, list[dict[str, Any]]]] = []
        llm_prompts: list[str] = []

        class _JointBot:
            async def call_action(self, action: str, **params: Any) -> Any:
                if action == "get_group_list":
                    return [
                        {"group_id": 10001, "group_name": "测试源群"},
                        {"group_id": 20002, "group_name": "测试目标群"},
                    ]
                if action == "get_group_msg_history":
                    return {"messages": list(history_messages)}
                if action == "get_forward_msg":
                    if params.get("id") == "fwd-100":
                        return {
                            "messages": [
                                {
                                    "type": "node",
                                    "data": {
                                        "user_id": "10",
                                        "nickname": "甲",
                                        "content": [{"type": "text", "data": {"text": "逆天聊天记录第一句"}}],
                                    },
                                },
                                {
                                    "type": "node",
                                    "data": {
                                        "user_id": "20",
                                        "nickname": "乙",
                                        "content": [{"type": "text", "data": {"text": "逆天聊天记录第二句"}}],
                                    },
                                },
                            ]
                        }
                    return {"messages": []}
                if action == "get_image":
                    if params.get("file") == "nt1.png":
                        return {"base64": tiny_png_b64}
                    return {}
                if action == "send_group_forward_msg":
                    gid = str(params.get("group_id", ""))
                    nodes = list(params.get("messages") or [])
                    sent_forwards.append((gid, nodes))
                    return {"message_id": f"fwd-sent-{len(sent_forwards)}"}
                if action == "send_group_msg":
                    gid = str(params.get("group_id", ""))
                    sent_group_msgs.append((gid, params.get("message")))
                    return {"message_id": f"msg-sent-{len(sent_group_msgs)}"}
                return {}

        bot = _JointBot()

        class _JointPlatform:
            def __init__(self) -> None:
                self.bot = bot

            def meta(self) -> Any:
                return SimpleNamespace(id="napcat", name="aiocqhttp")

            def get_client(self) -> Any:
                return self.bot

        platform = _JointPlatform()

        class _JointPlatformMgr:
            platform_insts = [platform]

            def get_insts(self) -> list[Any]:
                return self.platform_insts

        class _JointContext:
            def __init__(self) -> None:
                self.platform_manager = _JointPlatformMgr()

            def get_platform_inst(self, pid: str) -> Any:
                return platform if pid == "napcat" else None

            async def get_current_chat_provider_id(self, _umo: str) -> str:
                return "joint-mock-provider"

            async def llm_generate(
                self,
                *,
                chat_provider_id: str,
                prompt: str,
                system_prompt: str | None = None,
            ) -> Any:
                assert chat_provider_id == "joint-mock-provider"
                assert system_prompt
                llm_prompts.append(prompt)
                if "疯狂星期四" in prompt:
                    return SimpleNamespace(
                        completion_text="<think>classic KFC Thursday joke</think>\nMEME"
                    )
                return SimpleNamespace(
                    completion_text="<think>ordinary daily commute complaint</think>\nCHAT"
                )

            async def send_message(self, umo: str, chain: Any) -> bool:
                gid = umo.rsplit(":", 1)[-1]
                sent_group_msgs.append((gid, chain))
                return True

        ctx = _JointContext()
        cfg = _FakeConfig(
            {
                "local_onebot_groups": ["10001"],
                "target_groups": ["napcat:GroupMessage:20002"],
                "delivery_mode": "schedule",
                "local_capture_mode": "latest",
                "source_group_silent": True,
                "local_skip_stickers": True,
                "local_filter_daily_chat": True,
                "local_media_only": False,
                "local_min_text_length": 20,
                "local_filter_ads": True,
                "qq_native_forward": True,
                "official_hub_enabled": False,
            }
        )
        plugin = SowingDiscordPlugin(
            context=ctx,
            config=cfg,
            data_dir=self.tmp_path / "joint_e2e",
            start_background_tasks=False,
        )

        class _SimEvent:
            def __init__(self, umo: str, raw_message: dict[str, Any], text: str = "") -> None:
                self.unified_msg_origin = umo
                self._umo = umo
                self._text = text
                self.cleared = False
                self.stopped = False
                self.message_obj = SimpleNamespace(
                    raw_message=raw_message,
                    message=[],
                    message_id=str(raw_message.get("message_id", "")),
                    timestamp=raw_message.get("time", 100),
                )

            def get_group_id(self) -> str:
                return self._umo.rsplit(":", 1)[-1]

            def get_sender_id(self) -> str:
                return str(self.message_obj.raw_message.get("user_id", "999"))

            def get_self_id(self) -> str:
                return "10000"

            def get_message_str(self) -> str:
                return self._text

            def clear_result(self) -> None:
                self.cleared = True

            def stop_event(self) -> None:
                self.stopped = True

            def plain_result(self, text: str) -> str:
                return text

        try:
            # 1. Source group realtime short chat + /搬史 silenced without LLM calls or outbound msgs
            ev_src_chat = _SimEvent(
                "napcat:GroupMessage:10001",
                {
                    "message_id": "rt_1",
                    "time": 162,
                    "user_id": "1234",
                    "message": [{"type": "text", "data": {"text": "大色迷群"}}],
                },
                text="大色迷群",
            )
            await plugin.on_group_message(ev_src_chat)
            self.assertTrue(ev_src_chat.stopped)
            self.assertEqual(len(llm_prompts), 0)
            self.assertEqual(plugin.local_onebot_source.get_latest_items(), [])  # type: ignore[union-attr]

            ev_src_cmd = _SimEvent(
                "napcat:GroupMessage:10001",
                {"message_id": "rt_2", "time": 163, "user_id": "1234", "message": []},
                text="/搬史",
            )
            cmd_src_out = [r async for r in plugin.cmd_manual_pull(ev_src_cmd)]
            self.assertEqual(cmd_src_out, [])
            self.assertTrue(ev_src_cmd.stopped)

            # 2. Scheduled tick: skips 161..130, delivers m_120 (image + "大色迷群" caption intact!)
            delivered = await plugin.run_scheduled_tick()
            self.assertEqual(delivered, ["napcat:GroupMessage:20002"])
            self.assertEqual(len(sent_group_msgs), 1)
            self.assertEqual(sent_group_msgs[0][0], "20002")
            chain_elems = sent_group_msgs[0][1].chain
            self.assertTrue(
                any(isinstance(e, Plain) and "大色迷群" in e.text for e in chain_elems)
            )
            self.assertTrue(any(isinstance(e, Image) for e in chain_elems))
            self.assertEqual(len(llm_prompts), 1)  # Only m_150 needed LLM!

            # 3. WebUI deliver-now: skips trailing m_111 ("大色迷群"), delivers m_110 merged forward
            res_fwd = await plugin.deliver_now_to_target("napcat:GroupMessage:20002")
            self.assertTrue(res_fwd["item_uid"].startswith("local:"))
            self.assertEqual(len(sent_forwards), 1)
            self.assertEqual(sent_forwards[0][0], "20002")
            fwd_names = [n["data"]["name"] for n in sent_forwards[0][1]]
            self.assertEqual(fwd_names, ["群友A", "群友B"])

            # 4. Target group /搬史: delivers m_100 (KFC Thursday pure-text joke approved by LLM)
            ev_tgt_cmd = _SimEvent(
                "napcat:GroupMessage:20002",
                {"message_id": "tgt_1", "time": 200, "user_id": "5555", "message": []},
                text="/搬史",
            )
            cmd_tgt_out = [r async for r in plugin.cmd_manual_pull(ev_tgt_cmd)]
            self.assertEqual(cmd_tgt_out, [])
            self.assertEqual(len(sent_group_msgs), 2)
            self.assertEqual(sent_group_msgs[1][0], "20002")
            joke_elems = sent_group_msgs[1][1].chain
            self.assertTrue(
                any(isinstance(e, Plain) and "疯狂星期四" in e.text for e in joke_elems)
            )

            # 5. Verify source group 10001 NEVER received any message, and dashboard/admin metrics match
            self.assertFalse(any(gid == "10001" for gid, _ in sent_group_msgs))
            self.assertFalse(any(gid == "10001" for gid, _ in sent_forwards))

            dash = await plugin.panel.dashboard()
            self.assertGreaterEqual(dash["status"]["ad_filtered_count"], 1)
            self.assertGreaterEqual(dash["status"]["daily_chat_filtered_count"], 5)
            self.assertEqual(dash["status"]["sent_records"], 3)

            status_reply = plugin.admin_handler.handle("napcat:GroupMessage:20002", "状态")
            self.assertIn("日常聊天过滤：开启（规则 + LLM 识别，段子至少 20 字）", status_reply)
        finally:
            await plugin.terminate()


if __name__ == "__main__":
    unittest.main()
