#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
search_engines.py  —  搜索引擎检索层 (SERP 抓取)
============================================================
用 Bing / 百度 / 360 抓取网页搜索结果, 用搜狗微信抓取公众号内容。
每个引擎独立隔离(单个挂掉不影响其它), 统一过滤广告 + 去重。

⚠ 工程现实(务必知悉):
  - 百度/360/搜狗微信都有反爬虫, 高频访问会触发验证码/封 IP。
  - SERP 的 HTML class 名会被各家不定期改版, 解析器可能需要跟着调。
  - 公网长期稳定运行: 建议接入【代理池】+【请求限速】+【Cookie】。
  - 想要更省心: 可把本层换成 Serper.dev / Brave Search 等官方 API(接口已抽象)。

【在哪改解析规则】每个 parse_xxx 函数里的 CSS 选择器。
【在哪加引擎】  写一个 async def search_xxx(client, query) -> list[SearchResult],
               再在 ENGINES 字典里注册。
"""

import os
import re
import time
import random
import asyncio
import logging
from dataclasses import dataclass, asdict
from urllib.parse import quote_plus, urlparse, parse_qs, unquote

import httpx
from bs4 import BeautifulSoup
from dotenv import load_dotenv

load_dotenv()  # 确保独立导入时也能读到 .env(幂等)

log = logging.getLogger("vibe-hotspot.search")

# ---------- 缓存 / 限速 配置(见 .env.example 第 7 节)----------
# 同一查询的结果缓存秒数(默认5分钟): 期间重复搜索直接命中缓存, 不再打搜索引擎。
CACHE_TTL = float(os.getenv("CACHE_TTL", "300"))
# 对【同一个引擎】两次请求的最小间隔秒数, 防止高频触发反爬封禁。
ENGINE_MIN_INTERVAL = float(os.getenv("ENGINE_MIN_INTERVAL", "2.0"))
# 每个引擎抓取的页数(默认2页 ≈ 每引擎 20~30 条)。调大=结果更多但更慢、更易被封。
SEARCH_PAGES = max(1, int(os.getenv("SEARCH_PAGES", "2")))


class TTLCache:
    """极简带过期时间的内存缓存(LRU 上限防膨胀)。"""

    def __init__(self, ttl: float, maxsize: int = 500):
        self.ttl = ttl
        self.maxsize = maxsize
        self._store = {}  # key -> (expire_ts, value)

    def get(self, key):
        item = self._store.get(key)
        if not item:
            return None
        expire_ts, value = item
        if time.monotonic() > expire_ts:
            self._store.pop(key, None)  # 已过期, 清掉
            return None
        return value

    def set(self, key, value):
        if len(self._store) >= self.maxsize:
            # 简单淘汰: 删掉最早插入的一个
            self._store.pop(next(iter(self._store)), None)
        self._store[key] = (time.monotonic() + self.ttl, value)


class RateLimiter:
    """每个 key(引擎) 独立限速: 两次请求间至少间隔 min_interval 秒(含随机抖动)。"""

    def __init__(self, min_interval: float):
        self.min_interval = min_interval
        self._locks = {}   # key -> asyncio.Lock
        self._last = {}    # key -> 上次请求的 monotonic 时间

    async def wait(self, key: str):
        if self.min_interval <= 0:
            return
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            elapsed = time.monotonic() - self._last.get(key, 0.0)
            # 加 0~0.6s 随机抖动, 让请求节奏不那么机械(更不像爬虫)
            need = self.min_interval - elapsed + random.uniform(0, 0.6)
            if need > 0:
                await asyncio.sleep(need)
            self._last[key] = time.monotonic()


# 模块级单例
_CACHE = TTLCache(ttl=CACHE_TTL)
_LIMITER = RateLimiter(min_interval=ENGINE_MIN_INTERVAL)

# 伪装常规浏览器, 降低被拦概率(仍非万能, 反爬严重时需 Cookie/代理)
BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

# 广告/导流/垃圾域名黑名单(命中即丢弃)。可由 webapp 传入扩展。
DEFAULT_AD_DOMAINS = {
    "baidu.com/baidu.php", "e.baidu.com", "tuiguang", "union.click.jd.com",
    "ad.", "ads.", "doubleclick.net", "googlesyndication.com",
}
# 标题/摘要里出现这些词, 视为广告/推广
AD_TEXT_HINTS = ("广告", "推广", "赞助", "sponsored", "竞价")


@dataclass
class SearchResult:
    """一条搜索结果。platform 用于前端分组(网页/公众号/...)。"""
    engine: str          # 来源引擎: bing / baidu / 360 / 搜狗微信
    platform: str        # 内容平台: 网页 / 微信公众号
    title: str
    url: str
    snippet: str = ""
    score: float = 0.0   # 相关度得分(由扩展关键词命中计算, 越高越靠前)

    def to_dict(self):
        return asdict(self)


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip()


def _is_ad(title: str, url: str, snippet: str, ad_domains) -> bool:
    """综合判断是否为广告/垃圾内容。"""
    blob = f"{title} {snippet}"
    # 1) 文案命中推广词
    for hint in AD_TEXT_HINTS:
        if hint in blob:
            return True
    # 2) 域名/规则匹配(按类型精确匹配, 避免 baike.baidu.com 被 'e.baidu.com' 误杀)
    low_url = (url or "").lower()
    host = urlparse(low_url).netloc
    for bad in ad_domains:
        bad = (bad or "").lower()
        if not bad:
            continue
        if "/" in bad:                       # 含路径片段: 按 URL 子串
            if bad in low_url:
                return True
        elif bad.endswith("."):              # 子域前缀(如 ad. / ads.)
            if host.startswith(bad) or ("." + bad) in ("." + host):
                return True
        elif "." in bad:                     # 完整域名: 按主机边界匹配
            if host == bad or host.endswith("." + bad):
                return True
        else:                                # 纯关键词(如 tuiguang)
            if bad in low_url:
                return True
    return False


# ==================================================================
#  通用翻页抓取: 对一个引擎连抓 SEARCH_PAGES 页, 聚合到 limit 条。
#  build_url(page)->url; parse(html)->[(platform,title,url,snippet),...]
#  antibot(html)->bool 命中反爬则抛错。页间加随机小停顿降低被封概率。
# ==================================================================
async def _search_paged(client, engine, build_url, parse, *, headers=None,
                        antibot=None, limit=30, label=None):
    headers = headers or BROWSER_HEADERS
    out = []
    for p in range(SEARCH_PAGES):
        r = await client.get(build_url(p), headers=headers)
        r.raise_for_status()
        if antibot and antibot(r.text):
            raise RuntimeError(f"{engine} 触发反爬验证(需 Cookie/降频/代理)")
        rows = parse(r.text)
        if not rows:
            break  # 没有更多结果了
        out.extend(rows)
        if len(out) >= limit:
            break
        if p < SEARCH_PAGES - 1:
            await asyncio.sleep(random.uniform(0.3, 0.8))  # 页间停顿
    return [SearchResult(label or engine, *row) for row in out[:limit]]


# ==================================================================
#  Bing 网页搜索   https://www.bing.com/search?q=
#  (国内可用 cn.bing.com, 反爬相对宽松)
# ==================================================================
def parse_bing(htmltext: str):
    soup = BeautifulSoup(htmltext, "lxml")
    results = []
    # 组织结果(organic)在 li.b_algo; 广告在独立的 li.b_ad, 天然被排除
    for li in soup.select("li.b_algo"):
        a = li.select_one("h2 a")
        if not a or not a.get("href"):
            continue
        title = _clean(a.get_text())
        url = a["href"]
        cap = li.select_one(".b_caption p") or li.select_one("p")
        snippet = _clean(cap.get_text()) if cap else ""
        results.append(("网页", title, url, snippet))
    return results


async def search_bing(client, query, limit=30):
    q = quote_plus(query)
    return await _search_paged(
        client, "bing",
        lambda p: f"https://www.bing.com/search?q={q}&setlang=zh-CN&first={p*10+1}",
        parse_bing, limit=limit)


# ==================================================================
#  百度 网页搜索   https://www.baidu.com/s?wd=
#  注意: 百度结果链接是 /link?url= 跳转链, 直接可点; 反爬较强可能要 Cookie。
# ==================================================================
def parse_baidu(htmltext: str):
    soup = BeautifulSoup(htmltext, "lxml")
    results = []
    for box in soup.select("div.result, div.c-container[srcid], div.result-op"):
        # 跳过明显的广告容器(百度商业推广常带 '广告' 角标)
        label = box.get_text()
        a = box.select_one("h3 a") or box.select_one("a")
        if not a or not a.get("href"):
            continue
        title = _clean(a.get_text())
        if not title:
            continue
        url = a["href"]  # 多为 http://www.baidu.com/link?url=... 跳转链, 可点
        # 过滤非正常条目: 相对链接(相关搜索 /s?wd=)、热搜侧栏组件、百度站内导航
        if (url.startswith("/") or "top.baidu.com" in url
                or url.startswith("http://www.baidu.com/s")
                or url.startswith("https://www.baidu.com/s")):
            continue
        # 摘要: 百度类名多变, 多候选兜底
        snip_el = (box.select_one(".c-abstract")
                   or box.select_one("[class*=content-right]")
                   or box.select_one("[class*=abstract]"))
        snippet = _clean(snip_el.get_text()) if snip_el else ""
        results.append(("网页", title, url, snippet))
    return results


def _baidu_antibot(html: str) -> bool:
    return "百度安全验证" in html or "wappass.baidu.com" in html


async def search_baidu(client, query, limit=30):
    q = quote_plus(query)
    return await _search_paged(
        client, "baidu",
        lambda p: f"https://www.baidu.com/s?wd={q}&pn={p*10}&rn=10",
        parse_baidu, antibot=_baidu_antibot, limit=limit)


# ==================================================================
#  360 搜索   https://www.so.com/s?q=
# ==================================================================
def parse_360(htmltext: str):
    soup = BeautifulSoup(htmltext, "lxml")
    results = []
    for li in soup.select("li.res-list"):
        a = li.select_one("h3 a")
        if not a or not a.get("href"):
            continue
        title = _clean(a.get_text())
        url = a["href"]
        snip_el = li.select_one(".res-desc") or li.select_one("p")
        snippet = _clean(snip_el.get_text()) if snip_el else ""
        results.append(("网页", title, url, snippet))
    return results


async def search_360(client, query, limit=30):
    q = quote_plus(query)
    return await _search_paged(
        client, "360",
        lambda p: f"https://www.so.com/s?q={q}&pn={p+1}",
        parse_360, limit=limit)


# ==================================================================
#  搜狗微信  https://weixin.sogou.com/weixin?type=2&query=
#  这是"用搜索引擎统计微信公众号内容"的标准入口。
#  ⚠ 反爬最严: 连续请求几次就会弹验证码, 公网务必降频 + Cookie/代理。
# ==================================================================
def parse_sogou_weixin(htmltext: str):
    soup = BeautifulSoup(htmltext, "lxml")
    results = []
    for li in soup.select(".news-list li, .news-box .news-list li"):
        a = li.select_one(".txt-box h3 a") or li.select_one("h3 a")
        if not a:
            continue
        title = _clean(a.get_text())
        href = a.get("href", "")
        # 搜狗给的是相对跳转链, 补全域名(点击会再跳到 mp.weixin.qq.com)
        if href.startswith("/link"):
            href = "https://weixin.sogou.com" + href
        info = li.select_one(".txt-box .txt-info")
        account = li.select_one(".account")
        snippet = _clean(info.get_text()) if info else ""
        if account:
            snippet = f"[{_clean(account.get_text())}] {snippet}"
        results.append(("微信公众号", title, href, snippet))
    return results


def _sogou_antibot(html: str) -> bool:
    return "请输入验证码" in html or "antispider" in html


async def search_sogou_weixin(client, query, limit=20):
    q = quote_plus(query)
    return await _search_paged(
        client, "搜狗微信",
        lambda p: f"https://weixin.sogou.com/weixin?type=2&query={q}&page={p+1}",
        parse_sogou_weixin, antibot=_sogou_antibot, limit=limit, label="搜狗微信")


# ==================================================================
#  搜狗 网页搜索   https://www.sogou.com/web?query=
#  (跳转链 /link?url=, 反爬较强)
# ==================================================================
def parse_sogou_web(htmltext: str):
    soup = BeautifulSoup(htmltext, "lxml")
    results = []
    for box in soup.select(".vrwrap, .rb, .results .result"):
        a = box.select_one("h3 a") or box.select_one("a.title") or box.select_one("h3 > a")
        if not a or not a.get("href"):
            continue
        title = _clean(a.get_text())
        if not title:
            continue
        href = a["href"]
        if href.startswith("/"):  # 相对跳转链, 补全域名
            href = "https://www.sogou.com" + href
        snip_el = (box.select_one(".str-text-info") or box.select_one(".text-layout")
                   or box.select_one(".fz-mid") or box.select_one(".ft"))
        snippet = _clean(snip_el.get_text()) if snip_el else ""
        results.append(("网页", title, href, snippet))
    return results


async def search_sogou(client, query, limit=30):
    q = quote_plus(query)
    return await _search_paged(
        client, "搜狗",
        lambda p: f"https://www.sogou.com/web?query={q}&page={p+1}",
        parse_sogou_web, antibot=_sogou_antibot, limit=limit, label="搜狗")


# ==================================================================
#  头条搜索   https://so.toutiao.com/search?keyword=
#  (资讯类内容多; 部分结果由 JS 渲染, SSR 抓取尽力而为)
# ==================================================================
def parse_toutiao(htmltext: str):
    soup = BeautifulSoup(htmltext, "lxml")
    results = []
    for card in soup.select(".result-content"):
        a = card.select_one("[class*=title]") or card.select_one("a[href^=http]")
        if not a:
            continue
        title = _clean(a.get_text())
        if not title or len(title) < 4:
            continue
        href = a.get("href") or ""
        if not href:  # title 元素可能不是 <a>, 取卡片内首个外链
            link = card.select_one("a[href^=http]")
            href = link["href"] if link else ""
        # 头条跳转链 sou.toutiao.com/search/jump?url=<真实URL>, 解出真实地址
        if "toutiao.com/search/jump" in href:
            qs = parse_qs(urlparse(href).query)
            if "url" in qs:
                href = unquote(qs["url"][0])
        if not href:
            continue
        snip_el = card.select_one("[class*=abstract]") or card.select_one("p")
        snippet = _clean(snip_el.get_text()) if snip_el else ""
        results.append(("网页", title, href, snippet))
    return results


async def search_toutiao(client, query, limit=30):
    q = quote_plus(query)
    return await _search_paged(
        client, "头条",
        lambda p: f"https://so.toutiao.com/search?dvpf=pc&source=input&keyword={q}&pd=synthesis&page_num={p}",
        parse_toutiao, limit=limit, label="头条")


# ==================================================================
#  神马搜索(夸克底层)   https://m.sm.cn/s?q=   (移动端, 需移动 UA)
# ==================================================================
MOBILE_HEADERS = {**BROWSER_HEADERS, "User-Agent": (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/16.0 Mobile/15E148 Safari/604.1")}


def _shenma_antibot(html: str) -> bool:
    return "captcha" in html.lower() or "请输入验证码" in html or "滑动验证" in html


def parse_shenma(htmltext: str):
    soup = BeautifulSoup(htmltext, "lxml")
    results = []
    for box in soup.select("div.c-result, .result, li.c-container"):
        a = box.select_one("a[href^=http]")
        if not a:
            continue
        title = _clean(a.get_text())
        if not title or len(title) < 4:
            continue
        p = box.select_one("p")
        snippet = _clean(p.get_text()) if p else ""
        results.append(("网页", title, a["href"], snippet))
    return results


async def search_shenma(client, query, limit=20):
    q = quote_plus(query)
    return await _search_paged(
        client, "神马",
        lambda p: f"https://m.sm.cn/s?q={q}&page={p+1}",
        parse_shenma, headers=MOBILE_HEADERS, antibot=_shenma_antibot,
        limit=limit, label="神马")


# ==================================================================
#  DuckDuckGo(国际, 免密钥)
#  ⚠ 该域名在部分网络/地区不可达(直接 ConnectTimeout), 届时本引擎只能报错降级,
#    非解析问题。下面同时兼容两种无 JS 版式:
#      - html.duckduckgo.com/html/  → .result 内 a.result__a
#      - lite.duckduckgo.com/lite/  → 表格内 a.result-link
#  href 多为 //duckduckgo.com/l/?uddg=<真实URL>, 解码出真实链接。
# ==================================================================
def _ddg_real_url(href: str) -> str:
    """从 DDG 跳转链解出真实 URL; 补全协议相对链接。"""
    try:
        qs = parse_qs(urlparse(href).query)
        if "uddg" in qs:
            href = unquote(qs["uddg"][0])
    except Exception:  # noqa: BLE001
        pass
    if href.startswith("//"):
        href = "https:" + href
    return href


def parse_ddg(htmltext: str):
    soup = BeautifulSoup(htmltext, "lxml")
    results = []
    # (1) 经典 html 版式
    for box in soup.select(".result, .web-result"):
        a = box.select_one("a.result__a")
        if not a or not a.get("href"):
            continue
        title = _clean(a.get_text())
        href = _ddg_real_url(a["href"])
        snip_el = box.select_one(".result__snippet")
        snippet = _clean(snip_el.get_text()) if snip_el else ""
        results.append(("网页", title, href, snippet))
    # (2) lite 版式兜底(html 版式没解析到时才走): 表格中的 a.result-link
    if not results:
        for a in soup.select("a.result-link"):
            if not a.get("href"):
                continue
            title = _clean(a.get_text())
            if not title:
                continue
            href = _ddg_real_url(a["href"])
            # lite 摘要在相邻的 td.result-snippet, 用最近的祖先 tr 往后找
            snippet = ""
            tr = a.find_parent("tr")
            snip_tr = tr.find_next_sibling("tr") if tr else None
            snip_el = snip_tr.select_one(".result-snippet") if snip_tr else None
            if snip_el:
                snippet = _clean(snip_el.get_text())
            results.append(("网页", title, href, snippet))
    return results


async def search_ddg(client, query, limit=30):
    q = quote_plus(query)
    return await _search_paged(
        client, "DuckDuckGo",
        lambda p: f"https://html.duckduckgo.com/html/?q={q}&s={p*30}",
        parse_ddg, limit=limit, label="DuckDuckGo")


# ==================================================================
#  引擎注册表 + 统一聚合
# ==================================================================
ENGINES = {
    "bing": search_bing,
    "baidu": search_baidu,
    "360": search_360,
    "weixin": search_sogou_weixin,   # 微信公众号(搜狗微信)
    "sogou": search_sogou,           # 搜狗网页
    "toutiao": search_toutiao,       # 头条搜索
    "shenma": search_shenma,         # 神马/夸克
    "ddg": search_ddg,               # DuckDuckGo 国际
}


def _friendly_error(e: Exception) -> str:
    """把底层异常翻成一句人能看懂的中文原因, 用于前端展示与日志诊断。
       注意: 部分网络异常(如 ConnectTimeout)str(e) 为空, 必须靠类型名兜底。"""
    name = type(e).__name__
    s = str(e) or ""
    # 解析器主动抛出的反爬提示已是中文(如 '神马 触发反爬验证(...)'), 原样透出
    if isinstance(e, RuntimeError) and "反爬" in s:
        return s
    if "ConnectTimeout" in name or "ConnectError" in name \
            or "All connection attempts failed" in s:
        return "连接超时或不可达(可能被网络/区域屏蔽)"
    if "Timeout" in name:
        return "响应超时"
    if "HTTPStatusError" in name:
        return f"HTTP 状态错误: {s[:60]}"
    return s[:80] or name


async def _safe_search(name, fn, client, query):
    """单引擎隔离 + 限速: 失败只记日志, 不影响其它引擎。
       返回 (results, status); status 为该引擎本次的健康信息, 供上层汇总展示。"""
    try:
        await _LIMITER.wait(name)  # 限速: 同引擎两次请求拉开间隔, 防封
        res = await fn(client, query)
        log.info("[%s] 命中 %d 条", name, len(res))
        return res, {"engine": name, "ok": True, "count": len(res), "error": None}
    except Exception as e:  # noqa: BLE001
        msg = _friendly_error(e)
        log.warning("[%s] 检索失败: %s", name, msg)
        return [], {"engine": name, "ok": False, "count": 0, "error": msg}


def score_results(results, keywords, query=""):
    """按关键词命中给每条结果打分并降序排序。
       规则: 标题命中 +3 / 条, 摘要命中 +1 / 条; 原始查询整串在标题里再 +5。
       keywords 为空时不改变顺序(保持各引擎原排序)。"""
    kws = [k.lower() for k in (keywords or []) if k and k.strip()]
    q = (query or "").strip().lower()
    if not kws and not q:
        return results

    for r in results:
        title = (r.title or "").lower()
        snippet = (r.snippet or "").lower()
        score = 0.0
        for kw in kws:
            if kw in title:
                score += 3.0
            if kw in snippet:
                score += 1.0
        # 原始查询整串命中标题, 强相关, 额外加权
        if q and q in title:
            score += 5.0
        r.score = round(score, 1)

    # 稳定排序: 高分在前; 同分保持原引擎顺序
    results.sort(key=lambda r: r.score, reverse=True)
    return results


def _norm_title_key(t: str) -> str:
    """标题归一化: 小写 + 去掉空白与标点(保留中英文数字), 用于跨大小写/标点去重。"""
    return re.sub(r"\W+", "", (t or "").lower(), flags=re.UNICODE)


def _dedupe_and_filter(results, ad_domains):
    """去广告 + 去重。去重键 = (归一化标题, 域名):
       同一域名下大小写/标点/空格不同的标题视为同一条; 不同域名的同名结果各自保留。
       同时按 域名+路径(忽略 query/fragment) 兜底, 拦截带不同跟踪参数的同一链接。
       注意: 百度/360/搜狗的结果是 link?url= 跳转链, 路径相同, 故不能单靠 URL 去重,
            必须结合归一化标题。"""
    seen_keys = set()
    seen_urls = set()
    out = []
    for r in results:
        if not r.title or _is_ad(r.title, r.url, r.snippet, ad_domains):
            continue
        p = urlparse(r.url)
        domain = p.netloc
        key = (_norm_title_key(r.title), domain)
        # 真实直链(非跳转中转)才用 URL 兜底去重, 避免把同域跳转链全误判为重复
        is_redirect = "/link" in p.path
        url_key = f"{domain}{p.path.rstrip('/')}" if not is_redirect else None
        if key in seen_keys or (url_key and url_key in seen_urls):
            continue
        seen_keys.add(key)
        if url_key:
            seen_urls.add(url_key)
        out.append(r)
    return out


async def search_all(client, query, engines=None, extra_ad_domains=None,
                     use_cache=True, keywords=None, with_status=False):
    """对所有(或指定)引擎并发检索, 聚合 + 过滤广告 + 去重 + 相关度排序。
       带 TTL 缓存: 相同 (查询, 引擎组合) 在 CACHE_TTL 秒内直接返回缓存。
       keywords: 用于相关度打分的扩展关键词(命中越多越靠前)。
       with_status=True 时返回 (results, statuses), statuses 为每引擎健康信息列表
         [{engine, ok, count, error}, ...](count 为去重前的原始命中数); 否则仅返回 results。
       返回的 results 按相关度降序。"""
    engines = engines or list(ENGINES.keys())
    valid_engines = [e for e in engines if e in ENGINES]

    # —— 缓存命中检查(key 与查询串和引擎组合绑定)——
    # 缓存值统一存 (results, statuses) 二元组, 按 with_status 决定返回形态。
    cache_key = (query.strip().lower(), tuple(sorted(valid_engines)))
    if use_cache:
        cached = _CACHE.get(cache_key)
        if cached is not None:
            results, statuses = cached
            log.info("[缓存命中] q=%s engines=%s -> %d 条",
                     query, valid_engines, len(results))
            return (results, statuses) if with_status else results

    ad_domains = set(DEFAULT_AD_DOMAINS)
    if extra_ad_domains:
        ad_domains |= set(extra_ad_domains)

    tasks = [_safe_search(name, ENGINES[name], client, query)
             for name in valid_engines]
    batches = await asyncio.gather(*tasks, return_exceptions=True)

    merged = []
    statuses = []
    for name, b in zip(valid_engines, batches):
        if isinstance(b, tuple):                 # 正常: (results, status)
            res, st = b
            merged.extend(res)
            statuses.append(st)
        else:                                    # gather 兜底: _safe_search 本不该抛
            err = _friendly_error(b) if isinstance(b, Exception) else "未知错误"
            statuses.append({"engine": name, "ok": False, "count": 0, "error": err})
    results = _dedupe_and_filter(merged, ad_domains)
    results = score_results(results, keywords, query)  # 相关度打分 + 降序

    if use_cache:
        _CACHE.set(cache_key, (results, statuses))  # 缓存结果 + 状态(已排好序)
    return (results, statuses) if with_status else results
