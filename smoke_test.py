#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
smoke_test.py  —  VibeRadar 冒烟/回归测试(零额外依赖, 不用 pytest)
============================================================
目的: 改版/重构后 30 秒内确认"核心没坏"。分两层:

  默认(离线)  python smoke_test.py
     不联网。覆盖: 模块可导入、每个 parse_* 对内置 HTML 样本能正确抽取、
     去广告/去重/相关度打分、引擎错误翻译、main 工具函数、config_store 读写往返。
     ⭐ SERP 解析器最易随搜索引擎改版而失效, 这些样本就是它们的"金标准"。

  联网      python smoke_test.py --live
     额外真打一遍各搜索引擎与各热点源, 逐个报告命中/失败原因(不做断言, 只体检,
     因为反爬/区域屏蔽导致的失败属环境问题, 不应判测试不通过)。

退出码: 0=全过, 1=有断言失败。CI 里跑离线层即可。
"""

import sys
import os
import json
import asyncio
import tempfile
import traceback

# Windows 控制台默认 GBK, 无法直接打印 ✓/✗ 等字符; 强制 stdout 用 UTF-8
try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:  # noqa: BLE001  (老版本 Python / 已重定向的流)
    pass

# 让脚本在任意工作目录下都能 import 同目录模块
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

_PASS = 0
_FAIL = 0
_FAILED_NAMES = []


def check(name: str, cond: bool, detail: str = ""):
    """一条断言。cond 为真记通过, 否则记失败并打印 detail。"""
    global _PASS, _FAIL
    if cond:
        _PASS += 1
        print(f"  ✓ {name}")
    else:
        _FAIL += 1
        _FAILED_NAMES.append(name)
        print(f"  ✗ {name}" + (f"  -> {detail}" if detail else ""))


def section(title: str):
    print(f"\n=== {title} ===")


# ==================================================================
#  HTML 样本(贴合各 parse_* 的 CSS 选择器, 改版导致选择器失配时这里会先红)
# ==================================================================
BING_HTML = """
<ol id="b_results">
  <li class="b_algo"><h2><a href="https://ex.com/a">必应标题A</a></h2>
      <div class="b_caption"><p>必应摘要A</p></div></li>
  <li class="b_ad"><h2><a href="https://ad.example.com/x">广告位</a></h2></li>
  <li class="b_algo"><h2><a href="https://ex.com/b">必应标题B</a></h2>
      <p>必应摘要B</p></li>
</ol>"""

BAIDU_HTML = """
<div class="result c-container" srcid="1"><h3><a href="http://www.baidu.com/link?url=AAA">百度标题A</a></h3>
     <div class="c-abstract">百度摘要A</div></div>
<div class="result-op"><h3><a href="/s?wd=relsearch">相关搜索(应被过滤)</a></h3></div>
<div class="result c-container" srcid="2"><h3><a href="http://www.baidu.com/link?url=BBB">百度标题B</a></h3>
     <div class="c-abstract">百度摘要B</div></div>"""

SO360_HTML = """
<ul>
  <li class="res-list"><h3><a href="https://ex.com/360a">360标题A</a></h3>
      <p class="res-desc">360摘要A</p></li>
  <li class="res-list"><h3><a href="https://ex.com/360b">360标题B</a></h3>
      <p>360摘要B</p></li>
</ul>"""

SOGOU_WX_HTML = """
<ul class="news-list">
  <li><div class="txt-box"><h3><a href="/link?url=WX1">公众号文章A</a></h3>
      <p class="txt-info">微信摘要A</p></div>
      <div class="s-p"><a class="account">某公众号</a></div></li>
</ul>"""

SOGOU_WEB_HTML = """
<div class="results">
  <div class="vrwrap"><h3><a href="/link?url=SG1">搜狗网页A</a></h3>
       <div class="str-text-info">搜狗摘要A</div></div>
  <div class="rb"><h3><a href="https://ex.com/sg2">搜狗网页B</a></h3>
       <div class="ft">搜狗摘要B</div></div>
</div>"""

TOUTIAO_HTML = """
<div class="s-result">
  <div class="result-content"><div class="title-text">头条资讯标题A</div>
       <a href="https://so.toutiao.com/search/jump?url=https%3A%2F%2Fex.com%2Ftt1">go</a>
       <p class="abstract-text">头条摘要A</p></div>
  <div class="result-content"><a class="cs-title" href="https://ex.com/tt2">头条资讯标题B</a>
       <p>头条摘要B</p></div>
