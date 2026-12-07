"""Full-capability multi-platform social & commerce data toolbox (`social-fetch`).

Subcommands:
- `status`   : Zero-cost connector & credential readiness with reference CNY unit prices.
- `guide`    : Built-in calling guide & budget guardrails for humans and agents.
- `catalog`  : Offline searchable endpoint & official price catalog across vendors.
- `search`   : Multi-platform keyword discovery with sort/days/page/detail/dry-run/budget controls.
- `item`     : Deep-read a specific post/video/article URL or ID (+ optional comments).
- `account`  : Inspect a brand official account / KOL profile + recent posts (or `--find` by name).
- `raw`      : Authenticated passthrough to any endpoint of JustOneAPI / TikHub / Rnote / JZL.

By default, ZERO DMXAPI calls are made (`web_search` and `--synthesize` are strictly opt-in).
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
from pathlib import Path
import re
import secrets
import sys
from typing import Any
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

from ._usage_log import record_social_usage
from .adhoc import (
    _slugify,
    list_connectors_status,
    render_evidence_markdown,
    run_adhoc,
)
from .connectors import _load_justone_token
from .connectors_ext import (
    _extract_list,
    _fmt_epoch,
    _justone_call,
    _strip_tags,
    load_vendor_key,
)
from .models import ConnectorStatus, TextFact, now_cst_iso

TZ = ZoneInfo("Asia/Shanghai")

# Compact offline catalog of verified vendor endpoints & reference unit prices (CNY).
ENDPOINT_CATALOG: list[dict[str, Any]] = [
    # --- JustOneAPI: Xiaohongshu ---
    {"vendor": "justone", "platform": "xhs", "action": "search", "path": "/api/xiaohongshu/search-note/v2", "method": "GET", "price_cny": 0.15, "params": "keyword,page,sort,noteType,noteTime", "note": "笔记搜索 v2（首屏摘要 ≤60 字，需 detail 拉全文）"},
    {"vendor": "justone", "platform": "xhs", "action": "search", "path": "/api/xiaohongshu/search-note/v4", "method": "GET", "price_cny": 0.20, "params": "keyword,page,sortType,noteType,timeFilter", "note": "笔记搜索 v4（精确时间窗 ONE_DAY/ONE_WEEK/HALF_YEAR）"},
    {"vendor": "justone", "platform": "xhs", "action": "volume", "path": "/api/search/v1", "method": "GET", "price_cny": 0.20, "params": "keyword,source=XIAOHONGSHU,start,end", "note": "全量时间窗声量统计 totalNumber"},
    {"vendor": "justone", "platform": "xhs", "action": "item", "path": "/api/xiaohongshu/get-note-detail/v1", "method": "GET", "price_cny": 0.15, "params": "noteId", "note": "笔记全文与媒体详情"},
    {"vendor": "justone", "platform": "xhs", "action": "comments", "path": "/api/xiaohongshu/get-note-comment/v2", "method": "GET", "price_cny": 0.15, "params": "noteId,sort,lastCursor", "note": "笔记一级评论（sort: latest/normal/like_count）"},
    {"vendor": "justone", "platform": "xhs", "action": "comments", "path": "/api/xiaohongshu/get-note-sub-comment/v2", "method": "GET", "price_cny": 0.15, "params": "noteId,commentId,cursor", "note": "笔记二级评论"},
    {"vendor": "justone", "platform": "xhs", "action": "account", "path": "/api/xiaohongshu/search-user/v2", "method": "GET", "price_cny": 0.15, "params": "keyword,page", "note": "搜索博主/官号获取 userId"},
    {"vendor": "justone", "platform": "xhs", "action": "account", "path": "/api/xiaohongshu/get-user/v3", "method": "GET", "price_cny": 0.15, "params": "userId", "note": "博主主页基础资料与粉丝数"},
    {"vendor": "justone", "platform": "xhs", "action": "account", "path": "/api/xiaohongshu/get-user-note-list/v4", "method": "GET", "price_cny": 0.15, "params": "userId,lastCursor", "note": "博主公开发布笔记列表"},
    {"vendor": "justone", "platform": "xhs", "action": "hot", "path": "/api/xiaohongshu/hot-search/v1", "method": "GET", "price_cny": 0.15, "params": "", "note": "小红书热搜榜"},
    {"vendor": "justone", "platform": "xhs_pgy", "action": "kol", "path": "/api/xiaohongshu-pgy/api/solar/kol/dataV3/dataSummary/v1", "method": "GET", "price_cny": 0.15, "params": "userId,business,dateType", "note": "蒲公英达人核心数据汇总"},
    {"vendor": "justone", "platform": "xhs_pgy", "action": "kol", "path": "/api/xiaohongshu-pgy/api/solar/kol/data/userId/fans_profile/v1", "method": "GET", "price_cny": 0.15, "params": "userId", "note": "蒲公英达人粉丝画像"},
    # --- JustOneAPI: Douyin & Xingtu ---
    {"vendor": "justone", "platform": "douyin", "action": "search", "path": "/api/douyin/search-video/v4", "method": "GET", "price_cny": 0.10, "params": "keyword,page,sortType,publishTime,duration", "note": "抖音视频搜索"},
    {"vendor": "justone", "platform": "douyin", "action": "item", "path": "/api/douyin/get-video-detail/v2", "method": "GET", "price_cny": 0.10, "params": "videoId", "note": "抖音单条视频详情"},
    {"vendor": "justone", "platform": "douyin", "action": "comments", "path": "/api/douyin/get-video-comment/v1", "method": "GET", "price_cny": 0.10, "params": "awemeId,cursor", "note": "抖音视频一级评论"},
    {"vendor": "justone", "platform": "douyin", "action": "account", "path": "/api/douyin/search-user/v2", "method": "GET", "price_cny": 0.10, "params": "keyword,page", "note": "抖音账号搜索"},
    {"vendor": "justone", "platform": "douyin", "action": "account", "path": "/api/douyin/get-user-detail/v3", "method": "GET", "price_cny": 0.10, "params": "secUid", "note": "抖音账号详情"},
    {"vendor": "justone", "platform": "douyin", "action": "account", "path": "/api/douyin/get-user-video-list/v3", "method": "GET", "price_cny": 0.10, "params": "secUid,maxCursor", "note": "抖音账号近期作品列表"},
    {"vendor": "justone", "platform": "douyin", "action": "hot", "path": "/api/douyin/hot-search/v1", "method": "GET", "price_cny": 0.20, "params": "", "note": "抖音热搜榜"},
    {"vendor": "justone", "platform": "douyin_ec", "action": "commerce", "path": "/api/douyin-ec/search-item-list/v1", "method": "GET", "price_cny": 0.20, "params": "keyword,page", "note": "抖音电商商品检索"},
    {"vendor": "justone", "platform": "douyin_xingtu", "action": "kol", "path": "/api/douyin-xingtu/gw/api/data_sp/author_audience_distribution/v1", "method": "GET", "price_cny": 0.15, "params": "oAuthorId", "note": "抖音星图达人受众画像"},
    # --- JustOneAPI: WeChat & Channels ---
    {"vendor": "justone", "platform": "wechat", "action": "search", "path": "/api/weixin/search-article/v1", "method": "POST_FORM", "price_cny": 0.80, "params": "keyword,page", "note": "公众号搜索（较贵 ¥0.80；省预算优先用 jzl）"},
    {"vendor": "justone", "platform": "wechat", "action": "item", "path": "/api/weixin/get-article-detail/v1", "method": "GET", "price_cny": 0.15, "params": "url", "note": "公众号文章正文详情"},
    {"vendor": "justone", "platform": "wechat", "action": "item", "path": "/api/weixin/get-article-metrics/v1", "method": "GET", "price_cny": 0.15, "params": "url", "note": "公众号文章阅读/点赞/在看指标"},
    {"vendor": "justone", "platform": "wechat", "action": "account", "path": "/api/weixin/search-account/v1", "method": "GET", "price_cny": 0.40, "params": "keyword", "note": "搜索公众号获取 biz"},
    {"vendor": "justone", "platform": "wechat", "action": "account", "path": "/api/weixin/get-account-history-articles/v1", "method": "GET", "price_cny": 0.30, "params": "biz,offset", "note": "公众号历史文章列表"},
    {"vendor": "justone", "platform": "weixin_channels", "action": "search", "path": "/api/weixin-channels/search-video/v1", "method": "GET", "price_cny": 0.80, "params": "keyword", "note": "微信视频号视频搜索"},
    # --- JustOneAPI: Bilibili / Weibo / Zhihu / Kuaishou ---
    {"vendor": "justone", "platform": "bili", "action": "search", "path": "/api/bilibili/search-video/v2", "method": "GET", "price_cny": 0.10, "params": "keyword,page,order", "note": "B站视频搜索"},
    {"vendor": "justone", "platform": "bili", "action": "item", "path": "/api/bilibili/get-video-detail/v2", "method": "GET", "price_cny": 0.10, "params": "bvid", "note": "B站视频详情"},
    {"vendor": "justone", "platform": "bili", "action": "comments", "path": "/api/bilibili/get-video-comment/v2", "method": "GET", "price_cny": 0.10, "params": "oid,page", "note": "B站视频评论"},
    {"vendor": "justone", "platform": "bili", "action": "account", "path": "/api/bilibili/get-user-detail/v2", "method": "GET", "price_cny": 0.10, "params": "mid", "note": "B站 UP 主资料"},
    {"vendor": "justone", "platform": "bili", "action": "account", "path": "/api/bilibili/get-user-video-list/v2", "method": "GET", "price_cny": 0.10, "params": "mid,page", "note": "B站 UP 主投稿列表"},
    {"vendor": "justone", "platform": "weibo", "action": "search", "path": "/api/weibo/search-all/v2", "method": "GET", "price_cny": 0.10, "params": "q,page,startDate,startHour,endDate,endHour", "note": "微博综合检索"},
    {"vendor": "justone", "platform": "weibo", "action": "item", "path": "/api/weibo/get-weibo-detail/v1", "method": "GET", "price_cny": 0.10, "params": "id", "note": "单条微博详情"},
    {"vendor": "justone", "platform": "weibo", "action": "comments", "path": "/api/weibo/get-post-comments/v1", "method": "GET", "price_cny": 0.10, "params": "id,maxId", "note": "微博评论"},
    {"vendor": "justone", "platform": "weibo", "action": "account", "path": "/api/weibo/get-user-detail/v3", "method": "GET", "price_cny": 0.10, "params": "uid", "note": "微博账号资料"},
    {"vendor": "justone", "platform": "weibo", "action": "account", "path": "/api/weibo/get-user-post/v1", "method": "GET", "price_cny": 0.10, "params": "uid,page", "note": "微博账号近期博文"},
    {"vendor": "justone", "platform": "weibo", "action": "hot", "path": "/api/weibo/hot-search/v1", "method": "GET", "price_cny": 0.10, "params": "", "note": "微博热搜榜"},
    {"vendor": "justone", "platform": "zhihu", "action": "search", "path": "/api/zhihu/search/v1", "method": "GET", "price_cny": 0.20, "params": "keyword,offset,limit", "note": "知乎综合搜索"},
    {"vendor": "justone", "platform": "zhihu", "action": "item", "path": "/api/zhihu/get-answer-list/v1", "method": "GET", "price_cny": 0.10, "params": "questionId,offset,limit", "note": "知乎问题回答列表"},
    {"vendor": "justone", "platform": "kuaishou", "action": "search", "path": "/api/kuaishou/search-video/v2", "method": "GET", "price_cny": 0.10, "params": "keyword,page", "note": "快手视频搜索"},
    # --- JustOneAPI: Commerce ---
    {"vendor": "justone", "platform": "jd", "action": "search", "path": "/api/jd/search-item-list/v1", "method": "GET", "price_cny": 0.15, "params": "keyword,page", "note": "京东商品搜索"},
    {"vendor": "justone", "platform": "jd", "action": "item", "path": "/api/jd/get-item-detail/v1", "method": "GET", "price_cny": 0.20, "params": "skuId", "note": "京东商品详情"},
    {"vendor": "justone", "platform": "jd", "action": "comments", "path": "/api/jd/get-item-comments/v1", "method": "GET", "price_cny": 0.20, "params": "skuId,page", "note": "京东商品评价"},
    {"vendor": "justone", "platform": "taobao", "action": "search", "path": "/api/taobao/search-item-list/v1", "method": "GET", "price_cny": 0.15, "params": "keyword,page,sort", "note": "淘宝商品搜索"},
    {"vendor": "justone", "platform": "taobao", "action": "item", "path": "/api/taobao/get-item-detail/v5", "method": "GET", "price_cny": 0.15, "params": "itemId", "note": "淘宝商品详情"},
    {"vendor": "justone", "platform": "taobao", "action": "comments", "path": "/api/taobao/get-item-comment/v3", "method": "GET", "price_cny": 0.20, "params": "itemId,page", "note": "淘宝商品评价"},
    {"vendor": "justone", "platform": "amazon", "action": "search", "path": "/api/amazon/search-products/v1", "method": "GET", "price_cny": 0.10, "params": "keyword,country", "note": "Amazon 商品检索"},
    {"vendor": "justone", "platform": "shopee", "action": "search", "path": "/api/shopee/search-item-list/v1", "method": "GET", "price_cny": 0.20, "params": "keyword,country", "note": "Shopee 商品检索"},
    # --- JustOneAPI: Overseas Social ---
    {"vendor": "justone", "platform": "tiktok", "action": "search", "path": "/api/tiktok/search-post/v1", "method": "GET", "price_cny": 0.10, "params": "keyword,page", "note": "TikTok 视频搜索"},
    {"vendor": "justone", "platform": "tiktok", "action": "item", "path": "/api/tiktok/get-post-detail/v1", "method": "GET", "price_cny": 0.10, "params": "awemeId", "note": "TikTok 单条视频详情"},
    {"vendor": "justone", "platform": "tiktok", "action": "comments", "path": "/api/tiktok/get-post-comment/v1", "method": "GET", "price_cny": 0.10, "params": "awemeId,cursor", "note": "TikTok 视频评论"},
    {"vendor": "justone", "platform": "tiktok", "action": "account", "path": "/api/tiktok/get-user-detail/v1", "method": "GET", "price_cny": 0.10, "params": "uniqueId", "note": "TikTok 账号资料"},
    {"vendor": "justone", "platform": "tiktok", "action": "account", "path": "/api/tiktok/get-user-post/v1", "method": "GET", "price_cny": 0.10, "params": "secUid,cursor", "note": "TikTok 账号作品"},
    {"vendor": "justone", "platform": "youtube", "action": "search", "path": "/api/youtube/search/v1", "method": "GET", "price_cny": 0.10, "params": "q", "note": "YouTube 搜索"},
    {"vendor": "justone", "platform": "youtube", "action": "item", "path": "/api/youtube/get-video-detail/v1", "method": "GET", "price_cny": 0.10, "params": "videoId", "note": "YouTube 视频详情"},
    {"vendor": "justone", "platform": "youtube", "action": "comments", "path": "/api/youtube/get-video-comment/v1", "method": "GET", "price_cny": 0.10, "params": "videoId", "note": "YouTube 评论"},
    {"vendor": "justone", "platform": "youtube", "action": "account", "path": "/api/youtube/get-channel-videos/v1", "method": "GET", "price_cny": 0.10, "params": "channelId", "note": "YouTube 频道视频"},
    {"vendor": "justone", "platform": "instagram", "action": "search", "path": "/api/instagram/general-search/v1", "method": "GET", "price_cny": 0.10, "params": "query", "note": "Instagram 综合检索"},
    {"vendor": "justone", "platform": "instagram", "action": "item", "path": "/api/instagram/get-post-detail/v1", "method": "GET", "price_cny": 0.10, "params": "code", "note": "Instagram 帖子详情"},
    {"vendor": "justone", "platform": "instagram", "action": "account", "path": "/api/instagram/get-user-detail/v1", "method": "GET", "price_cny": 0.10, "params": "username", "note": "Instagram 账号资料"},
    {"vendor": "justone", "platform": "instagram", "action": "account", "path": "/api/instagram/get-user-posts/v1", "method": "GET", "price_cny": 0.10, "params": "userId", "note": "Instagram 账号贴文"},
    {"vendor": "justone", "platform": "reddit", "action": "search", "path": "/api/reddit/search/v1", "method": "GET", "price_cny": 0.10, "params": "query", "note": "Reddit 搜索"},
    {"vendor": "justone", "platform": "reddit", "action": "item", "path": "/api/reddit/get-post-detail/v1", "method": "GET", "price_cny": 0.10, "params": "url", "note": "Reddit 帖子详情"},
    {"vendor": "justone", "platform": "reddit", "action": "comments", "path": "/api/reddit/get-post-comments/v1", "method": "GET", "price_cny": 0.10, "params": "url", "note": "Reddit 帖子评论"},
    {"vendor": "justone", "platform": "twitter", "action": "search", "path": "/api/twitter/search/v1", "method": "GET", "price_cny": 0.10, "params": "query", "note": "X/Twitter 搜索"},
    {"vendor": "justone", "platform": "twitter", "action": "item", "path": "/api/twitter/get-post-detail/v1", "method": "GET", "price_cny": 0.10, "params": "tweetId", "note": "X/Twitter 单条推文"},
    {"vendor": "justone", "platform": "twitter", "action": "account", "path": "/api/twitter/get-user-detail/v1", "method": "GET", "price_cny": 0.10, "params": "username", "note": "X/Twitter 用户资料"},
    {"vendor": "justone", "platform": "twitter", "action": "account", "path": "/api/twitter/get-user-posts/v1", "method": "GET", "price_cny": 0.10, "params": "userId", "note": "X/Twitter 用户近期推文"},
    {"vendor": "justone", "platform": "linkedin", "action": "account", "path": "/api/linkedin/get-user-detail/v1", "method": "GET", "price_cny": 0.20, "params": "username", "note": "LinkedIn 人物资料"},
    {"vendor": "justone", "platform": "linkedin", "action": "account", "path": "/api/linkedin/get-user-posts/v1", "method": "GET", "price_cny": 0.20, "params": "username", "note": "LinkedIn 近期动态"},
    # --- Rnote (XHS specialist, $0.01/2xx call ~ ¥0.072) ---
    {"vendor": "rnote", "platform": "xhs", "action": "search", "path": "/api/v2/crawler/search/notes", "method": "GET", "price_cny": 0.072, "params": "keyword,page", "note": "Rnote 小红书搜索（仅 2xx 计费）"},
    {"vendor": "rnote", "platform": "xhs", "action": "item", "path": "/api/v2/crawler/note/image", "method": "GET", "price_cny": 0.072, "params": "note_id", "note": "Rnote 小红书图文笔记详情"},
    {"vendor": "rnote", "platform": "xhs", "action": "item", "path": "/api/v2/crawler/note/video", "method": "GET", "price_cny": 0.072, "params": "note_id", "note": "Rnote 小红书视频笔记详情"},
    {"vendor": "rnote", "platform": "xhs", "action": "comments", "path": "/api/v2/crawler/note/comments", "method": "GET", "price_cny": 0.072, "params": "note_id,sort_strategy,cursor", "note": "Rnote 小红书一级评论"},
    {"vendor": "rnote", "platform": "xhs", "action": "comments", "path": "/api/v2/crawler/note/sub_comments", "method": "GET", "price_cny": 0.072, "params": "note_id,comment_id,cursor", "note": "Rnote 小红书楼中楼子评论"},
    # --- TikHub (multi-platform, ~$0.001-$0.01/call) ---
    {"vendor": "tikhub", "platform": "xhs", "action": "search", "path": "/api/v1/xiaohongshu/app_v2/search_notes", "method": "GET", "price_cny": 0.07, "params": "keyword,page", "note": "TikHub 小红书搜索"},
    {"vendor": "tikhub", "platform": "douyin", "action": "search", "path": "/api/v1/douyin/search/fetch_general_search_v1", "method": "POST", "price_cny": 0.07, "params": "keyword,offset,count", "note": "TikHub 抖音综合搜索"},
    {"vendor": "tikhub", "platform": "douyin", "action": "account", "path": "/api/v1/douyin/app/v3/fetch_user_post_videos", "method": "GET", "price_cny": 0.07, "params": "sec_user_id,max_cursor,count", "note": "TikHub 抖音用户作品列表"},
    {"vendor": "tikhub", "platform": "tiktok", "action": "item", "path": "/api/v1/tiktok/app/v3/fetch_one_video", "method": "GET", "price_cny": 0.07, "params": "aweme_id", "note": "TikHub TikTok 单条视频"},
    {"vendor": "tikhub", "platform": "instagram", "action": "account", "path": "/api/v1/instagram/web_app/fetch_user_info_by_username", "method": "GET", "price_cny": 0.07, "params": "username", "note": "TikHub Instagram 用户信息"},
    {"vendor": "tikhub", "platform": "bili", "action": "item", "path": "/api/v1/bilibili/web/fetch_one_video_v3", "method": "GET", "price_cny": 0.07, "params": "bv_id", "note": "TikHub B站单条视频"},
    # --- JZL / 大家啦·极致了 (WeChat specialist, ~¥0.02/call) ---
    {"vendor": "jzl", "platform": "wechat", "action": "search", "path": "/fbmain/monitor/v3/kw_search", "method": "POST", "price_cny": 0.02, "params": "kw,period,sort_type,mode,page", "note": "极致了公众号关键词检索（含阅读/点赞/在看，极便宜）"},
    {"vendor": "jzl", "platform": "wechat", "action": "account", "path": "/fbmain/monitor/v3/post_history", "method": "POST", "price_cny": 0.05, "params": "name/biz/url,page", "note": "极致了指定公众号历史文章"},
    {"vendor": "jzl", "platform": "wechat", "action": "item", "path": "/fbmain/monitor/v3/read_zan", "method": "POST", "price_cny": 0.05, "params": "url", "note": "极致了单篇公众号阅读/点赞/在看"},
    {"vendor": "jzl", "platform": "wechat", "action": "item", "path": "/fbmain/monitor/v3/read_zan_pro", "method": "POST", "price_cny": 0.08, "params": "url", "note": "极致了单篇公众号 Pro 互动（含转发/收藏/评论数）"},
]

CATALOG_PRICE_MAP: dict[tuple[str, str], float] = {
    (row["vendor"], row["path"]): float(row["price_cny"]) for row in ENDPOINT_CATALOG
}


def build_agent_guide() -> str:
    """Return a concise, decision-oriented guide for humans and agents calling `social-fetch`."""
    return """# social-fetch 调用指引（多平台社媒 / 电商数据工具箱）

