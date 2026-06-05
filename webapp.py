#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
webapp.py  —  Vibe-HotSpot 搜索网站 (公网可部署)
============================================================
一个"类搜索引擎"的网站: 用户输入关键词 -> LLM 整理/扩展关键词 ->
并发调用 Bing/百度/360/搜狗微信检索 -> 过滤广告 -> 聚合返回结果页。

复用 main.py 的 LLM 关键词扩展能力; 搜索逻辑在 search_engines.py。

本地运行:
    pip install -r requirements.txt
    uvicorn webapp:app --host 0.0.0.0 --port 8000
    浏览器打开 http://localhost:8000

公网部署: 见文末注释 / Dockerfile。
"""

import os
import time
import asyncio
import logging
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse

# 复用 main.py 的配置与能力(main.py 的主循环被 __main__ 守卫, import 安全)
from main import (expand_topic_to_keywords, LLM_ENABLED, collect_all,
                  build_markdown, keyword_hit, llm_summarize,
                  push_wecom, push_pushplus, push_wechat_mcp)
from search_engines import search_all, ENGINES, CACHE_TTL, ENGINE_MIN_INTERVAL
import config_store

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s [%(levelname)s] %(message)s",
                    datefmt="%H:%M:%S")
log = logging.getLogger("vibe-hotspot.web")

# ---------- Web 配置(从环境变量读取, 见 .env.example 第 8 节)----------
WEB_HOST = os.getenv("WEB_HOST", "0.0.0.0")
WEB_PORT = int(os.getenv("WEB_PORT", "8000"))
# 默认启用的搜索引擎(逗号分隔)
DEFAULT_ENGINES = [e.strip() for e in
                   os.getenv("SEARCH_ENGINES",
                             "bing,baidu,360,weixin,sogou,toutiao").split(",")
                   if e.strip()]
# 额外广告域名黑名单
EXTRA_AD_DOMAINS = [d.strip() for d in
                    os.getenv("AD_BLOCK_DOMAINS", "").split(",") if d.strip()]
# 首页"我的关注热点"缓存秒数(避免每次刷新都打热榜源)
HOTSPOT_CACHE_TTL = float(os.getenv("HOTSPOT_CACHE_TTL", "600"))
# 首页热点最多展示条数
HOTSPOT_MAX = int(os.getenv("HOTSPOT_MAX", "30"))

# 首页热点的内存缓存: {(关注词元组): (到期时间, 数据)}
_hotspot_cache = {}


# ---------- 应用生命周期: 共享一个 httpx 客户端(连接复用)----------
@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.client = httpx.AsyncClient(
        timeout=httpx.Timeout(20.0, connect=10.0), follow_redirects=True
    )
    log.info("Vibe-HotSpot 网站启动 | 引擎=%s | LLM扩展=%s",
             DEFAULT_ENGINES, "on" if LLM_ENABLED else "off")
    yield
    await app.state.client.aclose()


app = FastAPI(title="Vibe-HotSpot 搜索", lifespan=lifespan)


# ==================================================================
#  搜索 API:  GET /api/search?q=关键词&engines=bing,baidu&expand=1
# ==================================================================
@app.get("/api/search")
async def api_search(
    q: str = Query("", description="用户输入的关键词/主题"),
    engines: str = Query("", description="逗号分隔的引擎, 留空=用默认"),
    expand: int = Query(1, description="1=用LLM整理扩展关键词, 0=直接用原词"),
):
    q = (q or "").strip()
    if not q:
        return JSONResponse({"query": "", "keywords": [], "results": [],
                             "groups": {}, "error": "请输入关键词"})

    client = app.state.client
    engine_list = ([e.strip() for e in engines.split(",") if e.strip()]
                   or DEFAULT_ENGINES)

    # (1) LLM 整理/扩展关键词 —— 把用户输入整合为相关关键词, 用于展示 + 优化检索
    keywords = [q]
    if expand and LLM_ENABLED:
        try:
            keywords = await expand_topic_to_keywords(client, q) or [q]
        except Exception as e:  # noqa: BLE001
            log.warning("关键词扩展失败, 用原词: %s", e)
            keywords = [q]

    # 检索用的查询串: 原词为主, 拼接最相关的前几个扩展词以提升召回
    search_query = q
    if len(keywords) > 1:
        # 取前 3 个扩展词做 OR 扩展(过多会稀释相关性)
        extra = [k for k in keywords if k.lower() != q.lower()][:3]
        if extra:
            search_query = f"{q} " + " ".join(extra)

    # (2) 并发跨引擎检索 + 去广告 + 去重 + 按扩展关键词相关度排序
    results, engine_status = await search_all(client, search_query,
                                              engines=engine_list,
                                              extra_ad_domains=EXTRA_AD_DOMAINS,
                                              keywords=keywords,
                                              with_status=True)

    # (3) 按平台分组(网页 / 微信公众号 ...)
    groups = {}
    for r in results:
        groups.setdefault(r.platform, []).append(r.to_dict())

    return JSONResponse({
        "query": q,
        "search_query": search_query,
        "keywords": keywords,
        "engines": engine_list,
        "engine_status": engine_status,   # 每引擎健康: 命中数 / 失败原因, 供前端展示
        "total": len(results),
        "results": [r.to_dict() for r in results],
        "groups": groups,
    })


# ==================================================================
#  首页"我的关注热点": 采集热榜 -> 按关注词过滤 -> 去重分组
#  GET /api/hotspots?refresh=0
# ==================================================================
async def _collect_hotspots(client, follows):
    """采集全部热榜源 -> 按关注词过滤 -> 跨源去重 -> 取前 N 条。"""
    raw = await collect_all(client)
    seen_fp = set()
    items = []
    for it in raw:
        kw = keyword_hit(f"{it.title} {it.summary}", follows)
        if kw is None:
            continue
        if it.fingerprint in seen_fp:
            continue
        seen_fp.add(it.fingerprint)
        items.append({
            "source": it.source, "title": it.title, "url": it.url,
            "summary": it.summary, "keyword": kw,
        })
        if len(items) >= HOTSPOT_MAX:
            break
    return items


@app.get("/api/hotspots")
async def api_hotspots(refresh: int = Query(0, description="1=强制刷新, 忽略缓存")):
    follows = config_store.get_follow_keywords()
    cache_key = tuple(follows)
    now = time.time()

    if not refresh:
        hit = _hotspot_cache.get(cache_key)
        if hit and now < hit[0]:
            return JSONResponse({"keywords": follows, "cached": True,
                                 "total": len(hit[1]), "items": hit[1]})

    client = app.state.client
    try:
        items = await _collect_hotspots(client, follows)
    except Exception as e:  # noqa: BLE001
        log.warning("热点采集失败: %s", e)
        return JSONResponse({"keywords": follows, "cached": False,
                             "total": 0, "items": [], "error": str(e)})

    _hotspot_cache[cache_key] = (now + HOTSPOT_CACHE_TTL, items)
    return JSONResponse({"keywords": follows, "cached": False,
                         "total": len(items), "items": items})


# ==================================================================
#  配置读写:  GET /api/config   POST /api/config
# ==================================================================
@app.get("/api/config")
async def api_get_config():
    ps = config_store.get_push_settings()
    sched = config_store.get_schedule()
    return JSONResponse({
        "follow_keywords": config_store.get_follow_keywords(),
        "push_channel": ps["channel"],
        "wecom_webhook_url": ps["wecom_webhook_url"],
        "pushplus_token": ps["pushplus_token"],
        "push_mode": sched["mode"],
        "push_times": sched["push_times"],
        "poll_interval": sched["poll_interval"],
    })


@app.post("/api/config")
async def api_save_config(request: Request):
    body = await request.json()
    partial = {}
    if "follow_keywords" in body:
        partial["follow_keywords"] = config_store._split_keywords(
            body["follow_keywords"])
    for k in ("push_channel", "wecom_webhook_url", "pushplus_token",
              "wecom_webhook_key"):
        if k in body:
            partial[k] = (body[k] or "").strip()
    # 渠道合法性
    if partial.get("push_channel") and \
            partial["push_channel"] not in config_store.PUSH_CHANNELS:
        return JSONResponse({"ok": False, "error": "非法推送渠道"}, status_code=400)
    # —— 推送调度: 模式 / 定时点 / 轮询间隔 ——
    if "push_mode" in body:
        mode = (body["push_mode"] or "").strip().lower()
        if mode not in ("scheduled", "interval"):
            return JSONResponse({"ok": False, "error": "非法推送模式"}, status_code=400)
        partial["push_mode"] = mode
    if "push_times" in body:
        raw = body["push_times"]
        parsed = config_store._parse_times(raw)
        # 用户填了内容却一条都没解析出来 → 明确报错(不静默吞)
        provided = (raw if isinstance(raw, list)
                    else str(raw or "").replace("，", ",").split(","))
        if any(str(x).strip() for x in provided) and not parsed:
            return JSONResponse({"ok": False, "error": "时间格式应为 HH:MM"},
                                status_code=400)
        partial["push_times"] = parsed
    if "poll_interval" in body:
        try:
            partial["poll_interval"] = max(config_store.MIN_POLL_INTERVAL,
                                           int(body["poll_interval"]))
        except (ValueError, TypeError):
            return JSONResponse({"ok": False, "error": "轮询间隔须为整数秒"},
                                status_code=400)
    cfg = config_store.save_config(partial)
    _hotspot_cache.clear()  # 关注词可能变了, 清热点缓存
    return JSONResponse({"ok": True, "saved": cfg})


# ==================================================================
#  立即推送一次(测试微信是否通):  POST /api/push-now
# ==================================================================
@app.post("/api/push-now")
async def api_push_now():
    client = app.state.client
    follows = config_store.get_follow_keywords()
    items = await _collect_hotspots(client, follows)
    if not items:
        return JSONResponse({"ok": False, "error": "当前没有匹配关注词的热点"})
    # 组装 Markdown(复用推送格式: (item对象, 简介, 关键词))
    from main import HotItem
    hits = [(HotItem(d["source"], d["title"], d["url"], d["summary"]), d["keyword"])
            for d in items[:15]]
    # 与后台推送一致: 用 LLM 生成 1~2 句信息简介(LLM 关/失败时回退来源原文)
    summaries = await asyncio.gather(
        *(llm_summarize(client, hi) for hi, _ in hits)
    )
    triples = [(hi, summary, kw)
               for (hi, kw), summary in zip(hits, summaries)]
    markdown = build_markdown(triples)

    ps = config_store.get_push_settings()
    ch = ps["channel"]
    try:
        if ch == "wecom":
            await push_wecom(client, markdown,
                             webhook_url=ps["wecom_webhook_url"],
                             webhook_key=ps["wecom_webhook_key"])
        elif ch == "pushplus":
            await push_pushplus(client, markdown, token=ps["pushplus_token"])
        elif ch == "mcp":
            await push_wechat_mcp(markdown,
                                  webhook_url=ps["wecom_webhook_url"],
                                  webhook_key=ps["wecom_webhook_key"], force=True)
        else:
            return JSONResponse({"ok": False,
                                 "error": "推送渠道为 none, 请先在配置页选择渠道"})
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": f"推送出错: {e}"})
    return JSONResponse({"ok": True, "channel": ch, "pushed": len(triples)})


# ==================================================================
#  首页: 类搜索引擎的单页(内联 HTML + 原生 JS, 无需构建工具)
# ==================================================================
INDEX_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Vibe-HotSpot 全网热点搜索</title>
<style>
  :root { --brand:#3b6cf6; --bg:#f7f8fa; --card:#fff; --muted:#888; }
  * { box-sizing:border-box; }
  body { margin:0; font-family:-apple-system,"Segoe UI","Microsoft YaHei",sans-serif;
         background:var(--bg); color:#222; }
  .wrap { max-width:760px; margin:0 auto; padding:24px 16px 60px; }
  .logo { text-align:center; margin:48px 0 20px; position:relative; }
  .cfg-link { position:absolute; right:0; top:0; font-size:13px; color:var(--brand);
        text-decoration:none; background:#eef2ff; padding:6px 12px; border-radius:16px; }
  .hotspots { margin:8px 0 18px; }
  .hs-head { display:flex; align-items:center; justify-content:space-between; margin-bottom:8px; }
  .hs-head .t { font-size:15px; font-weight:600; border-left:4px solid #ff6a00; padding-left:8px; }
  .hs-head .r { font-size:12px; color:var(--muted); cursor:pointer; }
  .hs-item { background:#fff; border:1px solid #eee; border-radius:8px;
        padding:9px 12px; margin-bottom:7px; }
  .hs-item a { color:#1a4fc4; text-decoration:none; font-size:14px; font-weight:600; }
  .hs-item a:hover { text-decoration:underline; }
  .hs-item .hs-src { font-size:11px; color:#fff; background:#ff6a00;
        border-radius:4px; padding:1px 6px; margin-right:6px; }
  .hs-item .hs-kw { font-size:11px; color:#ff6a00; margin-left:6px; }
  .hs-empty { color:var(--muted); font-size:13px; padding:10px 0; }
  .logo h1 { font-size:34px; margin:0; letter-spacing:1px; }
  .logo h1 span { color:var(--brand); }
  .logo p { color:var(--muted); margin:6px 0 0; font-size:14px; }
  .searchbar { display:flex; gap:8px; }
  .searchbar input { flex:1; padding:14px 18px; font-size:16px; border:1px solid #ddd;
        border-radius:24px; outline:none; box-shadow:0 2px 8px rgba(0,0,0,.04); }
  .searchbar input:focus { border-color:var(--brand); }
  .searchbar button { padding:0 26px; font-size:16px; color:#fff; background:var(--brand);
        border:none; border-radius:24px; cursor:pointer; }
  .searchbar button:disabled { opacity:.6; cursor:not-allowed; }
  .opts { display:flex; gap:14px; flex-wrap:wrap; margin:12px 4px; font-size:13px; color:#555;}
  .opts label { cursor:pointer; user-select:none; }
  .chips { margin:14px 0; display:flex; flex-wrap:wrap; gap:8px; }
  .chip { background:#eef2ff; color:var(--brand); padding:4px 10px; border-radius:14px;
        font-size:12px; cursor:pointer; }
  .meta { color:var(--muted); font-size:13px; margin:10px 0; }
  .engstat { display:flex; flex-wrap:wrap; gap:6px; margin:8px 0 4px; }
  .estat { font-size:12px; padding:2px 9px; border-radius:12px; border:1px solid transparent; }
  .estat.ok { background:#eafaf0; color:#0a8f4d; border-color:#bfe9cf; }
  .estat.bad { background:#fdedec; color:#c0392b; border-color:#f5c6c0; }
  .estat .why { opacity:.85; }
  .group-title { margin:22px 0 8px; font-size:15px; font-weight:600;
        border-left:4px solid var(--brand); padding-left:8px; }
  .item { background:var(--card); border:1px solid #eee; border-radius:10px;
        padding:12px 14px; margin-bottom:10px; }
  .item a.title { color:#1a4fc4; font-size:16px; text-decoration:none; font-weight:600; }
  .item a.title:hover { text-decoration:underline; }
  .item .src { font-size:12px; color:#fff; background:var(--brand);
        border-radius:4px; padding:1px 7px; margin-left:8px; }
  .item .src.wx { background:#07c160; }
  .item .rel { font-size:12px; color:#e67e22; margin-left:8px; }
  .item .snip { color:#555; font-size:13px; margin:6px 0 0; line-height:1.5; }
  .item .url { color:#0a8f4d; font-size:12px; margin-top:4px; word-break:break-all; }
  .empty { text-align:center; color:var(--muted); padding:40px 0; }
  .spin { text-align:center; padding:30px; color:var(--muted); }
</style>
</head>
<body>
<div class="wrap">
  <div class="logo">
    <a href="/config" class="cfg-link">⚙ 推送配置</a>
    <h1>Vibe<span>HotSpot</span></h1>
    <p>全网热点聚合搜索 · 输入关键词，自动整理 · 跨平台 · 去广告</p>
  </div>

  <div id="hotspots" class="hotspots"></div>

  <div class="searchbar">
    <input id="q" placeholder="输入你关注的关键词或主题，如：AI创业融资" autofocus>
    <button id="go" onclick="doSearch()">搜索</button>
  </div>

  <div class="opts">
    <label><input type="checkbox" id="expand" checked> 智能整理关键词(LLM扩展)</label>
    <label><input type="checkbox" class="eng" value="bing" checked> Bing</label>
    <label><input type="checkbox" class="eng" value="baidu" checked> 百度</label>
    <label><input type="checkbox" class="eng" value="360" checked> 360</label>
    <label><input type="checkbox" class="eng" value="weixin" checked> 微信公众号</label>
    <label><input type="checkbox" class="eng" value="sogou" checked> 搜狗</label>
    <label><input type="checkbox" class="eng" value="toutiao" checked> 头条</label>
    <label><input type="checkbox" class="eng" value="shenma"> 神马</label>
    <label><input type="checkbox" class="eng" value="ddg"> DuckDuckGo</label>
  </div>

  <div id="chips" class="chips"></div>
  <div id="engstat" class="engstat"></div>
  <div id="meta" class="meta"></div>
  <div id="results"></div>
</div>

<script>
const $ = (s) => document.querySelector(s);

document.addEventListener('keydown', (e) => {
  if (e.key === 'Enter' && document.activeElement === $('#q')) doSearch();
});

function selectedEngines() {
  return [...document.querySelectorAll('.eng:checked')].map(c => c.value).join(',');
}

async function doSearch() {
  const q = $('#q').value.trim();
  if (!q) return;
  const btn = $('#go'); btn.disabled = true; btn.textContent = '搜索中…';
  $('#results').innerHTML = '<div class="spin">⏳ 正在跨平台检索并过滤广告…</div>';
  $('#chips').innerHTML = ''; $('#meta').textContent = ''; $('#engstat').innerHTML = '';
  try {
    const params = new URLSearchParams({
      q, engines: selectedEngines(), expand: $('#expand').checked ? 1 : 0,
    });
    const res = await fetch('/api/search?' + params.toString());
    const data = await res.json();
    render(data);
  } catch (err) {
    $('#results').innerHTML = '<div class="empty">检索失败：' + err + '</div>';
  } finally {
    btn.disabled = false; btn.textContent = '搜索';
  }
}

function render(data) {
  // 关键词 chips
  if (data.keywords && data.keywords.length > 1) {
    $('#chips').innerHTML = data.keywords.map(k =>
      `<span class="chip" onclick="$('#q').value='${k.replace(/'/g,"")}';doSearch()">${k}</span>`
    ).join('');
  }
  $('#meta').textContent =
    `关键词「${data.query}」 · 实际检索「${data.search_query||data.query}」 · 共 ${data.total||0} 条 · 引擎: ${(data.engines||[]).join('/')}`;

  // 每引擎健康状态: 命中数(绿) / 失败原因(红), 让"某引擎没结果"的原因一目了然
  renderEngineStatus(data.engine_status || []);

  const groups = data.groups || {};
  const order = ['网页', '微信公众号'];
  const keys = Object.keys(groups).sort((a,b)=> (order.indexOf(a)+99)-(order.indexOf(b)+99));
  if (!keys.length) { $('#results').innerHTML = '<div class="empty">没有找到相关内容，换个关键词试试～</div>'; return; }

  let html = '';
  for (const g of keys) {
    html += `<div class="group-title">${g} (${groups[g].length})</div>`;
    for (const it of groups[g]) {
      const wx = it.platform === '微信公众号' ? ' wx' : '';
      const rel = it.score > 0 ? `<span class="rel">相关度 ${it.score}</span>` : '';
      html += `<div class="item">
        <a class="title" href="${it.url}" target="_blank" rel="noopener">${esc(it.title)}</a>
        <span class="src${wx}">${it.engine}</span>${rel}
        ${it.snippet ? `<div class="snip">${esc(it.snippet)}</div>` : ''}
        <div class="url">${esc(it.url)}</div>
      </div>`;
    }
  }
  $('#results').innerHTML = html;
}

function esc(s){ return (s||'').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }

// 引擎 code -> 展示名
const ENG_NAME = { bing:'Bing', baidu:'百度', '360':'360', weixin:'微信公众号',
  sogou:'搜狗', toutiao:'头条', shenma:'神马', ddg:'DuckDuckGo' };

// 渲染每引擎健康状态条: 成功显示命中数, 失败显示中文原因(反爬/超时等)
function renderEngineStatus(list) {
  const box = $('#engstat');
  if (!list || !list.length) { box.innerHTML = ''; return; }
  box.innerHTML = list.map(s => {
    const name = ENG_NAME[s.engine] || s.engine;
    if (s.ok) return `<span class="estat ok">${esc(name)} ✓ ${s.count}</span>`;
    return `<span class="estat bad">${esc(name)} ✗ <span class="why">${esc(s.error||'失败')}</span></span>`;
  }).join('');
}

// ===== 我的关注热点 feed =====
async function loadHotspots(refresh) {
  const box = $('#hotspots');
  box.innerHTML = '<div class="hs-head"><span class="t">📌 我的关注热点</span></div>'
                + '<div class="hs-empty">⏳ 正在按你的关注采集热点…</div>';
  try {
    const res = await fetch('/api/hotspots' + (refresh ? '?refresh=1' : ''));
    const data = await res.json();
    const kw = (data.keywords||[]).join('、') || '未设置（展示全部）';
    let html = `<div class="hs-head"><span class="t">📌 我的关注热点</span>`
             + `<span class="r" onclick="loadHotspots(1)">关注: ${esc(kw)} · 点此刷新 ⟳</span></div>`;
    const items = data.items || [];
    if (!items.length) {
      html += `<div class="hs-empty">暂无匹配「${esc(kw)}」的热点。去 <a href="/config">配置页</a> 调整关注词，或稍后再看。</div>`;
    } else {
      for (const it of items) {
        html += `<div class="hs-item">
          <span class="hs-src">${esc(it.source)}</span>
          <a href="${esc(it.url)}" target="_blank" rel="noopener">${esc(it.title)}</a>
          <span class="hs-kw">#${esc(it.keyword)}</span>
        </div>`;
      }
    }
    box.innerHTML = html;
  } catch (err) {
    box.innerHTML = '<div class="hs-empty">热点加载失败：' + esc(''+err) + '</div>';
  }
}
loadHotspots(0);  // 进页面即加载
</script>
</body>
</html>"""