</div>"""

SHENMA_HTML = """
<div class="c-result"><a href="https://ex.com/sm1">神马标题A长一点</a><p>神马摘要A</p></div>
<li class="c-container"><a href="https://ex.com/sm2">神马标题B长一点</a><p>神马摘要B</p></li>
<div class="c-result"><a href="https://ex.com/x">短</a></div>
"""

DDG_HTML = """
<div class="result web-result">
  <a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fex.com%2Fddg1">DDG标题A</a>
  <div class="result__snippet">DDG摘要A</div>
</div>"""

DDG_LITE_HTML = """
<table>
  <tr><td><a class="result-link" href="https://ex.com/lite1">Lite标题A</a></td></tr>
  <tr><td class="result-snippet">Lite摘要A</td></tr>
</table>"""

RSS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
  <item><title>RSS 热点 &amp; 测试</title><link>https://ex.com/rss1</link>
        <description>&lt;p&gt;带HTML的摘要&lt;/p&gt;</description></item>
  <item><title>第二条</title><link>https://ex.com/rss2</link><description>纯文本摘要</description></item>
</channel></rss>"""


def test_imports():
    section("模块可导入")
    import search_engines  # noqa: F401
    check("import search_engines", True)
    import main  # noqa: F401
    check("import main", True)
    import config_store  # noqa: F401
    check("import config_store", True)
    import webapp  # noqa: F401
    check("import webapp", True)


def test_parsers():
    section("SERP 解析器(对内置 HTML 样本)")
    import search_engines as se

    b = se.parse_bing(BING_HTML)
    check("bing 抽到2条且广告未混入", len(b) == 2, f"got {len(b)}")
    check("bing 标题+摘要正确",
          b and b[0][1] == "必应标题A" and b[0][3] == "必应摘要A",
          str(b[:1]))

    bd = se.parse_baidu(BAIDU_HTML)
    check("baidu 抽到2条(相关搜索被过滤)", len(bd) == 2, f"got {len(bd)}")
    check("baidu 标题/摘要正确",
          bd and bd[0][1] == "百度标题A" and bd[0][3] == "百度摘要A", str(bd[:1]))

    s3 = se.parse_360(SO360_HTML)
    check("360 抽到2条", len(s3) == 2, f"got {len(s3)}")
    check("360 摘要兜底(.res-desc / p)",
          s3 and s3[0][3] == "360摘要A" and s3[1][3] == "360摘要B", str(s3))

    wx = se.parse_sogou_weixin(SOGOU_WX_HTML)
    check("搜狗微信 抽到1条", len(wx) == 1, f"got {len(wx)}")
    check("搜狗微信 平台标记=微信公众号 且补全跳转域名",
          wx and wx[0][0] == "微信公众号"
          and wx[0][2].startswith("https://weixin.sogou.com/link"), str(wx[:1]))
    check("搜狗微信 摘要带公众号名前缀",
          wx and "某公众号" in wx[0][3], str(wx[:1]))

    sg = se.parse_sogou_web(SOGOU_WEB_HTML)
    check("搜狗网页 抽到2条", len(sg) == 2, f"got {len(sg)}")
    check("搜狗网页 相对跳转链补全域名",
          sg and sg[0][2].startswith("https://www.sogou.com/link"), str(sg[:1]))

    tt = se.parse_toutiao(TOUTIAO_HTML)
    check("头条 抽到2条", len(tt) == 2, f"got {len(tt)}")
    check("头条 jump 跳转链解出真实URL",
          tt and tt[0][2] == "https://ex.com/tt1", str(tt[:1]))

    sm = se.parse_shenma(SHENMA_HTML)
    check("神马 抽到2条(短标题被过滤)", len(sm) == 2, f"got {len(sm)}")

    dg = se.parse_ddg(DDG_HTML)
    check("ddg(html版式) 抽到1条且 uddg 解码",
          len(dg) == 1 and dg[0][2] == "https://ex.com/ddg1", str(dg))
    dl = se.parse_ddg(DDG_LITE_HTML)
    check("ddg(lite版式兜底) 抽到1条+摘要",
          len(dl) == 1 and dl[0][1] == "Lite标题A" and dl[0][3] == "Lite摘要A", str(dl))