## 1. 预算与触发铁律
- **会消耗真实 API 余额**：仅在用户明确指定使用 `social-fetch` 或明确授权调用付费社媒/电商数据时执行。
- **默认零 DMXAPI**：默认不调 `web_search` 与 `--synthesize`；只有显式传 `--with-web` / `-p web` / `--synthesize` 才会消耗 DMXAPI。
- **先估算再花钱**：批量或多平台采集前，先跑 `--dry-run` 查看预估上限费用；必要时加 `--max-budget <CNY>` 硬止损。
- **严禁对外泄露运维字段**：对外分析或客户交付只引用 `evidence.md` / `facts.json`；`run_log.json` 中的费用与接口错误仅供内部排障。

## 2. 选源与省钱优先级
| 场景 | 优先平台参数 | 参考单价 | 说明 |
|---|---|---|---|
| 公众号关键词搜索 | `-p jzl`（优先）vs `-p wechat` | ¥0.02 vs ¥0.80 | 差 40 倍！常规搜公众号优先用 `jzl`（含阅读/点赞/在看），仅补充时用 `wechat` |
| 小红书搜索 + 声量 + 正文评论 | `-p xhs` | 搜 ¥0.15 / 声量 ¥0.20 / 详情 ¥0.15 / 评论 ¥0.15 | 省预算可加 `--no-detail --skip-volume` 只拉首屏样本；主源失败自动回退 `rnote`/`tikhub` |
| 小红书轻量备源 | `-p rnote` 或 `-p tikhub` | ~¥0.07/次 | 只看标题/摘要列表时比 JustOne 便宜 |
| 抖音 / B站 / 微博 / 海外社媒 | `-p douyin,bili,weibo,tiktok,youtube,reddit,twitter,instagram` | ¥0.10/次 | 性价比高；支持 `--sort latest/popular`、`--days 7/30`、`--page 2` |
| 京东 / 淘宝单平台供给 | `-p jd` 或 `-p taobao` 或 `-p commerce` | ¥0.15/平台/词 | 已支持单独只查 `jd` 或只查 `taobao` |
| 知乎问答 | `-p zhihu` | ¥0.20/次 | 深度口碑与长文讨论 |
| 任意高级端点（蒲公英/星图/视频号/Amazon/Shopee/TikHub 全量） | `social-fetch catalog` + `social-fetch raw` | 见 catalog | 覆盖 4 家 vendor 100% 端点 |

