# 🤖 AstrBot 搬史自动化 — `astrbot_sowing_discord`

<div align="center">

<img src="logo.png" width="180" alt="AstrBot Sowing Discord Logo" />

<br />

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](https://opensource.org/licenses/MIT)
![Version](https://img.shields.io/badge/Version-2.0.4-purple)
![AstrBot](https://img.shields.io/badge/AstrBot-%3E%3D4.28.2-orange)
![Python Version](https://img.shields.io/badge/Python-3.10%2B-blue)
![Adapters](https://img.shields.io/badge/Adapters-OneBot%20%7C%20QQ%E5%AE%98%E6%96%B9Bot%20%7C%20TG%20%7C%20Discord%20%7C%20%E5%BE%AE%E4%BF%A1-27a7d8)
[![Last Commit](https://img.shields.io/github/last-commit/zrnzhk/astrbot_sowing_discord)](https://github.com/zrnzhk/astrbot_sowing_discord/commits/main)

</div>

> **QQ 源群定时自动搬运 + WebUI 搬史控制台 + 源群禁言保护 + 表情包 / 电商广告 / 日常闲聊智能过滤**，同时支持多 Hub 联邦、RSS 订阅与全平台投递。

---

## ✨ 核心功能

1. **QQ 源群实时/历史双保险采集 & 定时搬运**
   - 默认 `local_capture_mode = latest` + `delivery_mode = schedule`：无需贴表情或打标签，自动监听源群最新有效消息并定时拉取群历史（`50` 条窗口）防止漏抓，按设定间隔向目标群投递未发过的内容。
   - 保留传统 `emoji_like` 贴表情达标采集与五态「读空气」冷场破冰模式，可随时切换。
2. **WebUI 搬史控制台（`扩展功能 → 搬史控制台`）**
   - 可视化一键发现并管理源 QQ 群与目标 QQ 群，支持暂停/启用、立即搬一条、手动触发调度与查看最近捕获/投递记录。
   - 所有定时间隔、免打扰时段与过滤规则保存后**立即热生效**，无需重启 AstrBot。
3. **源群绝对禁言保护（只采集不发言）**
   - 默认开启 `source_group_silent`：在所有配置的源 QQ 群内彻底禁止机器人发言（同时拦截本插件回复、定时投递、其他插件及 AstrBot AI 对话），并阻止将源群误设为目标群。
4. **三重内容净化过滤（保段子、保图文、去垃圾）**
   - **QQ 表情包过滤**（`local_skip_stickers`）：自动跳过收藏表情包、动画表情（`sub_type != 0`）、贴纸、斗图与商城表情。
   - **电商广告屏蔽**（`local_filter_ads`）：拦截淘宝/天猫/京东/拼多多链接与短链（含 `tb.cn`、`u.jd.com`、`3.cn`）、淘口令/京口令、电商小程序/XML 分享卡片及含推广特征的合并转发（支持自定义屏蔽词/域名）。
   - **两段式日常闲聊过滤**（`local_filter_daily_chat`）：
     - **第一段本地规则**：0 延迟跳过纯文字引用回复、`@` 提及、短句（默认不足 `20` 个有效字）、重复刷屏及元群务/求图闲聊；
     - **第二段 AstrBot LLM 判定**：复用 AstrBot 已配置 LLM 识别长句日常闲聊并自动屏蔽，仅放行独立完整的搞笑段子/小作文；
     - **图文同发完整保留**：发图或合并转发时附带的文字配文不受限制，与图片一同保留投递；图裂失败时不漏出孤立配文。
5. **QQ NT 图片缓存 & 原生合并转发**
   - 通过 OneBot `get_image` 与本地 LRU `MediaCache` 预缓存容易过期的 `multimedia.nt.qq.com.cn` 图片，保障延迟搬运稳定性。
   - OneBot v11 端默认开启原生合并转发（`qq_native_forward: true`），支持最多 3 层嵌套转发自动脱敏，失败无缝回退图文切片。
6. **全平台适配 & 可选联邦源**
   - 支持 **OneBot v11 (`aiocqhttp`)**、**QQ 官方机器人（`qq_official` / `qq_official_webhook`）**、**Telegram**、**Discord**、**微信 (`weixin_oc`)**、**企业微信**、**飞书**、**KOOK**、**Satori**。
   - 可选接入公益 Hub、自定义联邦 Hub 与通用 RSS / Atom / RSSHub 图文源。

---

## 🛠️ 安装指南（要求 AstrBot `>= 4.28.2`）

1. 在 AstrBot WebUI **插件 → 安装插件 → 从链接安装** 中填入仓库地址：
   ```text
   https://github.com/zrnzhk/astrbot_sowing_discord
   ```
2. 打开 **扩展功能 → 搬史控制台**，刷新 QQ 群列表后添加源 QQ 群与目标 QQ 群，保存定时与过滤规则即可使用。

---

## 🎮 指令速查表

| 指令 | 别名 | 权限 | 说明 |
| :--- | :--- | :---: | :--- |
| `/来坨史 [标签]` | `/搬史` | 全员 | 手动拉取一条本群未发过的内容 |
| `/投稿 [#标签...] [标题]` | — | 全员 | 引用群消息或附带图文脱敏投稿至已启用的 Hub |
| `/烂史 [原因]` | — | 全员 | 引用 Bot 发出的消息点踩或匿名举报 |
| `/史库 状态` | — | 全员 | 查看调度/采集状态、广告与闲聊过滤开关、缓存余量与读空气状态 |
| `/史库 <开关\|订阅\|屏蔽\|分级\|读空气>` | — | 群管 / Bot 管理员 | 按群热修改开关、屏蔽标签、NSFW 上限（`0/1/2`）、冷却时间与免打扰时段 |

---

## 📦 仓库与反馈

- 项目主页：[https://github.com/zrnzhk/astrbot_sowing_discord](https://github.com/zrnzhk/astrbot_sowing_discord)
- 问题反馈：[GitHub Issues](https://github.com/zrnzhk/astrbot_sowing_discord/issues)