def test_filtering_scoring():
    section("去广告 / 去重 / 相关度打分")
    import search_engines as se
    R = se.SearchResult

    check("_is_ad: 文案含'广告'判为广告",
          se._is_ad("超值广告位", "https://ex.com", "", se.DEFAULT_AD_DOMAINS))
    check("_is_ad: 正常内容不误杀",
          not se._is_ad("AI 融资新闻", "https://baike.baidu.com/x", "正文",
                        se.DEFAULT_AD_DOMAINS))
    check("_is_ad: 域名边界匹配(baike.baidu.com 不被 e.baidu.com 误杀)",
          not se._is_ad("百科", "https://baike.baidu.com/item", "",
                        se.DEFAULT_AD_DOMAINS))

    dup = [
        R("bing", "网页", "AI 融资!", "https://a.com/1", "s"),
        R("360", "网页", "ai融资", "https://a.com/1", "s"),   # 同标题同域 -> 去重
        R("baidu", "网页", "别的新闻", "https://b.com/2", "s"),
    ]
    out = se._dedupe_and_filter(dup, se.DEFAULT_AD_DOMAINS)
    check("去重: 同域归一化同标题只留一条", len(out) == 2, f"got {len(out)}")

    scored = se.score_results(
        [R("bing", "网页", "无关内容", "https://x.com", "x"),
         R("bing", "网页", "AI 大模型融资", "https://y.com", "关于AI融资")],
        keywords=["AI", "融资"], query="AI融资")
    check("打分: 命中关键词的排在前面",
          scored and scored[0].score >= scored[-1].score
          and scored[0].title == "AI 大模型融资", str([(s.title, s.score) for s in scored]))


def test_error_translation():
    section("引擎错误翻译(_friendly_error)")
    import search_engines as se
    import httpx
    msg = se._friendly_error(httpx.ConnectTimeout("timed out"))
    check("ConnectTimeout -> 中文'连接超时/不可达'", "连接" in msg or "不可达" in msg, msg)
    msg2 = se._friendly_error(RuntimeError("神马 触发反爬验证(需 Cookie/降频/代理)"))
    check("反爬提示原样透出", "反爬" in msg2, msg2)
    msg3 = se._friendly_error(Exception(""))
    check("空异常退回类型名(不为空)", bool(msg3), repr(msg3))


def test_search_all_status():
    section("search_all 状态汇总(离线, mock 引擎)")
    import search_engines as se
    import httpx

    async def good(client, query, limit=30):
        return [se.SearchResult("mockok", "网页", "标题", "https://ok.com/1", "s")]

    async def bad(client, query, limit=30):
        raise httpx.ConnectTimeout("x")

    orig = se.ENGINES.copy()
    try:
        se.ENGINES.clear()
        se.ENGINES.update({"mockok": good, "mockbad": bad})
        results, status = asyncio.run(se.search_all(
            None, "q", engines=["mockok", "mockbad"],
            use_cache=False, with_status=True))
        by = {s["engine"]: s for s in status}
        check("with_status 返回每引擎状态", len(status) == 2, str(status))
        check("成功引擎 ok=True 且 count>0",
              by.get("mockok", {}).get("ok") and by["mockok"]["count"] >= 1, str(by))
        check("失败引擎 ok=False 且有中文原因",
              by.get("mockbad", {}).get("ok") is False and by["mockbad"]["error"],
              str(by))
        check("results 只含成功引擎结果", len(results) == 1, f"got {len(results)}")
    finally:
        se.ENGINES.clear()
        se.ENGINES.update(orig)


def test_main_helpers():
    section("main 工具函数")
    import main

    check("normalize_title 跨大小写/标点归一",
          main.normalize_title("AI 融资!") == main.normalize_title("ai融资"))

    check("keyword_hit 命中返回该词",
          main.keyword_hit("关于AI融资的新闻", ["AI", "新能源"]) == "ai")
    check("keyword_hit 未命中返回 None",
          main.keyword_hit("无关内容", ["AI"]) is None)
    check("keyword_hit 空关键词视为全量命中",
          main.keyword_hit("任意", []) == "*")

    a = main.HotItem("src1", "AI 融资!", "https://a.com")
    b = main.HotItem("src2", "ai融资", "https://b.com")
    check("HotItem 指纹跨来源识别同一热点(不含 source)",
          a.fingerprint == b.fingerprint, f"{a.fingerprint} vs {b.fingerprint}")
    empty = main.HotItem("s", "", "https://X.com/Y")
    check("HotItem 空标题退化为小写链接指纹",
          empty.fingerprint == "https://x.com/y", empty.fingerprint)

    rss = main._parse_rss(RSS_XML, "测试源")
    check("_parse_rss 解析2条", len(rss) == 2, f"got {len(rss)}")
    check("_parse_rss 反转义实体 & 去HTML标签",
          rss and rss[0].title == "RSS 热点 & 测试"
          and "<p>" not in rss[0].summary, str([(r.title, r.summary) for r in rss]))