## 3. 常用命令速查
```bash
# 0 费用：检查凭据状态与参考单价 / 查看所有已验证端点与价格
social-fetch status
social-fetch catalog --platform xhs
social-fetch catalog --vendor jzl

# 1. 多平台关键词检索（建议先加 --dry-run 看费用）
social-fetch search "品牌名" -k "关键词1,关键词2" -p xhs,douyin,jzl --days 30 --dry-run
social-fetch search "品牌名" -k "关键词1,关键词2" -p xhs,douyin,jzl --days 30 --max-budget 2.0 -o ./tmp-evidence

# 2. 指定链接 / ID 深读全文 + 评论（自动识别平台）
social-fetch item "https://www.xiaohongshu.com/explore/<note_id>" --dry-run
social-fetch item "https://www.xiaohongshu.com/explore/<note_id>" -o ./tmp-item
social-fetch item "https://mp.weixin.qq.com/s/<id>" --vendor jzl

# 3. 指定品牌官号 / 达人主页 + 近期作品（不确定 ID 时先 --find）
social-fetch account "品牌名" -p xhs --find
social-fetch account "<user_id>" -p xhs -o ./tmp-account
social-fetch account "公众号名" -p jzl

# 4. 任意 vendor 端点直调（如蒲公英、星图、抖音电商、微博热搜、TikHub 全量接口）
social-fetch raw justone /api/weibo/hot-search/v1 --dry-run
social-fetch raw justone /api/xiaohongshu/hot-search/v1 -o ./tmp-hot
```