@app.get("/", response_class=HTMLResponse)
async def index():
    return INDEX_HTML


# ==================================================================
#  配置页 /config : 关注主题 + 微信推送渠道/密钥
# ==================================================================
CONFIG_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Vibe-HotSpot 推送配置</title>
<style>
  :root { --brand:#3b6cf6; --bg:#f7f8fa; }
  body { margin:0; font-family:-apple-system,"Segoe UI","Microsoft YaHei",sans-serif;
         background:var(--bg); color:#222; }
  .wrap { max-width:600px; margin:0 auto; padding:30px 18px 60px; }
  h1 { font-size:24px; } h1 span { color:var(--brand); }
  a.back { font-size:13px; color:var(--brand); text-decoration:none; }
  .card { background:#fff; border:1px solid #eee; border-radius:12px; padding:20px; margin-top:16px; }
  label.f { display:block; font-weight:600; margin:16px 0 6px; font-size:14px; }
  .hint { color:#888; font-size:12px; font-weight:400; margin-left:6px; }
  input[type=text], textarea { width:100%; padding:10px 12px; border:1px solid #ddd;
        border-radius:8px; font-size:14px; outline:none; }
  input:focus, textarea:focus { border-color:var(--brand); }
  textarea { min-height:60px; resize:vertical; }
  .radios { display:flex; flex-wrap:wrap; gap:14px; margin-top:6px; }
  .radios label { font-size:14px; cursor:pointer; }
  .row { margin-top:4px; }
  .btns { margin-top:22px; display:flex; gap:10px; }
  button { padding:11px 22px; font-size:15px; border:none; border-radius:8px; cursor:pointer; }
  .save { background:var(--brand); color:#fff; }
  .test { background:#07c160; color:#fff; }
  #msg { margin-top:14px; font-size:14px; }
  .ok { color:#0a8f4d; } .err { color:#d33; }
  .ch-box { display:none; margin-top:10px; }
  .sched-box { display:none; margin-top:10px; }
  .num { width:90px; padding:8px 10px; border:1px solid #ddd; border-radius:8px; font-size:14px; }
  .tchip { display:inline-flex; align-items:center; gap:6px; margin:0 8px 8px 0; }
  .tchip input[type=time] { padding:8px 10px; border:1px solid #ddd; border-radius:8px; font-size:14px; }
  .tchip .x { cursor:pointer; color:#d33; font-size:18px; line-height:1; border:none; background:none; padding:0 2px; }
  .addt { background:#eef2ff; color:var(--brand); padding:8px 14px; font-size:14px; border:1px solid #dbe3ff; border-radius:8px; cursor:pointer; }
</style>
</head>
<body>
<div class="wrap">
  <a class="back" href="/">← 返回首页</a>
  <h1>Vibe<span>HotSpot</span> · 推送配置</h1>

  <div class="card">
    <label class="f">关注主题 / 关键词<span class="hint">逗号分隔，热点与推送都按这些词过滤</span></label>
    <textarea id="follow" placeholder="AI, 大模型, 融资, 新能源"></textarea>

    <label class="f">推送渠道</label>
    <div class="radios">
      <label><input type="radio" name="ch" value="wecom"> 企业微信(推荐·不过期)</label>
      <label><input type="radio" name="ch" value="pushplus"> PushPlus(个人微信)</label>
      <label><input type="radio" name="ch" value="mcp"> MCP(企业微信)</label>
      <label><input type="radio" name="ch" value="none"> 关闭</label>
    </div>

    <div class="ch-box" data-for="wecom mcp">
      <label class="f">企业微信 Webhook URL<span class="hint">群机器人地址，含 ?key=</span></label>
      <input type="text" id="wecom" placeholder="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=xxx">
    </div>
    <div class="ch-box" data-for="pushplus">
      <label class="f">PushPlus Token<span class="hint">pushplus.plus 扫码登录获取</span></label>
      <input type="text" id="pushplus" placeholder="你的 pushplus token">
    </div>

    <label class="f">推送时间<span class="hint">什么时候推。保存后下一轮自动生效，无需重启</span></label>
    <div class="radios">
      <label><input type="radio" name="mode" value="interval"> 间隔轮询</label>
      <label><input type="radio" name="mode" value="scheduled"> 每日定时</label>
    </div>

    <div class="sched-box" data-mode="interval">
      <div class="row">每 <input type="number" id="interval" min="1" step="1" class="num"> 分钟推送一次
        <span class="hint">最低 1 分钟；太频繁易触发各源限流</span></div>
    </div>
    <div class="sched-box" data-mode="scheduled">
      <div id="times"></div>
      <button type="button" class="addt" onclick="addTime()">＋ 添加时间点</button>
      <div class="row"><span class="hint">每天到点各推一次，如 08:00 / 12:30 / 20:00</span></div>
    </div>

    <div class="btns">
      <button class="save" onclick="save()">保存配置</button>
      <button class="test" onclick="pushNow()">立即推送测试</button>
    </div>
    <div id="msg"></div>
  </div>
</div>

<script>
const $ = (s) => document.querySelector(s);
function curChannel(){ const r=document.querySelector('input[name=ch]:checked'); return r?r.value:'none'; }
function syncBoxes(){
  const ch=curChannel();
  document.querySelectorAll('.ch-box').forEach(b=>{
    b.style.display = b.dataset.for.split(' ').includes(ch) ? 'block':'none';
  });
}
document.querySelectorAll('input[name=ch]').forEach(r=>r.addEventListener('change',syncBoxes));

// —— 推送时间: 模式切换 + 定时点 chips ——
function curMode(){ const r=document.querySelector('input[name=mode]:checked'); return r?r.value:'interval'; }
function syncSchedule(){
  const m=curMode();
  document.querySelectorAll('.sched-box').forEach(b=>{
    b.style.display = b.dataset.mode===m ? 'block':'none';
  });
}
document.querySelectorAll('input[name=mode]').forEach(r=>r.addEventListener('change',syncSchedule));

function makeTimeChip(val){
  const div=document.createElement('div'); div.className='tchip';
  div.innerHTML=`<input type="time"><button type="button" class="x" title="删除">×</button>`;
  div.querySelector('input').value=val||'';
  div.querySelector('.x').addEventListener('click',()=>div.remove());
  return div;
}
function renderTimes(list){
  const box=$('#times'); box.innerHTML='';
  (list&&list.length?list:['']).forEach(t=>box.appendChild(makeTimeChip(t)));
}
function addTime(){ $('#times').appendChild(makeTimeChip('')); }
function collectTimes(){
  return [...document.querySelectorAll('#times input[type=time]')]
           .map(i=>i.value.trim()).filter(Boolean);
}

async function load(){
  const d = await (await fetch('/api/config')).json();
  $('#follow').value = (d.follow_keywords||[]).join(', ');
  const ch = d.push_channel || 'none';
  const r = document.querySelector(`input[name=ch][value="${ch}"]`); if(r) r.checked=true;
  $('#wecom').value = d.wecom_webhook_url || '';
  $('#pushplus').value = d.pushplus_token || '';
  // 调度
  const mode = d.push_mode || 'interval';
  const mr = document.querySelector(`input[name=mode][value="${mode}"]`); if(mr) mr.checked=true;
  $('#interval').value = Math.max(1, Math.round((d.poll_interval||600)/60));  // 秒→分钟
  renderTimes(d.push_times||[]);
  syncBoxes(); syncSchedule();
}
load();

function payload(){
  return { follow_keywords: $('#follow').value, push_channel: curChannel(),
           wecom_webhook_url: $('#wecom').value.trim(), pushplus_token: $('#pushplus').value.trim(),
           push_mode: curMode(), push_times: collectTimes(),
           poll_interval: Math.max(1, parseInt($('#interval').value)||10) * 60 };  // 分钟→秒
}
async function save(){
  const m=$('#msg'); m.className=''; m.textContent='保存中…';
  try{
    const res = await fetch('/api/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload())});
    const d = await res.json();
    if(d.ok){ m.className='ok'; m.textContent='✓ 已保存。下一轮推送即生效，首页热点已按新关注刷新。'; }
    else { m.className='err'; m.textContent='✗ '+(d.error||'保存失败'); }
  }catch(e){ m.className='err'; m.textContent='✗ '+e; }
}
async function pushNow(){
  const m=$('#msg'); m.className=''; m.textContent='正在采集并推送…(首次较慢)';
  await save();  // 先存再推
  try{
    const res = await fetch('/api/push-now',{method:'POST'});
    const d = await res.json();
    if(d.ok){ m.className='ok'; m.textContent=`✓ 已通过 ${d.channel} 推送 ${d.pushed} 条，去微信查看。`; }
    else { m.className='err'; m.textContent='✗ '+(d.error||'推送失败'); }
  }catch(e){ m.className='err'; m.textContent='✗ '+e; }
}
</script>
</body>
</html>"""


@app.get("/config", response_class=HTMLResponse)
async def config_page():
    return CONFIG_HTML


@app.get("/healthz")
async def healthz():
    return {"ok": True, "engines": list(ENGINES.keys()),
            "cache_ttl_sec": CACHE_TTL, "engine_min_interval_sec": ENGINE_MIN_INTERVAL}


# ------------------------------------------------------------------
#  直接 `python webapp.py` 也能起服务(等价于 uvicorn webapp:app)
# ------------------------------------------------------------------
if __name__ == "__main__":
    import uvicorn
    uvicorn.run("webapp:app", host=WEB_HOST, port=WEB_PORT, reload=False)

# ============================================================
#  公网部署提示:
#  1) 反向代理 + HTTPS(强烈建议): 用 Caddy 一行配置自动签证书:
#       example.com { reverse_proxy 127.0.0.1:8000 }
#     或 Nginx proxy_pass 到 127.0.0.1:8000。
#  2) 进程守护: 用 systemd / supervisor / pm2, 或直接 Docker(见 Dockerfile)。
#  3) 反爬: 公网高频会被百度/搜狗封, 建议配代理池 + 给各引擎降频/加缓存。
#  4) 一键托管: Render / Railway / Fly.io 直接部署本仓库即可。
# ============================================================