def test_config_store_roundtrip():
    section("config_store 读写往返(临时文件, 不动真实配置)")
    import importlib
    fd, path = tempfile.mkstemp(suffix=".json", prefix="vibe_cfg_")
    os.close(fd)
    os.environ["USER_CONFIG_FILE"] = path
    try:
        import config_store
        importlib.reload(config_store)  # 让 CONFIG_FILE 指向临时文件

        config_store.save_config({
            "follow_keywords": ["AI", "安全", "AI"],   # 含重复, 应去重
            "push_channel": "wecom",
            "push_mode": "scheduled",
            "push_times": ["8:0", "20:00", "08:00"],   # 含需补零/重复, 应规整
            "poll_interval": 5,                         # 低于下限, 应被抬到 MIN
        })

        kws = config_store.get_follow_keywords()
        check("follow_keywords 去重", kws == ["AI", "安全"], str(kws))

        sched = config_store.get_schedule()
        check("push_times 补零+去重+排序",
              sched["push_times"] == ["08:00", "20:00"], str(sched["push_times"]))
        check("poll_interval 抬到下限",
              sched["poll_interval"] == config_store.MIN_POLL_INTERVAL,
              str(sched["poll_interval"]))
        check("mode=scheduled(有时间点)", sched["mode"] == "scheduled", str(sched))

        ps = config_store.get_push_settings()
        check("push_channel 读回 wecom", ps["channel"] == "wecom", str(ps))

        # 损坏文件应安全回落空配置, 不抛
        with open(path, "w", encoding="utf-8") as f:
            f.write("{ not valid json ")
        check("损坏 JSON 安全回落", config_store.load_config() == {})
    finally:
        os.environ.pop("USER_CONFIG_FILE", None)
        try:
            os.remove(path)
        except OSError:
            pass


# ==================================================================
#  联网体检(仅 --live): 不做断言, 只逐个真打报告命中/失败原因
# ==================================================================
async def _live():
    import httpx
    import search_engines as se
    import main

    section("[LIVE] 各搜索引擎真打体检")
    async with httpx.AsyncClient(timeout=20, follow_redirects=True) as c:
        _, status = await se.search_all(c, "AI", use_cache=False, with_status=True)
        for s in status:
            tag = "✓" if s["ok"] else "✗"
            extra = f"命中 {s['count']}" if s["ok"] else f"原因: {s['error']}"
            print(f"  {tag} {s['engine']:8} {extra}")

    section("[LIVE] 各热点源真打体检")
    async with httpx.AsyncClient(timeout=20, follow_redirects=True) as c:
        for fn in main.SOURCES:
            label = fn.__name__.replace("fetch_", "")
            try:
                items = await fn(c)
                print(f"  ✓ {label:14} 采集 {len(items)} 条")
            except Exception as e:  # noqa: BLE001
                print(f"  ✗ {label:14} 失败: {type(e).__name__}: {str(e)[:50]}")


def main_run():
    live = "--live" in sys.argv
    print("VibeRadar 冒烟测试" + ("(含联网体检)" if live else "(离线)"))

    offline_tests = [
        test_imports, test_parsers, test_filtering_scoring,
        test_error_translation, test_search_all_status,
        test_main_helpers, test_config_store_roundtrip,
    ]
    for t in offline_tests:
        try:
            t()
        except Exception as e:  # noqa: BLE001
            global _FAIL
            _FAIL += 1
            _FAILED_NAMES.append(t.__name__ + "(异常)")
            print(f"  ✗ {t.__name__} 抛异常: {e}")
            traceback.print_exc()

    if live:
        try:
            asyncio.run(_live())
        except Exception as e:  # noqa: BLE001
            print(f"  [LIVE] 体检过程异常: {e}")

    print(f"\n{'='*40}")
    print(f"通过 {_PASS} · 失败 {_FAIL}")
    if _FAILED_NAMES:
        print("失败项: " + ", ".join(_FAILED_NAMES))
    print("=" * 40)
    sys.exit(1 if _FAIL else 0)


if __name__ == "__main__":
    main_run()
