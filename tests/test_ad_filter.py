"""Tests for ad filtering across pipeline, LocalOneBotSource, AdminHandler, and BanshiPanel."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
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
from models.meme import ChatContentPart, ChatMessageNode, MemeBlock, MemeItem
from pipeline.ad_filter import (
    detect_ad,
    detect_ad_in_onebot_segments,
    is_ad_meme_item,
    normalize_ad_keywords,
)
from pipeline.filter import MemeFilter
from sources.local_onebot_source import LocalOneBotSource
from storage.db import SowingDB


class _FakeConfig(dict):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.save_count = 0

    def save_config(self) -> None:
        self.save_count += 1


class _FakeMediaCache:
    def __init__(self) -> None:
        self.download_calls: list[str] = []
        self.put_calls: list[str] = []

    def find_cached(self, _key: str) -> None:
        return None

    async def get_or_download(self, url: str) -> Path:
        self.download_calls.append(url)
        raise RuntimeError("should not be called for ads")

    def put_url_bytes(self, key: str, _data: bytes, ext: str = "") -> None:
        self.put_calls.append(f"{key}{ext}")


class TestAdFilterRules(unittest.TestCase):
    def test_normalize_ad_keywords(self) -> None:
        self.assertEqual(
            normalize_ad_keywords(" Foo.com, bar.cn\nfoo.com；baz，  "),
            ["Foo.com", "bar.cn", "baz"],
        )
        self.assertEqual(
            normalize_ad_keywords(["Alpha", "alpha", "  beta, gamma "]),
            ["Alpha", "beta", "gamma"],
        )
        self.assertEqual(normalize_ad_keywords(None), [])

    def test_taobao_tmall_jd_pdd_links(self) -> None:
        ad_samples = [
            "好物推荐 https://item.taobao.com/item.htm?id=123456",
            "https://detail.tmall.com/item.htm?id=999",
            "点击抢购 https://e.tb.cn/h.gABCDEF?tk=xyz",
            "bare link e.tb.cn/h.123456",
            "https://u.jd.com/QaBcDeF",
            "u.jd.com/AbCdEf",
            "https://item.jd.com/100012345.html",
            "神价链接 https://3.cn/1xAbCd",
            "m.3.cn/abc123",
            "3.cn/xyz999",
            "https://mobile.yangkeduo.com/goods.html?goods_id=1",
            "https://detail.vip.com/detail-123.html",
            "https://product.suning.com/0000000/123.html",
        ]
        for sample in ad_samples:
            with self.subTest(sample=sample):
                res = detect_ad([sample])
                self.assertTrue(res.is_ad, f"expected ad for: {sample}")

    def test_taokouling_and_strong_phrases(self) -> None:
        samples = [
            "￥Ab12Cd34Ef5￥",
            "78🗝aBcDeFgHiJ￥",
            "【淘宝】CZ0001 速来抢购",
            "复制打开淘宝 领取专属补贴",
            "领券下单更划算",
            "复制这条信息打开京东 查看详情",
        ]
        for sample in samples:
            with self.subTest(sample=sample):
                self.assertTrue(detect_ad([sample]).is_ad)

    def test_false_positive_protection(self) -> None:
        safe_samples = [
            "今天天气真好，来张梗图",
            "myjd.com 是我随便写的域名",
            "版本号升级到 v3.cn 没带路径",
            "https://www.bilibili.com/video/BV1xx411c7mD 我在淘宝买了盲盒开箱",
            "群友吐槽：今天又看见百亿补贴广告了",
            "代码里写了个 CZ1234 编号",
        ]
        for sample in safe_samples:
            with self.subTest(sample=sample):
                res = detect_ad([sample], is_forward=True)
                self.assertFalse(res.is_ad, f"unexpected ad match {res} for: {sample}")

        # Bilibili QQ mini-app JSON card mentioning 淘宝 in desc must NOT trigger
        bili_card = json.dumps(
            {
                "app": "com.tencent.miniapp_01",
                "prompt": "[QQ小程序]哔哩哔哩",
                "meta": {
                    "detail_1": {
                        "title": "哔哩哔哩",
                        "desc": "我在淘宝买了盲盒测评",
                        "qqdocurl": "https://b23.tv/abc123",
                    }
                },
            },
            ensure_ascii=False,
        )
        res_bili = detect_ad_in_onebot_segments(
            [{"type": "json", "data": {"data": bili_card}}]
        )
        self.assertFalse(res_bili.is_ad, f"unexpected ad match: {res_bili}")

    def test_custom_keywords_case_insensitive(self) -> None:
        self.assertFalse(detect_ad(["快来逛 PromoHub.example"]).is_ad)
        res = detect_ad(
            ["快来逛 PromoHub.example"], custom_keywords=["promohub.example"]
        )
        self.assertTrue(res.is_ad)
        self.assertEqual(res.reason, "keyword:promohub.example")

    def test_real_obfuscated_forward_ads_and_normal_memes(self) -> None:
        obfuscated_ads = [
            [
                "马上就",
                "跨年元旦节",
                "了，还不知道准备什么",
                "🎁",
                "给女朋友的群u，\n这个神倦后69",
                "💰",
                "的Casio手表",
            ],
            [
                "wow，捡漏无敌跳",
                "🌊",
                "价白象方便面",
                "❗️",
                "12桶️27",
                "💰",
                "左右？",
                "❗️",
            ],
        ]
        for parts in obfuscated_ads:
            with self.subTest(parts=parts):
                res = detect_ad(parts, is_forward=True)
                self.assertTrue(res.is_ad, f"expected obfuscated ad for: {parts}")

        real_normal_memes = [
            [
                "GalGame那些感人至深的语录",
                "✨",
                "全網最",
                "🔥",
                "の搬石发源地",
                "↓",
                "🤤零食好物🐑毛薅不停↓",
                "https://qm.qq.com/q/example",
            ],
            [
                "宝马X5年度最佳的广告👍",
                "我真是羡慕了",
                "✨",
                "全網最",
                "🔥",
                "の搬石聚集地",
                "↓",
                "https://qm.qq.com/q/example2",
            ],
            [
                "闲",
                "🐟",
                "真是神一样的存在啊",
                "简直是堪比",
                "嘿市啊",
                "✨",
                "全網最",
                "🔥",
                "の搬石聚集地",
            ],
        ]
        for parts in real_normal_memes:
            with self.subTest(parts=parts):
                res = detect_ad(parts, is_forward=True)
                self.assertFalse(res.is_ad, f"unexpected ad match {res} for: {parts}")

    def test_top_level_json_card_and_meme_filter_cached_items(self) -> None:
        jd_card = json.dumps(
            {
                "app": "com.tencent.miniapp_01",
                "prompt": "[QQ小程序]京东购物",
                "meta": {
                    "detail_1": {
                        "title": "京东购物",
                        "desc": "超值秒杀",
                        "qqdocurl": "https://u.jd.com/ZZ9988",
                    }
                },
            },
            ensure_ascii=False,
        )
        res = detect_ad_in_onebot_segments(
            [
                {"type": "image", "data": {"url": "https://img.example.org/p.jpg"}},
                {"type": "json", "data": {"data": jd_card}},
            ]
        )
        self.assertTrue(res.is_ad)

        # Already-cached MemeItem with nested forward_quote containing tb.cn link
        cached_ad = MemeItem(
            id="cached-ad-1",
            source_type="local",
            blocks=[
                MemeBlock(
                    type="chat_record",
                    messages=[
                        ChatMessageNode(
                            sender_alias="群友A",
                            content=[
                                ChatContentPart(
                                    type="forward_quote",
                                    title="嵌套聊天记录",
                                    messages=[
                                        ChatMessageNode(
                                            sender_alias="群友B",
                                            content=[
                                                ChatContentPart(
                                                    type="text",
                                                    text="神价速冲 https://e.tb.cn/h.9999",
                                                )
                                            ],
                                        )
                                    ],
                                )
                            ],
                        )
                    ],
                )
            ],
        )
        clean_meme = MemeItem(
            id="clean-1",
            source_type="local",
            blocks=[
                MemeBlock(
                    type="image",
                    url="https://cdn.example.org/taobao.com/not-checked.png",
                ),
                MemeBlock(type="text", text="笑死我了"),
            ],
        )

        self.assertTrue(is_ad_meme_item(cached_ad).is_ad)
        self.assertFalse(is_ad_meme_item(clean_meme).is_ad)

        flt = MemeFilter(filter_ads=True)
        self.assertEqual([i.id for i in flt.filter_items([cached_ad, clean_meme])], ["clean-1"])
        flt_off = MemeFilter(filter_ads=False)
        self.assertEqual(
            [i.id for i in flt_off.filter_items([cached_ad, clean_meme])],
            ["cached-ad-1", "clean-1"],
        )


class TestLocalOneBotAdFilter(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.db = SowingDB(self.tmp_path / "local.db")
        self.cache = _FakeMediaCache()

    async def asyncTearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()

    async def test_forward_combined_ads_blocked_without_image_download(self) -> None:
        src = LocalOneBotSource(
            db=self.db,
            source_groups=["10001"],
            media_cache=self.cache,
            filter_ads=True,
            ad_keywords=["secretpromo.cn"],
        )
        get_image_calls: list[str] = []

        async def fake_get_image(fid: str) -> dict[str, Any]:
            get_image_calls.append(fid)
            return {"url": "https://img.example.org/ad.jpg"}

        jd_card = json.dumps(
            {
                "app": "com.tencent.miniapp_01",
                "prompt": "[QQ小程序]京东购物",
                "meta": {"detail_1": {"title": "京东购物", "desc": "点击抢购"}},
            },
            ensure_ascii=False,
        )

        cases = [
            (
                "fwd_tb",
                [
                    {"type": "image", "data": {"file": "ad1.jpg", "url": "https://multimedia.nt.qq.com.cn/ad1"}},
                    {"type": "text", "data": {"text": "快冲 https://e.tb.cn/h.abc123"}},
                ],
            ),
            (
                "fwd_jd_json",
                [
                    {"type": "image", "data": {"file": "ad2.jpg", "url": "https://img.example.org/ad2.jpg"}},
                    {"type": "json", "data": {"data": jd_card}},
                ],
            ),
            (
                "fwd_xml_share",
                [
                    {"type": "image", "data": {"file": "ad3.jpg", "url": "https://img.example.org/ad3.jpg"}},
                    {"type": "share", "data": {"url": "https://item.taobao.com/item.htm?id=1", "title": "好物"}},
                ],
            ),
            (
                "fwd_disguised_combo",
                [
                    {"type": "image", "data": {"file": "ad4.jpg", "url": "https://img.example.org/ad4.jpg"}},
                    {"type": "text", "data": {"text": "【京东自营】维达抽纸 券后到手19.9包邮 https://sourl.cn/abc"}},
                ],
            ),
            (
                "fwd_custom_kw",
                [
                    {"type": "text", "data": {"text": "线报来自 SECRETPROMO.CN"}},
                ],
            ),
        ]

        for idx, (mid, node_content) in enumerate(cases, start=1):
            payload = {
                "message_id": mid,
                "time": 1700000000 + idx,
                "message": [
                    {
                        "type": "image",
                        "data": {
                            "file": f"top_{mid}.jpg",
                            "url": f"https://img.example.org/top_{mid}.jpg",
                        },
                    },
                    {
                        "type": "forward",
                        "data": {
                            "content": [
                                {"type": "node", "data": {"user_id": "1", "content": node_content}}
                            ]
                        },
                    },
                ],
            }
            item = await src.capture_latest_message("10001", payload, get_image=fake_get_image)
            self.assertIsNone(item, f"case {mid} should be filtered")

        self.assertEqual(src.ad_filtered_count, len(cases))
        self.assertEqual(get_image_calls, [])
        self.assertEqual(self.cache.download_calls, [])

    async def test_nested_forward_expanded_and_filtered(self) -> None:
        src = LocalOneBotSource(db=self.db, source_groups=["10001"], filter_ads=True)
        get_forward_calls: list[str] = []

        async def fake_get_forward(fid: str) -> list[dict[str, Any]]:
            get_forward_calls.append(fid)
            if fid == "outer":
                return [
                    {
                        "type": "node",
                        "data": {
                            "user_id": "1",
                            "content": [{"type": "forward", "data": {"id": "inner"}}],
                        },
                    }
                ]
            if fid == "inner":
                return [
                    {
                        "type": "node",
                        "data": {
                            "user_id": "2",
                            "content": [{"type": "text", "data": {"text": "神价 https://u.jd.com/xyz999"}}],
                        },
                    }
                ]
            return []

        payload = {
            "message_id": "nested_ad",
            "time": 1700000100,
            "message": [{"type": "forward", "data": {"id": "outer"}}],
        }
        item = await src.capture_latest_message("10001", payload, get_forward_msg=fake_get_forward)
        self.assertIsNone(item)
        self.assertEqual(get_forward_calls, ["outer", "inner"])
        self.assertEqual(src.ad_filtered_count, 1)

        # Clean nested forward should only call get_forward_msg once per ID
        get_forward_calls.clear()

        async def fake_clean_forward(fid: str) -> list[dict[str, Any]]:
            get_forward_calls.append(fid)
            return [
                {
                    "type": "node",
                    "data": {
                        "user_id": "1",
                        "content": [{"type": "text", "data": {"text": "笑死我了"}}],
                    },
                }
            ]

        clean_payload = {
            "message_id": "clean_fwd",
            "time": 1700000101,
            "message": [{"type": "forward", "data": {"id": "clean1"}}],
        }
        clean_item = await src.capture_latest_message(
            "10001", clean_payload, get_forward_msg=fake_clean_forward
        )
        self.assertIsNotNone(clean_item)
        self.assertEqual(get_forward_calls, ["clean1"])

    async def test_filter_disabled_and_history_skips_ad_to_valid(self) -> None:
        ad_msg = {
            "message_id": "m_ad",
            "time": 200,
            "message": [
                {
                    "type": "forward",
                    "data": {
                        "content": [
                            {
                                "type": "node",
                                "data": {
                                    "user_id": "1",
                                    "content": [{"type": "text", "data": {"text": "领券 https://e.tb.cn/h.Ad123"}}],
                                },
                            }
                        ]
                    },
                }
            ],
        }
        good_msg = {
            "message_id": "m_good",
            "time": 100,
            "message": [
                {
                    "type": "text",
                    "data": {
                        "text": "正经群聊笑话：今天去买水果老板说这瓜保熟，我问不熟咋办，他当场劈歪把秤砸了"
                    },
                }
            ],
        }

        async def fake_history(_gid: str, count: int = 20) -> list[dict[str, Any]]:
            return [good_msg, ad_msg]

        src_on = LocalOneBotSource(db=self.db, source_groups=["10001"], filter_ads=True)
        captured = await src_on.refresh_latest_from_history(fake_history)
        self.assertEqual(len(captured), 1)
        self.assertIn("正经群聊笑话", captured[0].summary)

        next_unsent = await src_on.find_next_unsent_from_history(
            fake_history, is_already_sent=lambda _uid: False
        )
        self.assertIsNotNone(next_unsent)
        assert next_unsent is not None
        self.assertIn("正经群聊笑话", next_unsent.summary)

        # Disabled filter captures the ad message
        src_off = LocalOneBotSource(db=self.db, source_groups=["10001"], filter_ads=False)
        cap_off = await src_off.capture_latest_message("10001", ad_msg)
        self.assertIsNotNone(cap_off)

    async def test_plugin_panel_hot_reload_and_admin_status(self) -> None:
        cfg = _FakeConfig(
            {
                "local_onebot_groups": ["10001"],
                "local_filter_ads": True,
                "ad_filter_keywords": [],
            }
        )
        plugin = SowingDiscordPlugin(
            context=None,
            config=cfg,
            data_dir=self.tmp_path / "plugin_data",
            start_background_tasks=False,
        )
        try:
            assert plugin.local_onebot_source is not None
            await plugin.local_onebot_source.capture_latest_message(
                "10001",
                {
                    "message_id": "ok1",
                    "time": 100,
                    "message": [
                        {
                            "type": "text",
                            "data": {
                                "text": "刚才去买水果老板拍着胸脯说这瓜肯定保熟，我问不熟咋办，他当场劈歪把秤砸了"
                            },
                        }
                    ],
                },
            )
            self.assertEqual(len(plugin.local_onebot_source.get_latest_items()), 1)

            # Reject invalid types
            with self.assertRaises(ValueError):
                await plugin.panel.save_settings({"local_filter_ads": "yes"})
            with self.assertRaises(ValueError):
                await plugin.panel.save_settings({"ad_filter_keywords": 123})

            res = await plugin.panel.save_settings(
                {
                    "local_filter_ads": False,
                    "ad_filter_keywords": ["badshop.example", "  内部券  "],
                }
            )
            self.assertFalse(res["settings"]["local_filter_ads"])
            self.assertEqual(res["settings"]["ad_filter_keywords"], ["badshop.example", "内部券"])
            self.assertFalse(plugin.local_onebot_source.filter_ads)
            self.assertEqual(plugin.local_onebot_source.ad_keywords, ["badshop.example", "内部券"])
            self.assertFalse(plugin.meme_filter.filter_ads)
            self.assertEqual(plugin.meme_filter.ad_keywords, ["badshop.example", "内部券"])
            # Cache cleared on setting change
            self.assertEqual(plugin.local_onebot_source.get_latest_items(), [])
            self.assertGreaterEqual(cfg.save_count, 1)

            status_text = plugin.admin_handler.handle("aiocqhttp:GroupMessage:20002", "状态")
            self.assertIn("广告过滤：关闭", status_text)

            await plugin.panel.save_settings({"local_filter_ads": True})
            status_text_on = plugin.admin_handler.handle("aiocqhttp:GroupMessage:20002", "状态")
            self.assertIn("广告过滤：开启（自定义词 2 个）", status_text_on)
            dash = await plugin.panel.dashboard()
            self.assertIn("ad_filtered_count", dash["status"])
            self.assertTrue(dash["status"]["local_filter_ads"])
        finally:
            await plugin.terminate()


if __name__ == "__main__":
    unittest.main()