## 4. 产物读取规范
- `evidence.md`：最适合 Agent 直接阅读引用的干净证据包（含 `[F001]` 编号、原链接、互动指标、精选评论、统计表）。
- `facts.json`：完整结构化 JSON，适合做聚合计数或二次筛选。
- `raw.json`：`raw` 子命令的原始接口响应。
- `run_log.json`：各接口调用状态、次数、估算费用与错误信息（仅内部核对，不进入对外文本）。
""".strip() + "\n"


def detect_item_target(target: str, explicit_platform: str | None = None) -> tuple[str, str]:
    """Infer `(platform, identifier_or_url)` from a URL or raw ID."""
    raw = target.strip()
    plat = (explicit_platform or "").strip().lower()
    alias_map = {
        "xiaohongshu": "xhs",
        "dy": "douyin",
        "wx": "wechat",
        "bilibili": "bili",
        "wb": "weibo",
        "tt": "tiktok",
        "yt": "youtube",
        "x": "twitter",
        "ig": "instagram",
    }
    plat = alias_map.get(plat, plat)

    if not plat:
        low = raw.lower()
        if "xiaohongshu.com" in low or "xhslink.com" in low:
            plat = "xhs"
        elif "douyin.com" in low:
            plat = "douyin"
        elif "bilibili.com" in low or "b23.tv" in low or re.fullmatch(r"BV[0-9A-Za-z]+", raw):
            plat = "bili"
        elif "mp.weixin.qq.com" in low:
            plat = "wechat"
        elif "weibo.com" in low or "weibo.cn" in low:
            plat = "weibo"
        elif "tiktok.com" in low:
            plat = "tiktok"
        elif "youtube.com" in low or "youtu.be" in low:
            plat = "youtube"
        elif "reddit.com" in low:
            plat = "reddit"
        elif "twitter.com" in low or "x.com" in low:
            plat = "twitter"
        elif "instagram.com" in low:
            plat = "instagram"
        else:
            raise ValueError("无法从输入自动识别平台，请显式传入 -p (如 xhs/douyin/bili/wechat/weibo/tiktok/youtube/reddit/twitter)")

    ident = raw
    if plat == "xhs":
        m = re.search(r"/(?:explore|discovery/item)/([0-9a-fA-F]{16,32})", raw)
        if m:
            ident = m.group(1)
    elif plat == "douyin":
        m = re.search(r"/video/(\d+)", raw)
        if m:
            ident = m.group(1)
    elif plat == "bili":
        m = re.search(r"(BV[0-9A-Za-z]+)", raw)
        if m:
            ident = m.group(1)
    elif plat == "weibo":
        m = re.search(r"(?:detail|status)/([0-9A-Za-z]+)", raw) or re.search(r"weibo\.com/\d+/([0-9A-Za-z]+)", raw)
        if m:
            ident = m.group(1)
    elif plat == "tiktok":
        m = re.search(r"/video/(\d+)", raw)
        if m:
            ident = m.group(1)
    elif plat == "youtube":
        parsed = urllib.parse.urlsplit(raw)
        qs = urllib.parse.parse_qs(parsed.query)
        if "v" in qs and qs["v"]:
            ident = qs["v"][0]
        elif "youtu.be" in parsed.netloc:
            ident = parsed.path.strip("/").split("/")[0]
    elif plat == "twitter":
        m = re.search(r"/status/(\d+)", raw)
        if m:
            ident = m.group(1)
    elif plat == "instagram":
        m = re.search(r"/(?:p|reel)/([0-9A-Za-z_-]+)", raw)
        if m:
            ident = m.group(1)

    return plat, ident


def call_vendor_raw(
    vendor: str,
    endpoint_path: str,
    *,
    method: str = "GET",
    params: dict[str, Any] | None = None,
    json_body: dict[str, Any] | None = None,
    timeout: int = 30,
) -> tuple[Any, float]:
    """Execute an authenticated request against justone / tikhub / rnote / jzl without exposing secrets."""
    v = vendor.strip().lower()
    path = endpoint_path.strip()
    if not path.startswith("/"):
        path = "/" + path
    m = method.strip().upper()
    p = dict(params or {})
    est_cost = CATALOG_PRICE_MAP.get((v, path), 0.10)

    if v == "justone":
        token = _load_justone_token()
        if not token:
            raise RuntimeError("JUSTONEAPI_TOKEN 未配置")
        req_params = dict(p)
        if json_body:
            req_params.update(json_body)
        code, data, msg = _justone_call(path, req_params, token, method=m, timeout=timeout)
        billed = est_cost if code == 0 else 0.0
        record_social_usage(
            vendor="justone",
            calls=1,
            est_cost_cny=billed,
            endpoint=path,
            source="social_fetch_raw",
            ok=(code == 0),
            low_balance_signal=(code in (601, 602)),
            error_code="" if code == 0 else f"code={code}",
        )
        return {"code": code, "message": msg, "data": data}, billed

    if v == "rnote":
        key = load_vendor_key("RNOTE_API_KEY")
        if not key:
            raise RuntimeError("RNOTE_API_KEY 未配置")
        base = "https://rnote.dev"
        url = f"{base}{path}"
        if p:
            url = f"{url}?{urllib.parse.urlencode(p)}"
        body_bytes = json.dumps(json_body, ensure_ascii=False).encode("utf-8") if json_body is not None else None
        headers = {"X-API-Key": key, "User-Agent": "InsightBot-SocialFetch/0.2"}
        if body_bytes is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=body_bytes, headers=headers, method=("POST" if body_bytes is not None and m == "GET" else m))
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            out = json.loads(resp.read().decode("utf-8"))
        billed = CATALOG_PRICE_MAP.get((v, path), 0.072)
        record_social_usage(
            vendor="rnote",
            calls=1,
            est_cost_cny=billed,
            endpoint=path,
            source="social_fetch_raw",
            ok=True,
        )
        return out, billed

    if v == "tikhub":
        key = load_vendor_key("TIKHUB_API_KEY")
        if not key:
            raise RuntimeError("TIKHUB_API_KEY 未配置")
        base = "https://api.tikhub.io"
        url = f"{base}{path}"
        headers = {"Authorization": f"Bearer {key}", "User-Agent": "curl/8.7.1", "Accept": "application/json"}
        if m == "POST" or json_body is not None:
            payload = dict(p)
            if json_body:
                payload.update(json_body)
            headers["Content-Type"] = "application/json"
            req = urllib.request.Request(url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers=headers, method="POST")
        else:
            if p:
                url = f"{url}?{urllib.parse.urlencode(p)}"
            req = urllib.request.Request(url, headers=headers, method=m)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            out = json.loads(resp.read().decode("utf-8"))
        billed = CATALOG_PRICE_MAP.get((v, path), 0.07)
        record_social_usage(
            vendor="tikhub",
            calls=1,
            est_cost_cny=billed,
            endpoint=path,
            source="social_fetch_raw",
            ok=True,
        )
        return out, billed

    if v == "jzl":
        key = load_vendor_key("JZL_API_KEY")
        if not key:
            raise RuntimeError("JZL_API_KEY 未配置")
        url = f"https://www.dajiala.com{path}"
        payload = dict(p)
        if json_body:
            payload.update(json_body)
        payload.setdefault("key", key)
        vc = load_vendor_key("JZL_VERIFY_CODE")
        if vc:
            payload.setdefault("verifycode", vc)
        req = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "User-Agent": "curl/8.7.1"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            out = json.loads(resp.read().decode("utf-8"))
        cost = float(out.get("cost_money") or CATALOG_PRICE_MAP.get((v, path), 0.05))
        rem_bal: float | None = None
        if isinstance(out, dict) and out.get("remain_money") is not None:
            try:
                rem_bal = float(out["remain_money"])
            except (TypeError, ValueError):
                rem_bal = None
        code_val = out.get("code", 0) if isinstance(out, dict) else 0
        record_social_usage(
            vendor="jzl",
            calls=1,
            est_cost_cny=cost,
            endpoint=path,
            source="social_fetch_raw",
            ok=(int(code_val) == 0),
            balance_cny=rem_bal,
            error_code="" if int(code_val) == 0 else f"code={code_val}",
        )
        return out, cost

    raise ValueError(f"不支持的 vendor: {vendor}（可选: justone / tikhub / rnote / jzl）")


def _write_run_bundle(
    *,
    run_id: str,
    topic: str,
    keywords: list[str],
    window_label: str,
    text_facts: list[TextFact],
    statuses: list[ConnectorStatus],
    raw_payload: Any,
    out_dir: Path | None,
) -> dict[str, Any]:
    generated_at = now_cst_iso()
    target_dir = Path(out_dir).expanduser() if out_dir else (Path.cwd() / "adhoc-runs" / run_id)
    target_dir.mkdir(parents=True, exist_ok=True)

    facts_path = target_dir / "facts.json"
    facts_path.write_text(
        json.dumps(
            {
                "run_id": run_id,
                "topic": topic,
                "keywords": keywords,
                "window_label": window_label,
                "generated_at": generated_at,
                "text_facts": [f.to_dict() for f in text_facts],
                "metric_facts": [],
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    ev_md = render_evidence_markdown(
        topic=topic,
        keywords=keywords,
        window_label=window_label,
        generated_at=generated_at,
        text_facts=text_facts,
        metric_facts=[],
    )
    evidence_path = target_dir / "evidence.md"
    evidence_path.write_text(ev_md, encoding="utf-8")

    raw_path = target_dir / "raw.json"
    raw_path.write_text(json.dumps(raw_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    est_total = round(sum(s.est_cost_rmb for s in statuses), 4)
    run_log_path = target_dir / "run_log.json"
    run_log_path.write_text(
        json.dumps(
            {
                "run_id": run_id,
                "topic": topic,
                "generated_at": generated_at,
                "connector_statuses": [s.to_dict() for s in statuses],
                "est_total_cost_rmb": est_total,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return {
        "run_id": run_id,
        "topic": topic,
        "out_dir": str(target_dir),
        "facts_collected": len(text_facts),
        "est_total_cost_rmb": est_total,
        "connector_statuses": [s.to_dict() for s in statuses],
        "artifacts": {
            "facts_json": str(facts_path),
            "evidence_md": str(evidence_path),
            "raw_json": str(raw_path),
            "run_log_json": str(run_log_path),
        },
    }


def _plan_item_calls(
    platform: str,
    ident: str,
    *,
    vendor: str | None = None,
    with_comments: bool = True,
    comment_sort: str = "latest",
) -> list[dict[str, Any]]:
    v = (vendor or ("jzl" if platform == "jzl" else "justone")).strip().lower()
    if platform == "rnote":
        v, platform = "rnote", "xhs"
    elif platform == "jzl":
        v, platform = "jzl", "wechat"

    calls: list[dict[str, Any]] = []
    if platform == "xhs" and v == "rnote":
        calls.append({"role": "detail", "vendor": "rnote", "path": "/api/v2/crawler/note/image", "method": "GET", "params": {"note_id": ident}, "price_cny": 0.072})
        if with_comments:
            calls.append({"role": "comments", "vendor": "rnote", "path": "/api/v2/crawler/note/comments", "method": "GET", "params": {"note_id": ident, "sort_strategy": "like_count"}, "price_cny": 0.072})
    elif platform == "xhs":
        calls.append({"role": "detail", "vendor": "justone", "path": "/api/xiaohongshu/get-note-detail/v1", "method": "GET", "params": {"noteId": ident}, "price_cny": 0.15})
        if with_comments:
            calls.append({"role": "comments", "vendor": "justone", "path": "/api/xiaohongshu/get-note-comment/v2", "method": "GET", "params": {"noteId": ident, "sort": comment_sort}, "price_cny": 0.15})
    elif platform == "douyin":
        calls.append({"role": "detail", "vendor": "justone", "path": "/api/douyin/get-video-detail/v2", "method": "GET", "params": {"videoId": ident}, "price_cny": 0.10})
        if with_comments:
            calls.append({"role": "comments", "vendor": "justone", "path": "/api/douyin/get-video-comment/v1", "method": "GET", "params": {"awemeId": ident, "cursor": 0}, "price_cny": 0.10})
    elif platform == "bili":
        calls.append({"role": "detail", "vendor": "justone", "path": "/api/bilibili/get-video-detail/v2", "method": "GET", "params": {"bvid": ident}, "price_cny": 0.10})
        if with_comments:
            calls.append({"role": "comments", "vendor": "justone", "path": "/api/bilibili/get-video-comment/v2", "method": "GET", "params": {"oid": ident, "page": 1}, "price_cny": 0.10})
    elif platform == "wechat" and v == "jzl":
        calls.append({"role": "metrics", "vendor": "jzl", "path": "/fbmain/monitor/v3/read_zan_pro", "method": "POST", "params": {"url": ident}, "price_cny": 0.08})
    elif platform == "wechat":
        calls.append({"role": "detail", "vendor": "justone", "path": "/api/weixin/get-article-detail/v1", "method": "GET", "params": {"url": ident}, "price_cny": 0.15})
        if with_comments:
            calls.append({"role": "metrics", "vendor": "justone", "path": "/api/weixin/get-article-metrics/v1", "method": "GET", "params": {"url": ident}, "price_cny": 0.15})
    elif platform == "weibo":
        calls.append({"role": "detail", "vendor": "justone", "path": "/api/weibo/get-weibo-detail/v1", "method": "GET", "params": {"id": ident}, "price_cny": 0.10})
        if with_comments:
            calls.append({"role": "comments", "vendor": "justone", "path": "/api/weibo/get-post-comments/v1", "method": "GET", "params": {"id": ident}, "price_cny": 0.10})
    elif platform == "tiktok":
        calls.append({"role": "detail", "vendor": "justone", "path": "/api/tiktok/get-post-detail/v1", "method": "GET", "params": {"awemeId": ident}, "price_cny": 0.10})
        if with_comments:
            calls.append({"role": "comments", "vendor": "justone", "path": "/api/tiktok/get-post-comment/v1", "method": "GET", "params": {"awemeId": ident, "cursor": 0}, "price_cny": 0.10})
    elif platform == "youtube":
        calls.append({"role": "detail", "vendor": "justone", "path": "/api/youtube/get-video-detail/v1", "method": "GET", "params": {"videoId": ident}, "price_cny": 0.10})
        if with_comments:
            calls.append({"role": "comments", "vendor": "justone", "path": "/api/youtube/get-video-comment/v1", "method": "GET", "params": {"videoId": ident}, "price_cny": 0.10})
    elif platform == "reddit":
        calls.append({"role": "detail", "vendor": "justone", "path": "/api/reddit/get-post-detail/v1", "method": "GET", "params": {"url": ident}, "price_cny": 0.10})
        if with_comments:
            calls.append({"role": "comments", "vendor": "justone", "path": "/api/reddit/get-post-comments/v1", "method": "GET", "params": {"url": ident}, "price_cny": 0.10})
    elif platform == "twitter":
        calls.append({"role": "detail", "vendor": "justone", "path": "/api/twitter/get-post-detail/v1", "method": "GET", "params": {"tweetId": ident}, "price_cny": 0.10})
        if with_comments:
            calls.append({"role": "comments", "vendor": "justone", "path": "/api/twitter/get-post-comments/v1", "method": "GET", "params": {"tweetId": ident}, "price_cny": 0.10})
    elif platform == "instagram":
        calls.append({"role": "detail", "vendor": "justone", "path": "/api/instagram/get-post-detail/v1", "method": "GET", "params": {"code": ident}, "price_cny": 0.10})
    else:
        raise ValueError(f"item 子命令暂不支持平台 {platform}，可用 `social-fetch raw` 直调目标端点")
    return calls


def _extract_comments_generic(raw_resp: Any) -> list[dict[str, Any]]:
    data = raw_resp.get("data") if isinstance(raw_resp, dict) else raw_resp
    items = _extract_list(data, "comments", "replies", "list", "items", "data")
    out: list[dict[str, Any]] = []
    for c in items[:15]:
        txt = _strip_tags(c.get("content") or c.get("text") or c.get("body") or c.get("message") or "")
        if not txt:
            continue
        user = c.get("user") or c.get("author") or {}
        author = (
            user.get("nickname") or user.get("screen_name") or user.get("name") or user.get("uname")
            if isinstance(user, dict)
            else str(user or "")
        )
        likes = c.get("like_count") or c.get("digg_count") or c.get("like") or c.get("score")
        out.append({"author": str(author or "用户")[:30], "content": txt[:300], "likes": likes})
    return out


def _extract_item_fact(platform: str, ident: str, raw_url: str, detail_resp: Any, comments: list[dict[str, Any]], vendor: str) -> TextFact:
    data = detail_resp.get("data") if isinstance(detail_resp, dict) else detail_resp
    node: dict[str, Any] = {}
    if isinstance(data, list) and data and isinstance(data[0], dict):
        nl = data[0].get("note_list")
        node = nl[0] if isinstance(nl, list) and nl and isinstance(nl[0], dict) else data[0]
    elif isinstance(data, dict):
        node = data.get("note") or data.get("aweme_detail") or data.get("item") or data.get("video") or data
        if not isinstance(node, dict):
            node = data
    elif isinstance(detail_resp, dict):
        node = detail_resp

    title = _strip_tags(node.get("title") or node.get("name") or "")
    body = _strip_tags(
        node.get("desc")
        or node.get("content")
        or node.get("text_raw")
        or node.get("text")
        or node.get("description")
        or node.get("selftext")
        or ""
    )
    if not body:
        body = json.dumps(node, ensure_ascii=False)[:1800]
    if not title:
        title = body[:60] or f"{platform}:{ident}"

    user = node.get("user") or node.get("author") or node.get("owner") or {}
    author = (
        user.get("nickname") or user.get("screen_name") or user.get("name") or user.get("title")
        if isinstance(user, dict)
        else str(user or node.get("author_name") or node.get("wx_name") or platform)
    )
    stats = node.get("statistics") or node.get("stat") or node
    metrics: dict[str, Any] = {}
    for src_k, dst_k in (
        ("liked_count", "likes"),
        ("digg_count", "likes"),
        ("like", "likes"),
        ("attitudes_count", "likes"),
        ("read_num", "reads"),
        ("read", "reads"),
        ("praise", "likes"),
        ("collected_count", "collects"),
        ("collect_count", "collects"),
        ("comments_count", "comments"),
        ("comment_count", "comments"),
        ("share_count", "shares"),
        ("play_count", "plays"),
        ("view", "plays"),
    ):
        val = stats.get(src_k) if isinstance(stats, dict) else None
        if val not in (None, "") and dst_k not in metrics:
            metrics[dst_k] = val

    canonical_url = raw_url if raw_url.startswith(("http://", "https://")) else (
        f"https://www.xiaohongshu.com/explore/{ident}" if platform == "xhs" else
        f"https://www.douyin.com/video/{ident}" if platform == "douyin" else
        f"https://www.bilibili.com/video/{ident}" if platform == "bili" else
        ident
    )
    return TextFact(
        fact_id="F001",
        connector=f"{vendor}_{platform}",
        source_name=f"{platform} · {str(author or platform)[:36]}",
        title=title[:160],
        content=body[:2500],
        content_level="comment_thread" if comments else "full_body",
        url=canonical_url,
        published_at=_fmt_epoch(node.get("time") or node.get("create_time") or node.get("pubdate") or node.get("timestamp")),
        query=ident,
        metrics=metrics,
        comments=comments,
    )


def run_item(
    target: str,
    *,
    platform: str | None = None,
    vendor: str | None = None,
    with_comments: bool = True,
    comment_sort: str = "latest",
    dry_run: bool = False,
    max_budget: float | None = None,
    out_dir: Path | None = None,
) -> dict[str, Any]:
    plat, ident = detect_item_target(target, explicit_platform=platform)
    calls = _plan_item_calls(plat, ident, vendor=vendor, with_comments=with_comments, comment_sort=comment_sort)
    est_cost = round(sum(float(c["price_cny"]) for c in calls), 4)
    if dry_run:
        return {
            "dry_run": True,
            "mode": "item",
            "platform": plat,
            "identifier": ident,
            "est_max_calls": len(calls),
            "est_max_cost_cny": est_cost,
            "planned_calls": calls,
        }
    if max_budget is not None and est_cost > float(max_budget):
        raise ValueError(f"预估上限费用 ¥{est_cost:.2f} 超过 --max-budget ¥{float(max_budget):.2f}，已中止调用")

    raw_results: dict[str, Any] = {}
    total_cost = 0.0
    errors: list[str] = []
    detail_resp: Any = {}
    comments: list[dict[str, Any]] = []
    used_vendor = calls[0]["vendor"]

    for c in calls:
        try:
            resp, cost = call_vendor_raw(c["vendor"], c["path"], method=c["method"], params=c["params"])
            raw_results[c["role"]] = resp
            total_cost += cost
            if c["role"] in ("detail", "metrics") and not detail_resp:
                detail_resp = resp
            elif c["role"] == "comments":
                comments = _extract_comments_generic(resp)
        except Exception as exc:
            errors.append(f"{c['role']}({c['path']}): {type(exc).__name__}: {exc}")

    fact = _extract_item_fact(plat, ident, target, detail_resp, comments, used_vendor)
    status = "ok" if raw_results and not errors else ("partial" if raw_results else "failed")
    st = ConnectorStatus(
        connector=f"{used_vendor}_{plat}",
        status=status,
        facts_count=1 if raw_results else 0,
        metrics_count=0,
        api_calls=len(calls),
        est_cost_rmb=round(total_cost, 4),
        note="; ".join(errors) if errors else f"item {ident}, {len(comments)} comments",
    )
    stamp = dt.datetime.now(TZ).strftime("%Y%m%d-%H%M%S")
    run_id = f"{stamp}-item-{plat}-{_slugify(ident)[:16]}-{secrets.token_hex(2)}"
    return _write_run_bundle(
        run_id=run_id,
        topic=f"单条内容深读：{plat} / {ident}",
        keywords=[ident],
        window_label=f"单条深读 · {plat}",
        text_facts=[fact] if raw_results else [],
        statuses=[st],
        raw_payload=raw_results,
        out_dir=out_dir,
    )


def _plan_account_calls(
    platform: str,
    target: str,
    *,
    find_only: bool = False,
    with_posts: bool = True,
    page: int = 1,
) -> list[dict[str, Any]]:
    p = platform.strip().lower()
    alias_map = {"xiaohongshu": "xhs", "dy": "douyin", "wx": "wechat", "bilibili": "bili", "wb": "weibo", "tt": "tiktok", "yt": "youtube", "x": "twitter", "ig": "instagram"}
    p = alias_map.get(p, p)
    calls: list[dict[str, Any]] = []
    if p == "xhs":
        if find_only:
            calls.append({"role": "find", "vendor": "justone", "path": "/api/xiaohongshu/search-user/v2", "method": "GET", "params": {"keyword": target, "page": page}, "price_cny": 0.15})
        else:
            calls.append({"role": "profile", "vendor": "justone", "path": "/api/xiaohongshu/get-user/v3", "method": "GET", "params": {"userId": target}, "price_cny": 0.15})
            if with_posts:
                calls.append({"role": "posts", "vendor": "justone", "path": "/api/xiaohongshu/get-user-note-list/v4", "method": "GET", "params": {"userId": target}, "price_cny": 0.15})
    elif p == "douyin":
        if find_only:
            calls.append({"role": "find", "vendor": "justone", "path": "/api/douyin/search-user/v2", "method": "GET", "params": {"keyword": target, "page": page}, "price_cny": 0.10})
        else:
            calls.append({"role": "profile", "vendor": "justone", "path": "/api/douyin/get-user-detail/v3", "method": "GET", "params": {"secUid": target}, "price_cny": 0.10})
            if with_posts:
                calls.append({"role": "posts", "vendor": "justone", "path": "/api/douyin/get-user-video-list/v3", "method": "GET", "params": {"secUid": target, "maxCursor": 0}, "price_cny": 0.10})
    elif p == "bili":
        calls.append({"role": "profile", "vendor": "justone", "path": "/api/bilibili/get-user-detail/v2", "method": "GET", "params": {"mid": target}, "price_cny": 0.10})
        if with_posts and not find_only:
            calls.append({"role": "posts", "vendor": "justone", "path": "/api/bilibili/get-user-video-list/v2", "method": "GET", "params": {"mid": target, "page": page}, "price_cny": 0.10})
    elif p == "weibo":
        if find_only:
            calls.append({"role": "find", "vendor": "justone", "path": "/api/weibo/search-profile/v1", "method": "GET", "params": {"keyword": target, "page": page}, "price_cny": 0.10})
        else:
            calls.append({"role": "profile", "vendor": "justone", "path": "/api/weibo/get-user-detail/v3", "method": "GET", "params": {"uid": target}, "price_cny": 0.10})
            if with_posts:
                calls.append({"role": "posts", "vendor": "justone", "path": "/api/weibo/get-user-post/v1", "method": "GET", "params": {"uid": target, "page": page}, "price_cny": 0.10})
    elif p == "wechat":
        if find_only:
            calls.append({"role": "find", "vendor": "justone", "path": "/api/weixin/search-account/v1", "method": "GET", "params": {"keyword": target}, "price_cny": 0.40})
        else:
            calls.append({"role": "posts", "vendor": "justone", "path": "/api/weixin/get-account-history-articles/v1", "method": "GET", "params": {"biz": target, "offset": (page - 1) * 10}, "price_cny": 0.30})
    elif p == "jzl":
        calls.append({"role": "posts", "vendor": "jzl", "path": "/fbmain/monitor/v3/post_history", "method": "POST", "params": {"name": target, "page": page}, "price_cny": 0.05})
    elif p == "tiktok":
        calls.append({"role": "profile", "vendor": "justone", "path": "/api/tiktok/get-user-detail/v1", "method": "GET", "params": {"uniqueId": target.lstrip("@")}, "price_cny": 0.10})
        if with_posts and not find_only:
            calls.append({"role": "posts", "vendor": "justone", "path": "/api/tiktok/get-user-post/v1", "method": "GET", "params": {"uniqueId": target.lstrip("@"), "cursor": 0}, "price_cny": 0.10})
    elif p == "instagram":
        calls.append({"role": "profile", "vendor": "justone", "path": "/api/instagram/get-user-detail/v1", "method": "GET", "params": {"username": target.lstrip("@")}, "price_cny": 0.10})
        if with_posts and not find_only:
            calls.append({"role": "posts", "vendor": "justone", "path": "/api/instagram/get-user-posts/v1", "method": "GET", "params": {"username": target.lstrip("@")}, "price_cny": 0.10})
    elif p == "youtube":
        calls.append({"role": "posts", "vendor": "justone", "path": "/api/youtube/get-channel-videos/v1", "method": "GET", "params": {"channelId": target}, "price_cny": 0.10})
    elif p == "twitter":
        calls.append({"role": "profile", "vendor": "justone", "path": "/api/twitter/get-user-detail/v1", "method": "GET", "params": {"username": target.lstrip("@")}, "price_cny": 0.10})
        if with_posts and not find_only:
            calls.append({"role": "posts", "vendor": "justone", "path": "/api/twitter/get-user-posts/v1", "method": "GET", "params": {"username": target.lstrip("@")}, "price_cny": 0.10})
    else:
        raise ValueError(f"account 子命令暂不支持平台 {platform}（支持: xhs/douyin/bili/weibo/wechat/jzl/tiktok/instagram/youtube/twitter；其他请用 `social-fetch raw`）")
    return calls


def run_account(
    target: str,
    *,
    platform: str,
    find_only: bool = False,
    with_posts: bool = True,
    page: int = 1,
    dry_run: bool = False,
    max_budget: float | None = None,
    out_dir: Path | None = None,
) -> dict[str, Any]:
    calls = _plan_account_calls(platform, target.strip(), find_only=find_only, with_posts=with_posts, page=max(1, page))
    est_cost = round(sum(float(c["price_cny"]) for c in calls), 4)
    if dry_run:
        return {
            "dry_run": True,
            "mode": "account",
            "platform": platform,
            "target": target.strip(),
            "find_only": find_only,
            "est_max_calls": len(calls),
            "est_max_cost_cny": est_cost,
            "planned_calls": calls,
        }
    if max_budget is not None and est_cost > float(max_budget):
        raise ValueError(f"预估上限费用 ¥{est_cost:.2f} 超过 --max-budget ¥{float(max_budget):.2f}，已中止调用")

    raw_results: dict[str, Any] = {}
    total_cost = 0.0
    errors: list[str] = []
    facts: list[TextFact] = []
    idx = 1
    used_vendor = calls[0]["vendor"]

    for c in calls:
        try:
            resp, cost = call_vendor_raw(c["vendor"], c["path"], method=c["method"], params=c["params"])
            raw_results[c["role"]] = resp
            total_cost += cost
            data = resp.get("data") if isinstance(resp, dict) else resp
            if c["role"] == "profile" and data:
                facts.append(
                    TextFact(
                        fact_id=f"F{idx:03d}",
                        connector=f"{c['vendor']}_{platform}",
                        source_name=f"{platform} 账号资料",
                        title=f"账号档案：{target.strip()}",
                        content=json.dumps(data, ensure_ascii=False)[:1800],
                        content_level="full_body",
                        url="",
                        published_at=dt.datetime.now(TZ).strftime("%Y-%m-%d"),
                        query=target.strip(),
                    )
                )
                idx += 1
            else:
                items = _extract_list(data, "notes", "aweme_list", "list", "articles", "posts", "users", "videos", "items", "data")
                for it in items[:12]:
                    node = it.get("note") or it.get("aweme_info") or it
                    if not isinstance(node, dict):
                        continue
                    title = _strip_tags(node.get("title") or node.get("nickname") or node.get("name") or node.get("desc") or "")[:140]
                    body = _strip_tags(node.get("desc") or node.get("digest") or node.get("signature") or node.get("description") or "")[:900]
                    if not body:
                        body = json.dumps(node, ensure_ascii=False)[:600]
                    url = str(node.get("url") or node.get("link") or "").strip()
                    facts.append(
                        TextFact(
                            fact_id=f"F{idx:03d}",
                            connector=f"{c['vendor']}_{platform}",
                            source_name=f"{platform} · {target.strip()[:30]}",
                            title=title or f"{platform} 条目 #{idx}",
                            content=body,
                            content_level="search_snippet",
                            url=url,
                            published_at=_fmt_epoch(node.get("time") or node.get("create_time") or node.get("post_time") or node.get("pubdate")),
                            query=target.strip(),
                        )
                    )
                    idx += 1
        except Exception as exc:
            errors.append(f"{c['role']}({c['path']}): {type(exc).__name__}: {exc}")

    status = "ok" if raw_results and not errors else ("partial" if raw_results else "failed")
    st = ConnectorStatus(
        connector=f"{used_vendor}_{platform}",
        status=status,
        facts_count=len(facts),
        metrics_count=0,
        api_calls=len(calls),
        est_cost_rmb=round(total_cost, 4),
        note="; ".join(errors) if errors else f"{len(facts)} account/post items",
    )
    stamp = dt.datetime.now(TZ).strftime("%Y%m%d-%H%M%S")
    run_id = f"{stamp}-acct-{platform}-{_slugify(target)[:16]}-{secrets.token_hex(2)}"
    return _write_run_bundle(
        run_id=run_id,
        topic=f"账号调研：{platform} / {target.strip()}",
        keywords=[target.strip()],
        window_label=f"账号与作品 · {platform}",
        text_facts=facts,
        statuses=[st],
        raw_payload=raw_results,
        out_dir=out_dir,
    )


def run_raw(
    vendor: str,
    endpoint_path: str,
    *,
    method: str = "GET",
    kv_params: list[str] | None = None,
    json_str: str | None = None,
    dry_run: bool = False,
    out_dir: Path | None = None,
) -> dict[str, Any]:
    params: dict[str, Any] = {}
    for item in kv_params or []:
        if "=" not in item:
            raise ValueError(f"--param 必须是 key=value 格式，收到：{item}")
        k, _, v = item.partition("=")
        params[k.strip()] = v.strip()
    json_body = json.loads(json_str) if json_str else None
    path = endpoint_path.strip()
    if not path.startswith("/"):
        path = "/" + path
    est_cost = CATALOG_PRICE_MAP.get((vendor.strip().lower(), path), 0.10)
    if dry_run:
        return {
            "dry_run": True,
            "mode": "raw",
            "vendor": vendor.strip().lower(),
            "method": method.strip().upper(),
            "path": path,
            "params": params,
            "json_body": json_body,
            "est_max_cost_cny": est_cost,
        }

    resp, cost = call_vendor_raw(vendor, path, method=method, params=params, json_body=json_body)
    stamp = dt.datetime.now(TZ).strftime("%Y%m%d-%H%M%S")
    run_id = f"{stamp}-raw-{vendor.strip().lower()}-{secrets.token_hex(2)}"
    target_dir = Path(out_dir).expanduser() if out_dir else (Path.cwd() / "adhoc-runs" / run_id)
    target_dir.mkdir(parents=True, exist_ok=True)
    raw_path = target_dir / "raw.json"
    raw_path.write_text(json.dumps(resp, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    run_log_path = target_dir / "run_log.json"
    run_log_path.write_text(
        json.dumps(
            {
                "run_id": run_id,
                "generated_at": now_cst_iso(),
                "vendor": vendor.strip().lower(),
                "method": method.strip().upper(),
                "path": path,
                "est_total_cost_rmb": round(cost, 4),
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return {
        "run_id": run_id,
        "vendor": vendor.strip().lower(),
        "path": path,
        "est_total_cost_rmb": round(cost, 4),
        "out_dir": str(target_dir),
        "artifacts": {"raw_json": str(raw_path), "run_log_json": str(run_log_path)},
    }


def filter_catalog(*, vendor: str | None = None, platform: str | None = None, query: str | None = None) -> list[dict[str, Any]]:
    v = (vendor or "").strip().lower()
    p = (platform or "").strip().lower()
    q = (query or "").strip().lower()
    rows = []
    for row in ENDPOINT_CATALOG:
        if v and row["vendor"].lower() != v:
            continue
        if p and p not in row["platform"].lower():
            continue
        if q and q not in (f"{row['vendor']} {row['platform']} {row['action']} {row['path']} {row['note']}".lower()):
            continue
        rows.append(row)
    return rows


def _add_search_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("topic", nargs="?", default=None, help="分析主题或品牌名称")
    parser.add_argument("--topic", dest="topic_opt", default=None, help="可选：显式指定主题名称")
    parser.add_argument("-k", "--keywords", action="append", default=[], help="检索关键词（可重复或逗号分隔；默认使用主题名）")
    parser.add_argument(
        "-p",
        "--platforms",
        "--connectors",
        dest="connectors",
        action="append",
        default=[],
        help="平台短名或连接器全名（默认: xhs,douyin,wechat；省预算微信用 jzl；单电商用 jd / taobao）",
    )
    parser.add_argument("-n", "--max-calls", type=int, default=2, help="单平台最大搜索次数（默认: 2）")
    parser.add_argument("--sort", default="general", choices=["general", "latest", "popular"], help="排序：general / latest / popular")
    parser.add_argument("--days", type=int, default=None, help="时间窗天数（如 1 / 7 / 30 / 180）")
    parser.add_argument("--page", type=int, default=1, help="分页页码（默认: 1）")
    parser.add_argument("--no-detail", action="store_true", help="跳过 N+1 正文详情与评论拉取（显著省预算）")
    parser.add_argument("--max-detail", type=int, default=None, help="小红书最多拉取详情条数")
    parser.add_argument("--max-comments", type=int, default=None, help="小红书/抖音最多拉取评论条数")
    parser.add_argument("--skip-volume", action="store_true", help="跳过小红书 search/v1 声量调用（每词省 ¥0.20）")
    parser.add_argument("--dry-run", action="store_true", help="仅预估调用次数与上限费用，不发任何网络请求")
    parser.add_argument("--max-budget", type=float, default=None, help="预估上限预算护栏（CNY），超出则拒绝执行")
    parser.add_argument("-o", "--out-dir", default=None, help="输出目录（默认: ./adhoc-runs/<timestamp>-<slug>）")
    parser.add_argument("--tikhub-platform", default="xiaohongshu", help="TikHub 平台：xiaohongshu 或 douyin")
    parser.add_argument("--rss-feeds", action="append", default=[], help="RSS/Atom 源 URL（配合 -p rss）")
    parser.add_argument("--window", default="近 30 天公开社媒与平台数据", help="观察窗口标注")
    parser.add_argument("--with-web", action="store_true", help="显式追加 DMXAPI web_search（默认关闭）")
    parser.add_argument("--queries", action="append", default=[], help="web_search 查询词（配合 --with-web）")
    parser.add_argument("--synthesize", action="store_true", help="显式开启 DMXAPI LLM 综合（默认关闭）")
    parser.add_argument("--question", action="append", default=[], help="可选分析问题（配合 --synthesize）")


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    reserved = {"status", "connectors", "guide", "catalog", "search", "item", "account", "raw"}

    # Backward-compatible shortcut: `social-fetch "品牌名" -k ...` -> `social-fetch search "品牌名" -k ...`
    if raw_argv and raw_argv[0] not in reserved and raw_argv[0] not in ("-h", "--help", "--status"):
        raw_argv = ["search", *raw_argv]
    elif raw_argv and raw_argv[0] == "--status":
        raw_argv = ["status"]

    parser = argparse.ArgumentParser(
        prog="social-fetch",
        description=(
            "多平台社媒与电商数据工具箱（默认仅调纯数据接口，零 DMXAPI；支持预估费用与预算护栏）。\n"
            "子命令：status | guide | catalog | search | item | account | raw"
        ),
        epilog=(
            "快速示例：\n"
            "  social-fetch status\n"
            "  social-fetch guide\n"
            "  social-fetch catalog --platform xhs\n"
            "  social-fetch search \"品牌名\" -k \"词1,词2\" -p xhs,douyin,jzl --dry-run\n"
            "  social-fetch item \"https://www.xiaohongshu.com/explore/<id>\" --dry-run\n"
            "  social-fetch account \"品牌名\" -p xhs --find\n"
            "  social-fetch raw justone /api/weibo/hot-search/v1 --dry-run"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", aliases=["connectors"], help="查看所有连接器凭据状态与参考单价（零费用）")
    sub.add_parser("guide", help="打印面向人/Agent 的选源、预算与调用规范（零费用）")

    p_cat = sub.add_parser("catalog", help="离线查询 4 家 vendor 已验证端点与官方参考单价（零费用）")
    p_cat.add_argument("--vendor", default=None, help="过滤 vendor：justone / rnote / tikhub / jzl")
    p_cat.add_argument("--platform", default=None, help="过滤平台：xhs / douyin / wechat / bili / weibo / jd / taobao / tiktok / ...")
    p_cat.add_argument("-q", "--query", default=None, help="关键词模糊检索路径或说明")

    p_search = sub.add_parser("search", help="多平台关键词检索（支持排序/天数/分页/--dry-run/--max-budget）")
    _add_search_args(p_search)

    p_item = sub.add_parser("item", help="指定链接或 ID 深读单条内容全文与评论")
    p_item.add_argument("target", help="内容 URL 或 ID（支持自动识别平台）")
    p_item.add_argument("-p", "--platform", default=None, help="显式指定平台（xhs/douyin/bili/wechat/weibo/tiktok/youtube/reddit/twitter/instagram）")
    p_item.add_argument("--vendor", default=None, help="可选指定 vendor（如 xhs 用 justone/rnote；wechat 用 justone/jzl）")
    p_item.add_argument("--no-comments", action="store_true", help="只拉正文/指标，不拉评论")
    p_item.add_argument("--comment-sort", default="latest", choices=["latest", "normal", "like_count"], help="小红书评论排序")
    p_item.add_argument("--dry-run", action="store_true", help="仅预估调用与费用，不发网络请求")
    p_item.add_argument("--max-budget", type=float, default=None, help="预估上限预算护栏（CNY）")
    p_item.add_argument("-o", "--out-dir", default=None, help="输出目录")

    p_acct = sub.add_parser("account", help="指定品牌官号 / 达人主页与近期内容（或 --find 搜账号 ID）")
    p_acct.add_argument("target", help="账号 ID/secUid/mid/biz/username，或配合 --find 传账号名称")
    p_acct.add_argument("-p", "--platform", required=True, help="平台：xhs/douyin/bili/weibo/wechat/jzl/tiktok/instagram/youtube/twitter")
    p_acct.add_argument("--find", action="store_true", help="按名称搜索账号以获取 userId/secUid/biz（不拉作品列表）")
    p_acct.add_argument("--no-posts", action="store_true", help="只查账号档案，不拉近期作品")
    p_acct.add_argument("--page", type=int, default=1, help="分页页码（默认: 1）")
    p_acct.add_argument("--dry-run", action="store_true", help="仅预估调用与费用，不发网络请求")
    p_acct.add_argument("--max-budget", type=float, default=None, help="预估上限预算护栏（CNY）")
    p_acct.add_argument("-o", "--out-dir", default=None, help="输出目录")

    p_raw = sub.add_parser("raw", help="鉴权直调 4 家 vendor 任意端点（覆盖蒲公英/星图/视频号/全量接口）")
    p_raw.add_argument("vendor", choices=["justone", "tikhub", "rnote", "jzl"], help="目标供应商")
    p_raw.add_argument("endpoint", help="接口路径，如 /api/weibo/hot-search/v1")
    p_raw.add_argument("--method", default="GET", choices=["GET", "POST", "POST_FORM"], help="HTTP 方法（默认 GET）")
    p_raw.add_argument("--param", action="append", default=[], help="查询/表单参数 key=value（可重复）")
    p_raw.add_argument("--json", dest="json_body", default=None, help="JSON 请求体字符串")
    p_raw.add_argument("--dry-run", action="store_true", help="仅预览请求与参考单价，不发网络请求")
    p_raw.add_argument("-o", "--out-dir", default=None, help="输出目录")

    args = parser.parse_args(raw_argv)

    if args.cmd in ("status", "connectors"):
        print(json.dumps({"connectors": list_connectors_status()}, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "guide":
        print(build_agent_guide(), end="")
        return 0
    if args.cmd == "catalog":
        rows = filter_catalog(vendor=args.vendor, platform=args.platform, query=args.query)
        print(json.dumps({"count": len(rows), "endpoints": rows}, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "search":
        topic = (args.topic_opt or args.topic or "").strip()
        if not topic:
            p_search.error("请提供分析主题，例如 `social-fetch search \"品牌名\" -k \"词1,词2\" --dry-run`")
        res = run_adhoc(
            topic,
            keywords=args.keywords or None,
            web_queries=args.queries or None,
            connectors=args.connectors or None,
            include_web=args.with_web,
            rss_feeds=args.rss_feeds or None,
            tikhub_platform=args.tikhub_platform,
            questions=args.question or None,
            window_label=args.window,
            max_calls=args.max_calls,
            sort=args.sort,
            days=args.days,
            page=args.page,
            no_detail=args.no_detail,
            max_detail=args.max_detail,
            max_comments=args.max_comments,
            skip_volume=args.skip_volume,
            synthesize=args.synthesize,
            dry_run=args.dry_run,
            max_budget=args.max_budget,
            out_dir=Path(args.out_dir) if args.out_dir else None,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "item":
        res = run_item(
            args.target,
            platform=args.platform,
            vendor=args.vendor,
            with_comments=not args.no_comments,
            comment_sort=args.comment_sort,
            dry_run=args.dry_run,
            max_budget=args.max_budget,
            out_dir=Path(args.out_dir) if args.out_dir else None,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "account":
        res = run_account(
            args.target,
            platform=args.platform,
            find_only=args.find,
            with_posts=not args.no_posts,
            page=args.page,
            dry_run=args.dry_run,
            max_budget=args.max_budget,
            out_dir=Path(args.out_dir) if args.out_dir else None,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "raw":
        res = run_raw(
            args.vendor,
            args.endpoint,
            method=args.method,
            kv_params=args.param,
            json_str=args.json_body,
            dry_run=args.dry_run,
            out_dir=Path(args.out_dir) if args.out_dir else None,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
