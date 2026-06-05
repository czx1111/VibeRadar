#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Vibe-HotSpot  —  全网热点实时监控与精准推送工具 (MVP)
============================================================
流水线:  多源并发采集  ->  关键词过滤  ->  LLM 一句话提炼  ->  Webhook 推送
特性:    防御性编程(单源故障隔离) / 本地JSON去重 / 多渠道推送 / 可配置轮询

运行:
    1. cp .env.example .env  并填好密钥
    2. pip install -r requirements.txt
    3. python main.py            # 持续轮询
       python main.py --once     # 只跑一轮(适合用 cron/任务计划程序托管)

【配置在哪】所有密钥/关键词/频率都在 .env 里, 见 .env.example 注释。
【改频率】  改 .env 的 POLL_INTERVAL(秒)。
【加数据源】在 SOURCES 列表里追加一个 async 采集函数即可(见下方注释)。
"""

import os
import re
import sys
import time
import json
import html
import shlex
import asyncio
import logging
from datetime import datetime, timedelta
from urllib.parse import quote
from xml.etree import ElementTree as ET

import httpx
from bs4 import BeautifulSoup
from dotenv import load_dotenv

import config_store

# ------------------------------------------------------------------
# 0. 配置加载
# ------------------------------------------------------------------
load_dotenv()  # 读取同目录 .env

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("vibe-hotspot")


def _env(key: str, default: str = "") -> str:
    return os.getenv(key, default).strip()


# --- 关键词 ---
KEYWORDS = [k.strip().lower() for k in _env("KEYWORDS").split(",") if k.strip()]

# --- LLM ---
LLM_ENABLED = _env("LLM_ENABLED", "true").lower() == "true"
LLM_BASE_URL = _env("LLM_BASE_URL", "https://api.openai.com/v1").rstrip("/")
LLM_API_KEY = _env("LLM_API_KEY")
LLM_MODEL = _env("LLM_MODEL", "gpt-4o-mini")

# --- 推送渠道 ---
TELEGRAM_BOT_TOKEN = _env("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = _env("TELEGRAM_CHAT_ID")
# 企业微信群机器人: key 永不过期(对比 PushPlus token 会失效)。
# 两种填法二选一: 完整 webhook URL(与 loonghao wecom-bot-mcp 的 WECOM_WEBHOOK_URL 一致)
# 或只填 key。优先用完整 URL。
WECOM_WEBHOOK_URL = _env("WECOM_WEBHOOK_URL")
WECOM_WEBHOOK_KEY = _env("WECOM_WEBHOOK_KEY")
PUSHDEER_KEY = _env("PUSHDEER_KEY")
# PushPlus: 发到【个人微信】的主流免费方案(经公众号中转)。从 pushplus.plus 获取 token。
PUSHPLUS_TOKEN = _env("PUSHPLUS_TOKEN")

# --- 通过 MCP 推送(loonghao/wecom-bot-mcp-server)---
# 开启后, main.py 作为 MCP 客户端, 经 stdio 拉起 MCP 服务并调用其 send_message 工具。
WECHAT_MCP_ENABLED = _env("WECHAT_MCP_ENABLED", "false").lower() == "true"
WECHAT_MCP_COMMAND = _env("WECHAT_MCP_COMMAND", "uvx")          # 启动命令
WECHAT_MCP_ARGS = _env("WECHAT_MCP_ARGS", "wecom-bot-mcp-server")  # 空格分隔的参数
WECHAT_MCP_TOOL = _env("WECHAT_MCP_TOOL", "send_message")       # 工具名
# MCP 整体超时(秒): 防止 MCP 服务卡住拖死推送流水线。首次 uvx 拉包较慢, 给宽松些。
WECHAT_MCP_TIMEOUT = float(_env("WECHAT_MCP_TIMEOUT", "90"))

# --- 搜索引擎热点 ---
GOOGLE_TRENDS_GEO = _env("GOOGLE_TRENDS_GEO", "US")

# --- 万能订阅: RSSHub 路由 + 任意第三方 RSS(含微信公众号) ---
RSSHUB_BASE = _env("RSSHUB_BASE", "https://rsshub.app").rstrip("/")


def _parse_feed_list(raw: str, base: str = ""):
    """解析 .env 里的订阅列表。每项 '显示名|地址' 或仅 '地址'。
    base 不为空时(RSSHub), 地址按相对路由拼接到 base 上。
    返回 [(显示名, 完整URL), ...]。"""
    feeds = []
    for chunk in raw.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        if "|" in chunk:
            label, addr = chunk.split("|", 1)
            label, addr = label.strip(), addr.strip()
        else:
            label, addr = "", chunk
        if not addr:
            continue
        url = (base + addr) if (base and addr.startswith("/")) else addr
        feeds.append((label or url, url))
    return feeds


RSSHUB_FEEDS = _parse_feed_list(_env("RSSHUB_ROUTES"), base=RSSHUB_BASE)
EXTRA_FEEDS = _parse_feed_list(_env("EXTRA_RSS"))  # 微信公众号等完整 RSS 地址

# --- 运行参数 ---
POLL_INTERVAL = int(_env("POLL_INTERVAL", "600"))
# 每日定时推送时刻, 支持【多个时间点】, 逗号分隔(如 "08:00,12:30,20:00")。
# 留空=按 POLL_INTERVAL 间隔轮询。非法格式会被忽略并告警。
def _parse_times(raw: str):
    times = []
    for t in raw.split(","):
        t = t.strip()
        if not t:
            continue
        try:
            h, m = (int(x) for x in t.split(":"))
            if 0 <= h <= 23 and 0 <= m <= 59:
                times.append(f"{h:02d}:{m:02d}")
            else:
                log.warning("[定时] 时间越界, 忽略: %s", t)
        except ValueError:
            log.warning("[定时] 格式应为 HH:MM, 忽略: %s", t)
    return sorted(set(times))


DAILY_PUSH_TIMES = _parse_times(_env("DAILY_PUSH_TIME"))
MAX_PUSH_PER_ROUND = int(_env("MAX_PUSH_PER_ROUND", "10"))
SEEN_DB_FILE = _env("SEEN_DB_FILE", "seen.json")
# 去重记录最多保留条数(按最近时间保留, 超出淘汰最旧的)
SEEN_MAX = int(_env("SEEN_MAX", "5000"))
# 去重过期天数: 同一热点超过这么多天后允许再次推送(再上热搜时能收到)。0=永不过期
SEEN_TTL_DAYS = float(_env("SEEN_TTL_DAYS", "7"))

# 统一的 HTTP 请求头, 伪装常规浏览器避免被部分站点拦截
HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    )
}
REQUEST_TIMEOUT = httpx.Timeout(15.0, connect=10.0)


# ==================================================================
# 1. 数据模型
# ==================================================================
def normalize_title(s: str) -> str:
    """标题归一化: 转小写 + 去掉所有空白和标点(保留中英文与数字)。
    使 'AI 融资!' 与 'ai融资' 归一为同一指纹, 也实现【跨来源】去重。"""
    return re.sub(r"\W+", "", (s or "").lower(), flags=re.UNICODE)


class HotItem:
    """单条热点。fingerprint 用于去重(同一条永不重复推送, 且跨来源识别)。"""

    def __init__(self, source: str, title: str, url: str, summary: str = ""):
        self.source = source
        self.title = (title or "").strip()
        self.url = (url or "").strip()
        self.summary = (summary or "").strip()
        # 去重指纹: 优先用归一化标题(跨来源都能识别同一热点);
        # 标题为空时退化为链接。【不含 source】, 这样同条热点在多平台只推一次。
        self.fingerprint = normalize_title(self.title) or self.url.lower()

    def matched_keyword(self, keywords=None):
        """返回命中的第一个关键词; keywords 为空时一律视为命中('*')。
           keywords 不传则用全局 KEYWORDS(向后兼容)。"""
        kws = KEYWORDS if keywords is None else keywords
        return keyword_hit(f"{self.title} {self.summary}", kws)


def keyword_hit(text: str, keywords):
    """文本是否命中任一关键词。命中返回该关键词; keywords 为空返回 '*'(全量);
       未命中返回 None。大小写不敏感。供采集过滤与网页热点过滤复用。"""
    if not keywords:
        return "*"
    blob = (text or "").lower()
    for kw in keywords:
        kw = (kw or "").strip().lower()
        if kw and kw in blob:
            return kw
    return None


# ==================================================================
# 2. 采集层 —— 每个数据源一个独立 async 函数, 自带 try/except
#    新增数据源: 写一个 async def fetch_xxx(client) -> list[HotItem]
#               然后加入下方 SOURCES 列表即可。
# ==================================================================
def _parse_rss(xml_text: str, source: str, limit: int = 30):
    """通用 RSS/Atom 解析(标准库 ElementTree, 无第三方依赖)。"""
    items = []
    root = ET.fromstring(xml_text)
    # 兼容 RSS 2.0 (<item>) 与 Atom (<entry>)
    channel_items = root.findall(".//item")
    if channel_items:
        for it in channel_items[:limit]:
            title = it.findtext("title", "")
            link = it.findtext("link", "")
            desc = it.findtext("description", "") or ""
            # 去掉简介里的 HTML 标签
            desc = BeautifulSoup(desc, "lxml").get_text(" ", strip=True)
            items.append(HotItem(source, html.unescape(title), link, desc[:300]))
    else:  # Atom
        ns = {"a": "http://www.w3.org/2005/Atom"}
        for it in root.findall(".//a:entry", ns)[:limit]:
            title = it.findtext("a:title", "", ns)
            link_el = it.find("a:link", ns)
            link = link_el.get("href") if link_el is not None else ""
            desc = it.findtext("a:summary", "", ns) or ""
            desc = BeautifulSoup(desc, "lxml").get_text(" ", strip=True)
            items.append(HotItem(source, html.unescape(title), link, desc[:300]))
    return items


async def fetch_hackernews(client: httpx.AsyncClient):
    """Hacker News 前端热帖 RSS。"""
    source = "HackerNews"
    try:
        r = await client.get("https://hnrss.org/frontpage", headers=HTTP_HEADERS)
        r.raise_for_status()
        items = _parse_rss(r.text, source)
        log.info("[%s] 采集到 %d 条", source, len(items))
        return items
    except Exception as e:  # noqa: BLE001 —— 单源故障隔离, 不抛出
        log.warning("[%s] 采集失败: %s", source, e)
        return []


async def fetch_linuxdo(client: httpx.AsyncClient):
    """Linux.do 论坛最新主题 RSS。"""
    source = "Linux.do"
    try:
        r = await client.get("https://linux.do/latest.rss", headers=HTTP_HEADERS)
        r.raise_for_status()
        items = _parse_rss(r.text, source)
        log.info("[%s] 采集到 %d 条", source, len(items))
        return items
    except Exception as e:  # noqa: BLE001
        log.warning("[%s] 采集失败: %s", source, e)
        return []


async def fetch_weibo_hot(client: httpx.AsyncClient):
    """微博热搜榜。优先用移动端开放 JSON 接口; 失败则不影响其它源。"""
    source = "微博热搜"
    try:
        # 关键: 必须带 Referer, 否则 weibo.com 返回 403
        r = await client.get(
            "https://weibo.com/ajax/side/hotSearch",
            headers={**HTTP_HEADERS, "Referer": "https://weibo.com/",
                     "Accept": "application/json"},
        )
        r.raise_for_status()
        data = r.json()
        realtime = (data.get("data") or {}).get("realtime") or []
        items = []
        for entry in realtime[:30]:
            word = entry.get("word") or entry.get("note") or ""
            if not word:
                continue
            # 微博热搜搜索结果页链接(话题形式 #关键词#)
            url = f"https://s.weibo.com/weibo?q=%23{quote(word)}%23"
            # 用热度作为简介补充
            heat = entry.get("num", "")
            summary = f"热度: {heat}" if heat else ""
            items.append(HotItem(source, word, url, summary))
        log.info("[%s] 采集到 %d 条", source, len(items))
        return items
    except Exception as e:  # noqa: BLE001
        log.warning("[%s] 采集失败: %s", source, e)
        return []


async def fetch_baidu_hot(client: httpx.AsyncClient):
    """百度搜索 实时热搜榜 (官方 JSON 接口)。"""
    source = "百度热搜"
    try:
        # platform=pc 返回完整 50 条(wise 端结构不同会解析为空)
        r = await client.get(
            "https://top.baidu.com/api/board?platform=pc&tab=realtime",
            headers=HTTP_HEADERS,
        )
        r.raise_for_status()
        cards = (r.json().get("data") or {}).get("cards") or []
        items = []
        for card in cards:
            for entry in (card.get("content") or [])[:30]:
                word = entry.get("query") or entry.get("word") or ""
                if not word:
                    continue
                url = entry.get("rawUrl") or entry.get("url") or (
                    f"https://www.baidu.com/s?wd={httpx.QueryParams({'q': word})['q']}"
                )
                desc = (entry.get("desc") or "").strip()
                heat = entry.get("hotScore") or entry.get("index") or ""
                summary = desc or (f"热度: {heat}" if heat else "")
                items.append(HotItem(source, word, url, summary[:300]))
        log.info("[%s] 采集到 %d 条", source, len(items))
        return items
    except Exception as e:  # noqa: BLE001
        log.warning("[%s] 采集失败: %s", source, e)
        return []


async def fetch_google_trends(client: httpx.AsyncClient):
    """Google 搜索 每日热门趋势 (Trending Searches RSS, 地区由 .env 配置)。"""
    source = "Google趋势"
    try:
        url = (
            "https://trends.google.com/trends/trendingsearches/daily/rss"
            f"?geo={GOOGLE_TRENDS_GEO}"
        )
        r = await client.get(url, headers=HTTP_HEADERS)
        r.raise_for_status()
        # Trends RSS 用 ht: 命名空间存放搜索量/新闻标题, 这里取标准字段即可
        items = _parse_rss(r.text, source)
        log.info("[%s] 采集到 %d 条 (geo=%s)", source, len(items), GOOGLE_TRENDS_GEO)
        return items
    except Exception as e:  # noqa: BLE001
        log.warning("[%s] 采集失败: %s", source, e)
        return []


async def _fetch_one_feed(client: httpx.AsyncClient, label: str, url: str):
    """抓取单个 RSS 订阅(供 RSSHub / 微信公众号 / 任意第三方 RSS 复用)。"""
    try:
        r = await client.get(url, headers=HTTP_HEADERS)
        r.raise_for_status()
        items = _parse_rss(r.text, label)
        log.info("[%s] 采集到 %d 条", label, len(items))
        return items
    except Exception as e:  # noqa: BLE001 —— 单个订阅失败不影响其它
        log.warning("[%s] 采集失败(%s): %s", label, url, e)
        return []


async def fetch_rsshub(client: httpx.AsyncClient):
    """RSSHub 万能源: 必应/知乎/B站/抖音/36氪... 由 .env 的 RSSHUB_ROUTES 决定。"""
    if not RSSHUB_FEEDS:
        return []
    results = await asyncio.gather(
        *(_fetch_one_feed(client, lbl, url) for lbl, url in RSSHUB_FEEDS),
        return_exceptions=True,
    )
    return [it for res in results if isinstance(res, list) for it in res]


async def fetch_extra_rss(client: httpx.AsyncClient):
    """微信公众号 / 任意第三方 RSS: 由 .env 的 EXTRA_RSS 决定。"""
    if not EXTRA_FEEDS:
        return []
    results = await asyncio.gather(
        *(_fetch_one_feed(client, lbl, url) for lbl, url in EXTRA_FEEDS),
        return_exceptions=True,
    )
    return [it for res in results if isinstance(res, list) for it in res]


# 【数据源注册表】—— 增删数据源只改这里
SOURCES = [
    fetch_hackernews,
    fetch_linuxdo,
    fetch_weibo_hot,
    fetch_baidu_hot,       # 百度搜索热榜
    fetch_google_trends,   # Google 搜索每日趋势
    fetch_rsshub,          # RSSHub 万能源(必应/知乎/B站/抖音/36氪...)
    fetch_extra_rss,       # 微信公众号 / 任意第三方 RSS
]


async def collect_all(client: httpx.AsyncClient):
    """并发跑所有采集函数; return_exceptions 兜底, 保证整体不崩。"""
    results = await asyncio.gather(
        *(fn(client) for fn in SOURCES), return_exceptions=True
    )
    items = []
    for res in results:
        if isinstance(res, Exception):
            log.warning("某采集任务异常: %s", res)
            continue
        items.extend(res)
    return items


# ==================================================================
# 3. LLM 提炼层 —— 一句话核心价值提炼 (OpenAI 兼容接口)
# ==================================================================
async def llm_summarize(client: httpx.AsyncClient, item: HotItem) -> str:
    """调用大模型生成 1~2 句中文信息简介(说明这条大概讲了什么, 便于点开前判断);
       任何失败都回退到来源原始简介(再不行用标题)。"""
    fallback = item.summary or item.title
    if not LLM_ENABLED or not LLM_API_KEY:
        return fallback
    try:
        prompt = (
            "你是资讯简介助手。请用 1~2 句话、不超过 80 字的中文, 简要说明下面这条信息"
            "主要讲了什么内容, 让读者在点开链接前就能判断是否感兴趣。"
            "直接输出简介本身, 不要任何前缀、不要换行。\n\n"
            f"标题: {item.title}\n原始简介: {item.summary or '(无)'}"
        )
        payload = {
            "model": LLM_MODEL,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.3,
            "max_tokens": 200,
        }
        r = await client.post(
            f"{LLM_BASE_URL}/chat/completions",
            headers={
                "Authorization": f"Bearer {LLM_API_KEY}",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=httpx.Timeout(30.0),
        )
        r.raise_for_status()
        content = r.json()["choices"][0]["message"]["content"].strip()
        # 折叠成单行(模型偶尔会换行/多空格), 保证 Markdown 一行显示
        content = " ".join(content.split())
        return content or fallback
    except Exception as e:  # noqa: BLE001
        log.warning("[LLM] 提炼失败, 回退原简介: %s", e)
        return fallback


# ==================================================================
# 3.5 主题扩展 —— 用户输入一个主题, LLM 整合成一组相关关键词
#     思路: 主题"AI创业融资" -> [ai, 融资, 大模型, b轮, 估值, 投资, ...]
#     只在启动时调用一次, 之后用扩展出的关键词做廉价匹配。
# ==================================================================
async def expand_topic_to_keywords(client: httpx.AsyncClient, topic: str):
    """把用户的自然语言主题, 用 LLM 扩展为一组中文/英文相关关键词。
    LLM 不可用时, 退化为按分隔符切分主题本身。"""
    # 先把主题本身按常见分隔符拆成种子词(无论是否调LLM都保留)
    import re
    seeds = [w.strip().lower() for w in re.split(r"[,，、\s/|]+", topic) if w.strip()]

    if not LLM_ENABLED or not LLM_API_KEY:
        log.info("[主题] LLM 未启用, 直接使用主题分词: %s", seeds)
        return list(dict.fromkeys(seeds))

    try:
        prompt = (
            f"用户关注的主题是:「{topic}」。\n"
            "请列出 12-20 个与该主题强相关的搜索关键词, 用于在新闻热榜里筛选相关内容。"
            "要求: 包含同义词、相关实体/公司/技术名、常见英文缩写; "
            "只输出关键词, 用英文逗号分隔, 不要编号、不要解释。"
        )
        payload = {
            "model": LLM_MODEL,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.4,
            "max_tokens": 300,
        }
        r = await client.post(
            f"{LLM_BASE_URL}/chat/completions",
            headers={
                "Authorization": f"Bearer {LLM_API_KEY}",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=httpx.Timeout(30.0),
        )
        r.raise_for_status()
        content = r.json()["choices"][0]["message"]["content"]
        expanded = [w.strip().lower() for w in re.split(r"[,，、\n]+", content) if w.strip()]
        # 合并种子词 + 扩展词并去重(保持顺序)
        merged = list(dict.fromkeys(seeds + expanded))
        log.info("[主题] 「%s」-> 扩展出 %d 个关键词", topic, len(merged))
        return merged
    except Exception as e:  # noqa: BLE001
        log.warning("[主题] LLM 扩展失败, 退化为主题分词: %s", e)
        return list(dict.fromkeys(seeds))


# ==================================================================
# 4. 去重层 —— 单文件 JSON 记录已推送 uid
# ==================================================================
def load_seen() -> dict:
    """加载去重库, 返回 {fingerprint: 最后推送的epoch秒}。
    兼容旧格式(list[uid]): 自动转为 dict 并打上当前时间戳。"""
    try:
        with open(SEEN_DB_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}
    if isinstance(data, list):  # 旧版是纯列表, 平滑迁移
        now = time.time()
        return {str(k): now for k in data}
    return {str(k): float(v) for k, v in (data or {}).items()}


def prune_seen(seen: dict):
    """就地清理去重库: 删过期(超过 SEEN_TTL_DAYS)、超量时淘汰最旧的。"""
    now = time.time()
    if SEEN_TTL_DAYS > 0:
        ttl = SEEN_TTL_DAYS * 86400
        for k in [k for k, ts in seen.items() if now - ts > ttl]:
            del seen[k]
    if len(seen) > SEEN_MAX:
        # 按时间戳降序保留最近 SEEN_MAX 条(确定性, 不再随机淘汰)
        keep = {k for k, _ in sorted(seen.items(), key=lambda kv: kv[1],
                                     reverse=True)[:SEEN_MAX]}
        for k in [k for k in seen if k not in keep]:
            del seen[k]


def save_seen(seen: dict):
    prune_seen(seen)
    try:
        with open(SEEN_DB_FILE, "w", encoding="utf-8") as f:
            json.dump(seen, f, ensure_ascii=False)
    except Exception as e:  # noqa: BLE001
        log.warning("[去重] 写入 %s 失败: %s", SEEN_DB_FILE, e)


# ==================================================================
# 5. 推送层 —— 多渠道, 每个渠道独立 try/except
# ==================================================================
async def push_telegram(client: httpx.AsyncClient, markdown: str):
    if not (TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID):
        return
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        r = await client.post(
            url,
            json={
                "chat_id": TELEGRAM_CHAT_ID,
                "text": markdown,
                "parse_mode": "Markdown",
                "disable_web_page_preview": True,
            },
        )
        r.raise_for_status()
        log.info("[推送] Telegram 成功")
    except Exception as e:  # noqa: BLE001
        log.warning("[推送] Telegram 失败: %s", e)


async def push_wecom(client: httpx.AsyncClient, markdown: str,
                     webhook_url="", webhook_key=""):
    """企业微信群机器人(webhook key 永不过期)。这也是 loonghao wecom-bot-mcp
       底层用的同一个接口——定时脚本直接调它即可, 无需再跑 MCP 服务。
       webhook_url/key 可由调用方(配置中心)注入, 否则回落模块全局(.env)。"""
    url = (webhook_url or WECOM_WEBHOOK_URL
           or (f"https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key={webhook_key or WECOM_WEBHOOK_KEY}"
               if (webhook_key or WECOM_WEBHOOK_KEY) else ""))
    if not url:
        return
    try:
        # 企业微信 markdown 单条上限约 4096 字节, 超长截断防止整条失败
        content = markdown[:4000]
        r = await client.post(
            url, json={"msgtype": "markdown", "markdown": {"content": content}}
        )
        r.raise_for_status()
        errcode = (r.json() or {}).get("errcode", 0)
        if errcode == 0:
            log.info("[推送] 企业微信 成功")
        else:
            log.warning("[推送] 企业微信 返回错误: %s", r.text[:200])
    except Exception as e:  # noqa: BLE001
        log.warning("[推送] 企业微信 失败: %s", e)


async def push_pushdeer(client: httpx.AsyncClient, markdown: str):
    if not PUSHDEER_KEY:
        return
    try:
        r = await client.post(
            "https://api2.pushdeer.com/message/push",
            data={"pushkey": PUSHDEER_KEY, "text": "Vibe-HotSpot 热点速递",
                  "desp": markdown, "type": "markdown"},
        )
        r.raise_for_status()
        log.info("[推送] PushDeer 成功")
    except Exception as e:  # noqa: BLE001
        log.warning("[推送] PushDeer 失败: %s", e)


async def push_pushplus(client: httpx.AsyncClient, markdown: str, token=""):
    """PushPlus: 发到【个人微信】(经公众号中转, 国内免费首选)。
       token 可由配置中心注入, 否则回落 .env 的 PUSHPLUS_TOKEN。"""
    token = token or PUSHPLUS_TOKEN
    if not token:
        return
    try:
        r = await client.post(
            "https://www.pushplus.plus/send",
            json={
                "token": token,
                "title": "🔥 Vibe-HotSpot 热点速递",
                "content": markdown,
                "template": "markdown",  # 微信里以 Markdown 渲染
            },
        )
        r.raise_for_status()
        code = (r.json() or {}).get("code")
        if code == 200:
            log.info("[推送] PushPlus(微信) 成功")
        else:
            log.warning("[推送] PushPlus 返回非成功: %s", r.text[:200])
    except Exception as e:  # noqa: BLE001
        log.warning("[推送] PushPlus 失败: %s", e)


async def push_wechat_mcp(markdown: str, webhook_url="", webhook_key="",
                          force=False):
    """通过 MCP 推送(loonghao/wecom-bot-mcp-server)。
       main.py 作为 MCP 客户端经 stdio 拉起 MCP 服务, 调用 send_message 工具。
       注意: 该 MCP 底层仍是发企业微信 webhook, 所以需把 WECOM_WEBHOOK_URL 传给它。
       force=True 时(配置中心显式选了 mcp 渠道)忽略 WECHAT_MCP_ENABLED 开关。"""
    if not (WECHAT_MCP_ENABLED or force):
        return
    webhook = (webhook_url or WECOM_WEBHOOK_URL
               or (f"https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key={webhook_key or WECOM_WEBHOOK_KEY}"
                   if (webhook_key or WECOM_WEBHOOK_KEY) else ""))
    if not webhook:
        log.warning("[MCP] 已启用但缺少 WECOM_WEBHOOK_URL/KEY, 跳过")
        return
    try:
        # 延迟导入: 未装 mcp SDK 时不影响其它渠道
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
    except ImportError:
        log.warning("[MCP] 未安装 mcp SDK(pip install mcp), 跳过")
        return
    # MCP 服务进程的环境: 把 webhook 传进去(server 内部用它发企微)
    server_env = dict(os.environ)
    server_env["WECOM_WEBHOOK_URL"] = webhook
    params = StdioServerParameters(
        command=WECHAT_MCP_COMMAND,
        args=shlex.split(WECHAT_MCP_ARGS),  # 正确处理带引号的参数
        env=server_env,
    )

    async def _do_push():
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()  # MCP 握手
                result = await session.call_tool(
                    WECHAT_MCP_TOOL,
                    {"content": markdown[:4000], "msg_type": "markdown"},
                )
                if getattr(result, "isError", False):
                    log.warning("[MCP] send_message 返回错误: %s", result.content)
                else:
                    log.info("[推送] MCP(企业微信) 成功")

    try:
        # 超时保护: MCP 服务卡住时不拖死整条推送流水线
        await asyncio.wait_for(_do_push(), timeout=WECHAT_MCP_TIMEOUT)
    except asyncio.TimeoutError:
        log.warning("[MCP] 超时 %.0fs, 已放弃(不影响其它渠道)", WECHAT_MCP_TIMEOUT)
    except Exception as e:  # noqa: BLE001 —— 隔离, 不影响其它渠道
        log.warning("[MCP] 推送失败: %s", e)


async def push_all(client: httpx.AsyncClient, markdown: str):
    """按【配置中心选定的渠道】推送(避免多渠道重复推)。
       渠道与密钥来自 config_store(JSON 优先, 回落 .env)。
       Telegram/PushDeer 作为附加渠道, 若 .env 配了仍会发(不互斥)。"""
    ps = config_store.get_push_settings()
    channel = ps["channel"]
    tasks = []

    if channel == "wecom":
        tasks.append(push_wecom(client, markdown,
                                webhook_url=ps["wecom_webhook_url"],
                                webhook_key=ps["wecom_webhook_key"]))
    elif channel == "pushplus":
        tasks.append(push_pushplus(client, markdown, token=ps["pushplus_token"]))
    elif channel == "mcp":
        tasks.append(push_wechat_mcp(markdown,
                                     webhook_url=ps["wecom_webhook_url"],
                                     webhook_key=ps["wecom_webhook_key"],
                                     force=True))
    elif channel == "none":
        log.info("[推送] 渠道=none, 跳过微信推送(仅日志)")

    # Telegram / PushDeer 作为可选附加通道(配了才发, 与主渠道不冲突)
    tasks.append(push_telegram(client, markdown))
    tasks.append(push_pushdeer(client, markdown))
    await asyncio.gather(*tasks)


def build_markdown(items_with_summary) -> str:
    """把多条热点组装成一条结构漂亮的 Markdown 消息。"""
    ts = datetime.now().strftime("%Y-%m-%d %H:%M")
    lines = [f"# 🔥 Vibe-HotSpot 热点速递", f"> {ts} · 共 {len(items_with_summary)} 条\n"]
    for i, (item, summary, kw) in enumerate(items_with_summary, 1):
        tag = f"`{kw}`" if kw != "*" else "`全量`"
        lines.append(f"**{i}. [{item.source}]** {tag}")
        lines.append(f"📌 {item.title}")
        if summary and summary != item.title:
            lines.append(f"📝 简介：{summary}")  # 信息简介: 点开前先知道大概讲了什么
        if item.url:
            lines.append(f"🔗 {item.url}")
        lines.append("")  # 空行分隔
    return "\n".join(lines)


# ==================================================================
# 6. 一轮完整流水线
# ==================================================================
async def run_once(client: httpx.AsyncClient, seen: dict):
    log.info("===== 开始一轮采集 =====")

    # 每轮重读关注关键词(配置中心 JSON 优先, 回落 .env) -> 网页改了即时生效
    follows = config_store.get_follow_keywords() or KEYWORDS
    log.info("本轮关注关键词: %s", "、".join(follows) if follows else "(全量)")

    # (1) 并发采集
    raw_items = await collect_all(client)
    log.info("总采集 %d 条", len(raw_items))

    # (2) 关键词过滤 + 去重(历史去重 + 本轮内跨来源去重)
    fresh = []
    round_seen = set()  # 本轮已收录的指纹, 防止同条热点在多平台被重复收录
    for item in raw_items:
        kw = item.matched_keyword(follows)
        if kw is None:
            continue  # 未命中关键词
        fp = item.fingerprint
        if fp in seen:
            continue  # 历史已推送过(且未过期)
        if fp in round_seen:
            continue  # 本轮其它来源已收录同一条
        round_seen.add(fp)
        fresh.append((item, kw))

    if not fresh:
        log.info("无新增命中热点, 本轮结束。")
        return

    fresh = fresh[:MAX_PUSH_PER_ROUND]
    log.info("命中并待推送 %d 条 (含LLM提炼)", len(fresh))

    # (3) LLM 并发提炼
    summaries = await asyncio.gather(
        *(llm_summarize(client, item) for item, _ in fresh)
    )
    enriched = [(item, summary, kw)
                for (item, kw), summary in zip(fresh, summaries)]

    # (4) 组装 + 推送
    markdown = build_markdown(enriched)
    await push_all(client, markdown)

    # (5) 落库去重: 记录指纹 + 时间戳(供 TTL 过期判断), 并清理/裁剪后落盘
    now = time.time()
    for item, _, _ in enriched:
        seen[item.fingerprint] = now
    save_seen(seen)
    log.info("===== 本轮完成, 已记录 %d 条去重指纹(库存 %d) =====",
             len(enriched), len(seen))


# ==================================================================
# 7. 主循环
# ==================================================================
def next_run(times):
    """在【多个】每日时间点中, 找出离现在最近的下一个。
       返回 (等待秒数, 命中的 'HH:MM')。今天已过的时间点顺延到明天。"""
    now = datetime.now()
    best_dt, best_str = None, None
    for hhmm in times:
        h, m = (int(x) for x in hhmm.split(":"))
        cand = now.replace(hour=h, minute=m, second=0, microsecond=0)
        if cand <= now:
            cand += timedelta(days=1)
        if best_dt is None or cand < best_dt:
            best_dt, best_str = cand, hhmm
    return (best_dt - now).total_seconds(), best_str


def _get_cli_topic():
    """从命令行 --topic "xxx" 读取主题(供 cron/无人值守传入); 没有则返回 None。"""
    for i, a in enumerate(sys.argv):
        if a == "--topic" and i + 1 < len(sys.argv):
            return sys.argv[i + 1].strip()
        if a.startswith("--topic="):
            return a.split("=", 1)[1].strip()
    return None


async def resolve_keywords(client: httpx.AsyncClient, run_once_only: bool):
    """决定本次运行用哪组关键词:
       1) 命令行 --topic 优先(无人值守可用);
       2) 交互式 TTY 下提示用户输入主题, 经 LLM 扩展;
       3) 都没有则回退 .env 的 KEYWORDS。
    """
    global KEYWORDS

    topic = _get_cli_topic()
    # 交互输入: 仅当有真实终端(避免 cron/管道下卡住)且未通过 --topic 指定时
    if not topic and sys.stdin and sys.stdin.isatty():
        try:
            prompt_text = "\n👉 请输入你关注的主题(如: AI创业融资 / 新能源汽车; 直接回车=用.env默认): "
            topic = (await asyncio.to_thread(input, prompt_text)).strip()
        except (EOFError, KeyboardInterrupt):
            topic = ""

    if topic:
        KEYWORDS = await expand_topic_to_keywords(client, topic)
        log.info("[主题] 生效关键词: %s", "、".join(KEYWORDS))
    else:
        log.info("[主题] 未输入主题, 使用 .env 默认关键词: %s", KEYWORDS or "(全量)")


async def main():
    run_once_only = "--once" in sys.argv

    # 启动自检: 提醒未配置任何推送渠道
    if not any([TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID,
                WECOM_WEBHOOK_KEY, PUSHDEER_KEY]):
        log.warning("⚠ 未配置任何推送渠道, 结果只会打印到日志。请在 .env 填写。")

    seen = load_seen()

    async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT, follow_redirects=True) as client:
        # —— 启动时确定关注主题/关键词(交互输入 -> LLM 扩展) ——
        await resolve_keywords(client, run_once_only)
        # 调度每轮重读 config_store(网页可改 push_mode/push_times/poll_interval,
        # JSON > .env > 默认), 改了下一轮即生效, 无需重启。
        sched0 = config_store.get_schedule()
        mode_desc = (f"每天定时 {'/'.join(sched0['push_times'])}"
                     if sched0["mode"] == "scheduled"
                     else f"每 {sched0['poll_interval']}s 轮询")
        log.info("Vibe-HotSpot 启动 | LLM=%s | 模式=%s | 数据源=%d个",
                 "on" if LLM_ENABLED else "off", mode_desc, len(SOURCES))

        while True:
            sched = config_store.get_schedule()  # 每轮重读, 网页改了即生效
            times, interval, mode = (sched["push_times"], sched["poll_interval"],
                                     sched["mode"])

            # 定时模式: 先睡到最近的下一个时间点再采集推送(--once 不等待)
            if mode == "scheduled" and not run_once_only:
                wait, hit = next_run(times)
                log.info("下一次推送 %s (还有 %.1f 小时), 等待中...", hit, wait / 3600)
                await asyncio.sleep(wait)

            try:
                await run_once(client, seen)
            except Exception as e:  # noqa: BLE001 —— 兜底, 保证主循环永不退出
                log.error("本轮流水线异常(已捕获, 继续): %s", e)

            if run_once_only:
                log.info("--once 模式: 单轮结束, 退出。")
                break

            # 间隔轮询模式才固定休眠; 定时模式由上面的 next_run 控制
            if mode == "interval":
                log.info("休眠 %d 秒后进入下一轮...", interval)
                await asyncio.sleep(interval)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("收到 Ctrl+C, 已退出。")
