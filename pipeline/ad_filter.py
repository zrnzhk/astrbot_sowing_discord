"""Lightweight, ReDoS-safe advertisement and e-commerce promo detector.

Targets Taobao/Tmall/JD/PDD links, Taokouling/share codes, QQ mini-app/share
cards, and promo-packed merged forward messages while minimizing false positives
on ordinary memes, chat logs, and video links.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
import html
import json
import re
from typing import Any

try:
    from ..models.meme import MemeItem
except ImportError:
    from models.meme import MemeItem

DEFAULT_AD_DOMAINS: tuple[str, ...] = (
    # Taobao / Tmall / Alibaba
    "taobao.com",
    "tmall.com",
    "tmall.hk",
    "tb.cn",
    "1688.com",
    "alimama.com",
    "aliapp.org",
    "etao.com",
    # JD
    "jd.com",
    "jd.hk",
    "jingxi.com",
    "yiyaojd.com",
    "jkcsjd.com",
    # Other shopping promo platforms
    "pinduoduo.com",
    "yangkeduo.com",
    "vip.com",
    "suning.com",
    "dpurl.cn",
)

_AD_DOMAIN_RE = re.compile(
    r"(?<![a-z0-9-])(?:[a-z0-9-]+\.)*(?:"
    + "|".join(re.escape(d) for d in DEFAULT_AD_DOMAINS)
    + r")(?![a-z0-9-])",
    re.IGNORECASE,
)

_JD_SHORT_URL_RE = re.compile(
    r"(?:https?://)?(?<![a-z0-9-])(?:[a-z0-9-]+\.)*3\.cn/[A-Za-z0-9_-]{3,}",
    re.IGNORECASE,
)

_TAOKOULING_SYMBOL_RE = re.compile(
    r"(?:[￥¥₴€₤¢₳]\s*[A-Za-z0-9]{8,14}\s*[￥¥₴€₤¢₳/]"
    r"|[0-9]{1,2}\s*[🔑🗝🔐🔓]\s*[A-Za-z0-9]{8,14}\s*[￥¥₴€₤¢₳/])"
)

_TAOBAO_CTX_CODE_RE = re.compile(
    r"\b(?:CZ|HU|MF|CA|ZH|TK|AC)\d{4}\b"
)

_TAOBAO_CTX_HINTS: tuple[str, ...] = ("淘宝", "天猫", "复制")

STRONG_AD_PHRASES: tuple[str, ...] = (
    "复制打开淘宝",
    "打开手机淘宝",
    "复制这条信息打开淘宝",
    "复制整段信息打开淘宝",
    "复制这段描述",
    "复製这段描述",
    "复制这条信息打开京东",
    "复制整段信息打开京东",
    "打开京东app",
    "打开淘宝app",
    "打开拼多多app",
    "淘口令",
    "京口令",
    "领券下单",
    "领券立减",
    "券后价",
    "领券购买",
    "隐藏优惠券",
    "内部优惠券",
    "限量神券",
    "淘礼金",
    "点击链接直接打开",
    "长按复制此段",
    "复制口令打开",
    "点此领券",
    "下单立减",
    "京东线报",
    "淘宝线报",
    "羊毛线报",
    "神倦后",
    "倦后价",
    "领倦下单",
    "领倦立减",
    "优慧倦",
    "优慧券",
)

CARD_ECOMMERCE_NAMES: tuple[str, ...] = (
    "手机淘宝",
    "京东购物",
    "京东特价",
    "京东自营",
    "天猫超市",
    "拼多多",
    "唯品会",
    "苏宁易购",
    "淘宝特价",
    "淘特",
    "京喜",
)

CARD_EXACT_APP_NAMES: frozenset[str] = frozenset({"淘宝", "天猫", "京东"})

_CARD_PROMPT_APP_RE = re.compile(
    r"^\s*\[(?:qq小程序|分享)\]\s*(?:淘宝|京东|天猫)(?:\s|$)",
    re.IGNORECASE,
)

WEAK_PROMO_SIGNALS: tuple[str, ...] = (
    "券后",
    "领券",
    "优惠券",
    "神券",
    "叠券",
    "满减",
    "到手价",
    "到手仅",
    "拍下",
    "包邮",
    "凑单",
    "返利",
    "立减",
    "百亿补贴",
    "京东自营",
    "天猫超市",
    "【淘宝】",
    "【京东】",
    "【天猫】",
    "【拼多多】",
    "限时秒杀",
    "限量抢购",
    "神价",
    "好价",
    "史低",
    "线报",
    "神倦",
    "倦后",
    "领倦",
    "叠倦",
    "捡漏",
    "跳水价",
    "跳🌊价",
    "折合",
    "囤货",
    "立省",
)

_PRICE_DEAL_RE = re.compile(
    r"(?:[￥¥]\s*\d+(?:\.\d{1,2})?"
    r"|\d+(?:\.\d{1,2})?\s*(?:💰|(?<!\w)(?:元|r|块)(?:/[件袋包盒瓶箱支斤]))"
    r"|💰\s*\d+(?:\.\d{1,2})?"
    r"|(?:神?倦后|券后|到手|折合|仅需|低至)\s*\d+(?:\.\d{1,2})?)",
    re.IGNORECASE,
)

_COMPACT_WS_RE = re.compile(r"[\s\ufe0f]+")

_ANY_HTTP_URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)

_KEYWORD_SPLIT_RE = re.compile(r"[\r\n,，;；]+")

_XML_SOURCE_NAME_RE = re.compile(r'<source\b[^>]*\bname="([^"]+)"', re.IGNORECASE)
_XML_BRIEF_RE = re.compile(r'\bbrief="([^"]+)"', re.IGNORECASE)
_XML_TITLE_RE = re.compile(r"<title[^>]*>([^<]+)</title>", re.IGNORECASE)

_CQ_SEG_RE = re.compile(r"\[CQ:([a-zA-Z0-9_-]+)((?:,[^\]]*)?)\]")

_MAX_ONEBOT_DEPTH = 4
_MAX_ONEBOT_NODES = 100
_MAX_JSON_DEPTH = 8
_MAX_JSON_STRINGS = 200
_MAX_CHAT_DEPTH = 4


@dataclass(frozen=True)
class AdMatchResult:
    is_ad: bool
    reason: str = ""


def normalize_ad_keywords(raw: Any) -> list[str]:
    """Normalize custom ad filter keywords from a string or iterable of strings."""
    if raw is None:
        return []
    tokens: list[str] = []
    if isinstance(raw, str):
        tokens.extend(_KEYWORD_SPLIT_RE.split(raw))
    elif isinstance(raw, Iterable) and not isinstance(raw, (bytes, bytearray, Mapping)):
        for entry in raw:
            if entry is None:
                continue
            tokens.extend(_KEYWORD_SPLIT_RE.split(str(entry)))
    else:
        return []

    seen: set[str] = set()
    result: list[str] = []
    for tok in tokens:
        cleaned = tok.strip()
        if not cleaned:
            continue
        key = cleaned.lower()
        if key in seen:
            continue
        seen.add(key)
        result.append(cleaned)
    return result


def _normalize_text(raw: str) -> str:
    if not raw:
        return ""
    return html.unescape(raw).replace("\\/", "/")


def detect_ad(
    texts: Iterable[str],
    *,
    card_texts: Iterable[str] = (),
    card_app_fields: Iterable[str] = (),
    is_forward: bool = False,
    custom_keywords: Iterable[str] = (),
) -> AdMatchResult:
    """Evaluate extracted message text and card metadata for e-commerce ads."""
    norm_parts: list[str] = []
    for t in texts:
        if t:
            cleaned = _normalize_text(str(t))
            if cleaned.strip():
                norm_parts.append(cleaned)
    for t in card_texts:
        if t:
            cleaned = _normalize_text(str(t))
            if cleaned.strip():
                norm_parts.append(cleaned)

    combined = "\n".join(norm_parts)
    combined_lower = combined.lower()
    compact_lower = _COMPACT_WS_RE.sub("", combined_lower)

    norm_app_fields = [
        _normalize_text(str(f)).strip()
        for f in card_app_fields
        if f and _normalize_text(str(f)).strip()
    ]

    keywords = normalize_ad_keywords(custom_keywords)
    if keywords and (combined or norm_app_fields):
        app_lower = "\n".join(norm_app_fields).lower()
        for kw in keywords:
            kw_l = kw.lower()
            if kw_l in combined_lower or (app_lower and kw_l in app_lower):
                return AdMatchResult(True, f"keyword:{kw}")

    if combined:
        domain_match = _AD_DOMAIN_RE.search(combined)
        if domain_match:
            return AdMatchResult(True, f"ad_domain:{domain_match.group(0).lower()}")

        jd_short_match = _JD_SHORT_URL_RE.search(combined)
        if jd_short_match:
            return AdMatchResult(True, f"jd_short_url:{jd_short_match.group(0).lower()}")

        tkl_match = _TAOKOULING_SYMBOL_RE.search(combined)
        if tkl_match:
            return AdMatchResult(True, "taokouling")

        if _TAOBAO_CTX_CODE_RE.search(combined) and any(
            h in combined for h in _TAOBAO_CTX_HINTS
        ):
            return AdMatchResult(True, "taobao_code")

        for phrase in STRONG_AD_PHRASES:
            phrase_l = phrase.lower()
            if phrase_l in combined_lower or phrase_l in compact_lower:
                return AdMatchResult(True, f"phrase:{phrase}")

    for field in norm_app_fields:
        field_lower = field.lower()
        if field_lower in CARD_EXACT_APP_NAMES or _CARD_PROMPT_APP_RE.match(field):
            return AdMatchResult(True, f"card_app:{field[:24]}")
        for name in CARD_ECOMMERCE_NAMES:
            if name.lower() in field_lower:
                return AdMatchResult(True, f"card_app:{name}")

    if combined:
        signal_hits = [
            s
            for s in WEAK_PROMO_SIGNALS
            if (s_l := s.lower()) in combined_lower or s_l in compact_lower
        ]
        has_url = bool(_ANY_HTTP_URL_RE.search(combined))
        has_price_deal = bool(_PRICE_DEAL_RE.search(combined))

        if len(signal_hits) >= 3:
            return AdMatchResult(True, f"promo_combo:{','.join(signal_hits[:3])}")
        if len(signal_hits) >= 2 and (has_url or has_price_deal or is_forward):
            return AdMatchResult(True, f"promo_combo:{','.join(signal_hits[:2])}")
        if is_forward and len(signal_hits) >= 1 and has_url and has_price_deal:
            return AdMatchResult(True, f"forward_promo:{signal_hits[0]}")

    return AdMatchResult(False, "")


def _collect_json_card_strings(
    obj: Any,
    card_texts: list[str],
    *,
    depth: int = 0,
    counter: list[int],
) -> None:
    if depth > _MAX_JSON_DEPTH or counter[0] >= _MAX_JSON_STRINGS:
        return
    if isinstance(obj, str):
        s = obj.strip()
        if s:
            card_texts.append(s)
            counter[0] += 1
        return
    if isinstance(obj, Mapping):
        for v in obj.values():
            if counter[0] >= _MAX_JSON_STRINGS:
                break
            _collect_json_card_strings(v, card_texts, depth=depth + 1, counter=counter)
        return
    if isinstance(obj, list):
        for v in obj:
            if counter[0] >= _MAX_JSON_STRINGS:
                break
            _collect_json_card_strings(v, card_texts, depth=depth + 1, counter=counter)


def _extract_json_card_app_fields(obj: Mapping[str, Any], card_app_fields: list[str]) -> bool:
    is_forward = str(obj.get("app") or "").strip().lower() == "com.tencent.multimsg"
    for key in ("prompt", "title", "tag", "source", "app_name"):
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            card_app_fields.append(val.strip())

    meta = obj.get("meta")
    if isinstance(meta, Mapping):
        detail_1 = meta.get("detail_1")
        if isinstance(detail_1, Mapping):
            val = detail_1.get("title")
            if isinstance(val, str) and val.strip():
                card_app_fields.append(val.strip())
        news = meta.get("news")
        if isinstance(news, Mapping):
            val = news.get("tag")
            if isinstance(val, str) and val.strip():
                card_app_fields.append(val.strip())
        detail = meta.get("detail")
        if isinstance(detail, Mapping):
            val = detail.get("source")
            if isinstance(val, str) and val.strip():
                card_app_fields.append(val.strip())
    return is_forward


def _parse_cq_params(param_str: str) -> dict[str, str]:
    params: dict[str, str] = {}
    if not param_str:
        return params
    for part in param_str.lstrip(",").split(","):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        params[k.strip()] = html.unescape(v)
    return params


def _inspect_json_payload(
    raw_data: Any,
    card_texts: list[str],
    card_app_fields: list[str],
) -> bool:
    is_forward = False
    parsed: Any = None
    if isinstance(raw_data, Mapping):
        parsed = raw_data
    elif isinstance(raw_data, str):
        unescaped = html.unescape(raw_data).strip()
        if not unescaped:
            return False
        try:
            parsed = json.loads(unescaped)
        except (TypeError, ValueError):
            card_texts.append(unescaped)
            return False
    else:
        return False

    counter = [0]
    _collect_json_card_strings(parsed, card_texts, depth=0, counter=counter)
    if isinstance(parsed, Mapping):
        is_forward = _extract_json_card_app_fields(parsed, card_app_fields)
    return is_forward


def _inspect_xml_payload(
    raw_data: Any,
    card_texts: list[str],
    card_app_fields: list[str],
) -> None:
    if not raw_data:
        return
    unescaped = html.unescape(str(raw_data)).strip()
    if not unescaped:
        return
    card_texts.append(unescaped)
    for m in _XML_SOURCE_NAME_RE.finditer(unescaped):
        val = m.group(1).strip()
        if val:
            card_app_fields.append(val)
    for m in _XML_BRIEF_RE.finditer(unescaped):
        val = m.group(1).strip()
        if val:
            card_app_fields.append(val)
    for m in _XML_TITLE_RE.finditer(unescaped):
        val = m.group(1).strip()
        if val:
            card_app_fields.append(val)


def extract_onebot_ad_signals(
    segments: Any,
    *,
    max_depth: int = _MAX_ONEBOT_DEPTH,
    max_nodes: int = _MAX_ONEBOT_NODES,
) -> tuple[list[str], list[str], list[str], bool]:
    """Extract `(plain_texts, card_texts, card_app_fields, is_forward)` from OneBot payloads."""
    plain_texts: list[str] = []
    card_texts: list[str] = []
    card_app_fields: list[str] = []
    is_forward = False
    node_count = [0]

    def _walk_string(raw_str: str, depth: int) -> None:
        if not raw_str:
            return
        last_end = 0
        matched_any = False
        for m in _CQ_SEG_RE.finditer(raw_str):
            matched_any = True
            if m.start() > last_end:
                prefix = raw_str[last_end : m.start()].strip()
                if prefix:
                    plain_texts.append(prefix)
            ctype = m.group(1).lower()
            params = _parse_cq_params(m.group(2))
            _walk_segment(ctype, params, depth)
            last_end = m.end()
        if not matched_any:
            s = raw_str.strip()
            if s:
                plain_texts.append(s)
        elif last_end < len(raw_str):
            suffix = raw_str[last_end:].strip()
            if suffix:
                plain_texts.append(suffix)

    def _walk_segment(stype: str, sdata: Mapping[str, Any], depth: int) -> None:
        nonlocal is_forward
        if stype in ("text", "plain", "markdown"):
            txt = str(sdata.get("text") or sdata.get("content") or "").strip()
            if txt:
                plain_texts.append(txt)
        elif stype == "json":
            raw_json = sdata.get("data")
            if raw_json is None and sdata:
                raw_json = sdata
            if _inspect_json_payload(raw_json, card_texts, card_app_fields):
                is_forward = True
        elif stype == "xml":
            _inspect_xml_payload(sdata.get("data"), card_texts, card_app_fields)
        elif stype == "share":
            for key in ("url", "title", "content"):
                val = str(sdata.get(key) or "").strip()
                if val:
                    card_texts.append(val)
            title = str(sdata.get("title") or "").strip()
            if title:
                card_app_fields.append(title)
        elif stype in ("forward", "node"):
            is_forward = True
            if depth >= max_depth:
                return
            if stype == "node":
                if node_count[0] >= max_nodes:
                    return
                node_count[0] += 1
            sub = sdata.get("content")
            if sub is None:
                sub = sdata.get("messages")
            if sub is None:
                sub = sdata.get("message")
            if sub is None:
                sub = sdata.get("nodes")
            if sub is not None:
                _walk_any(sub, depth + 1)

    def _walk_any(obj: Any, depth: int) -> None:
        nonlocal is_forward
        if obj is None or depth > max_depth:
            return
        if isinstance(obj, str):
            _walk_string(obj, depth)
            return
        if isinstance(obj, Mapping):
            if "type" in obj and ("data" in obj or obj.get("type") in ("text", "plain", "markdown", "json", "xml", "share", "forward", "node")):
                stype = str(obj.get("type") or "").strip().lower()
                # Skip image/gif/video segments so CDN URLs cannot trigger false positives
                if stype in ("image", "gif", "video", "short_video", "record", "face"):
                    return
                sdata = obj.get("data") if isinstance(obj.get("data"), Mapping) else obj
                _walk_segment(stype, sdata, depth)
                return
            if "content" in obj or "message" in obj or "messages" in obj:
                if node_count[0] >= max_nodes:
                    return
                node_count[0] += 1
                inner = obj.get("content")
                if inner is None:
                    inner = obj.get("message")
                if inner is None:
                    inner = obj.get("messages")
                _walk_any(inner, depth + 1)
            return
        if isinstance(obj, list) or isinstance(obj, tuple):
            for entry in obj:
                if node_count[0] >= max_nodes:
                    break
                _walk_any(entry, depth)
            return

        # Support AstrBot Node / Nodes / Plain / Forward objects
        cname = type(obj).__name__.lower()
        if cname == "plain":
            txt = str(getattr(obj, "text", "") or "").strip()
            if txt:
                plain_texts.append(txt)
        elif cname in ("node", "nodes", "forward"):
            is_forward = True
            if depth >= max_depth:
                return
            if cname == "node":
                if node_count[0] >= max_nodes:
                    return
                node_count[0] += 1
            sub = (
                getattr(obj, "content", None)
                or getattr(obj, "nodes", None)
                or getattr(obj, "messages", None)
            )
            if sub is not None:
                _walk_any(sub, depth + 1)
        elif cname == "json":
            raw_json = getattr(obj, "data", None)
            if _inspect_json_payload(raw_json, card_texts, card_app_fields):
                is_forward = True
        elif cname == "xml":
            _inspect_xml_payload(getattr(obj, "data", None), card_texts, card_app_fields)
        elif cname == "share":
            for key in ("url", "title", "content"):
                val = str(getattr(obj, key, "") or "").strip()
                if val:
                    card_texts.append(val)
            title = str(getattr(obj, "title", "") or "").strip()
            if title:
                card_app_fields.append(title)

    _walk_any(segments, 0)
    return plain_texts, card_texts, card_app_fields, is_forward


def detect_ad_in_onebot_segments(
    segments: Any,
    *,
    custom_keywords: Iterable[str] = (),
) -> AdMatchResult:
    """Inspect OneBot segments (including merged forward trees and cards) for ads."""
    plain_texts, card_texts, card_app_fields, is_forward = extract_onebot_ad_signals(segments)
    return detect_ad(
        plain_texts,
        card_texts=card_texts,
        card_app_fields=card_app_fields,
        is_forward=is_forward,
        custom_keywords=custom_keywords,
    )


def is_ad_meme_item(
    item: MemeItem,
    *,
    custom_keywords: Iterable[str] = (),
) -> AdMatchResult:
    """Inspect a parsed MemeItem for ads without examining image/gif CDN URLs."""
    texts: list[str] = []
    is_forward = False

    if item.title.strip():
        texts.append(item.title)
    if item.summary.strip():
        texts.append(item.summary)
    if item.web_url.strip():
        texts.append(item.web_url)

    def _walk_messages(messages: Iterable[Any], depth: int) -> None:
        if depth > _MAX_CHAT_DEPTH:
            return
        for node in messages:
            for part in getattr(node, "content", ()) or ():
                ptype = getattr(part, "type", "")
                if ptype == "text":
                    txt = str(getattr(part, "text", "") or "").strip()
                    if txt:
                        texts.append(txt)
                elif ptype == "forward_quote":
                    title = str(getattr(part, "title", "") or "").strip()
                    if title:
                        texts.append(title)
                    nested = getattr(part, "messages", None)
                    if nested:
                        _walk_messages(nested, depth + 1)

    for block in item.blocks:
        if block.type == "text" and block.text.strip():
            texts.append(block.text)
        elif block.type == "video_link":
            if block.title.strip():
                texts.append(block.title)
            if block.url.strip():
                texts.append(block.url)
            if block.platform.strip():
                texts.append(block.platform)
        elif block.type == "chat_record":
            is_forward = True
            if block.messages:
                _walk_messages(block.messages, 0)

    return detect_ad(
        texts,
        is_forward=is_forward,
        custom_keywords=custom_keywords,
    )
