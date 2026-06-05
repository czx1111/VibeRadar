# VibeRadar 🔥

> 全网热点实时监控 + 类搜索引擎聚合网站。输入你关注的关键词，LLM 自动整理扩展，跨平台（Bing / 百度 / 360 / 微信公众号）检索，去广告、去重、按相关度排序，并可定时推送到手机。

一个轻量、单机即可跑的 Python 工具，包含两个互补能力：

| 能力 | 入口 | 说明 |
|---|---|---|
| 🔎 **搜索网站** | `webapp.py` | 公网可部署的网页：搜索 + 首页「我的关注热点」+ 网页配置推送 |
| 📲 **定时推送** | `main.py` | 后台轮询热点榜单，命中关注主题就推到 Telegram / 企业微信 / PushDeer / PushPlus |

二者共用同一套 LLM 关键词扩展与配置。

---

## ✨ 功能亮点

- **🧠 LLM 智能关键词扩展** — 输入一个主题（如"AI创业融资"），LLM 自动扩展为 12-20 个相关关键词，大幅提升召回率
- **🔎 跨平台聚合搜索** — Bing / 百度 / 360 / 搜狗网页 / 头条 / 微信公众号（+神马/DuckDuckGo 可选）一键检索，翻页抓取更多结果，去广告去重，按相关度评分排序
- **📌 首页「我的关注热点」** — 进首页即按你配置的关注词聚合全网热榜，与推送内容一致，带缓存
- **⚙ 网页配置页** — 在 `/config` 直接配置关注主题与微信推送渠道/密钥，免改 `.env`，下一轮推送即生效
- **📡 多源热点采集** — HackerNews / Linux.do / 微博热搜 / 百度热搜 / Google 趋势 / RSSHub（必应·知乎·B站·抖音·36氪…）/ 微信公众号 RSS
- **💬 LLM 信息简介** — 每条命中热点自动生成 1~2 句（≤80 字）内容简介，点开推送链接前就知道这条大概讲了什么；LLM 关闭/失败时回退来源原文，保证每条都有说明
- **📲 多渠道推送** — Telegram / 企业微信群机器人 / PushDeer / PushPlus（个人微信）/ MCP 推送，按需选择
- **🔄 智能去重** — 跨来源指纹去重 + JSON 持久化 + TTL 过期自动淘汰，同一热点不重复推送
- **⏰ 灵活调度** — 支持固定间隔轮询或多时间点定时推送（如早中晚各一次）
- **🛡️ 反封策略** — 单引擎隔离降级 / TTL 缓存 / 每引擎限速 + 随机抖动，公网部署也不易被封

---

## 目录结构

```
VibeRadar/
├── webapp.py          # FastAPI 搜索网站（首页热点 + 搜索 + 配置页 + API）
├── search_engines.py  # 搜索引擎抓取层：8 引擎 SERP + 翻页 + 去广告/缓存/限速/排序
├── main.py            # 后台推送流水线：多源采集 → 关键词过滤 → LLM 提炼 → 推送
├── config_store.py    # 运行时配置存储（网页可改，JSON > .env > 默认）
├── requirements.txt   # Python 依赖
├── .env.example       # 配置模板（复制为 .env 使用）
├── Dockerfile         # 容器化部署
└── README.md
```

---

## 快速开始（本地）

```bash
# 1. 安装依赖（建议先建虚拟环境）
python -m venv .venv
# Windows:
.venv\Scripts\activate
# Linux/macOS:
source .venv/bin/activate

pip install -r requirements.txt

# 2. 配置：复制模板并填写密钥
cp .env.example .env
#   至少填 LLM_API_KEY（用于关键词整理 / 摘要）；推送渠道按需填

# 3a. 启动搜索网站
uvicorn webapp:app --host 0.0.0.0 --port 8000
#   浏览器打开 http://localhost:8000

# 3b. （可选）另开终端跑后台推送
python main.py                              # 持续轮询
python main.py --once                        # 只跑一轮（适合 cron）
python main.py --once --topic "AI创业融资"   # 无人值守指定主题
```

> Python 3.10+。Windows 下用 `bash`/Git Bash 时路径用正斜杠。

---

## 搜索网站怎么用

1. 打开首页，顶部「📌 我的关注热点」会按你配置的关注词自动聚合全网热榜（与推送内容一致，可点「刷新」强制更新）。
2. 在搜索框输入关键词或主题，如 `AI创业融资`，勾选引擎（Bing / 百度 / 360 / 微信公众号 / 搜狗 / 头条，神马/DDG 可选）与「智能整理关键词」。
3. 回车搜索 → 结果按平台分组，每条带来源引擎标签与**相关度**评分，已自动过滤广告。
4. 右上角「⚙ 推送配置」进入 `/config`：填关注主题、选推送渠道（企业微信/PushPlus/MCP/关闭）、填微信密钥、选**推送时间**（「间隔轮询·每 N 分钟」或「每日定时·多个时间点」），可点「立即推送测试」验证是否通。**保存后下一轮推送即生效，无需重启。**

**工作流程**：用户输入 → LLM 把输入整理扩展成一组相关关键词（展示为可点击 chips）→ 并发抓取各引擎 SERP（默认每引擎翻 2 页）→ 过滤广告/去重 → 按关键词命中相关度排序 → 返回。

接口一览：

```
GET  /api/search?q=AI创业融资&engines=bing,baidu,360,weixin,sogou,toutiao&expand=1
GET  /api/hotspots?refresh=0    # 首页「我的关注热点」(按配置的关注词过滤热榜)
GET  /api/config                # 读取当前配置
POST /api/config                # 保存配置(关注词/渠道/密钥)
POST /api/push-now              # 用当前配置立即推送一次(测试微信)
GET  /healthz                   # 健康检查，回显引擎/缓存/限速配置
```

### 配置优先级与 `user_config.json`

网页配置页保存到 `user_config.json`（路径由 `USER_CONFIG_FILE` 配置）。可在网页改的项：关注词（`follow_keywords`）、推送渠道与密钥（`push_channel`/`wecom_webhook_url`/`pushplus_token`）、**推送时间**（`push_mode`=`scheduled`/`interval`、`push_times`、`poll_interval`）。取值优先级：

```
user_config.json  >  .env 环境变量  >  内置默认
```

`main.py` **每轮重读**关注词、推送渠道与**推送调度**，所以在网页改了配置（包括改推送时间/间隔），下一轮推送自动生效——不必重启进程。`.env` 仍作为兜底（首次未配置时使用）。

---

## 后台推送怎么用

`main.py` 启动时会**交互式提示输入关注主题**，用 LLM 扩展成关键词组，然后按调度模式运行：

**间隔轮询模式**（默认）：每隔 `POLL_INTERVAL` 秒采集一次

**定时推送模式**：在 `.env` 的 `DAILY_PUSH_TIME` 指定时间点（如 `08:00,12:30,20:00`），到点自动采集推送

每轮流水线：并发采集 HackerNews / Linux.do / 微博热搜 / 百度热搜 / Google趋势 / RSSHub（必应·知乎·B站…）/ 微信公众号 RSS → 命中关键词的内容用 LLM 生成 1~2 句信息简介 → 组装 Markdown → 推送到已配置渠道。内置 JSON 去重，不会重复推送同一条。

无终端（cron / Docker）下不会卡在输入，自动用 `.env` 的 `KEYWORDS` 或 `--topic` 传入的主题。

---

## 配置项速查（`.env`）

### 1. 监控关键词

| 变量 | 作用 |
|---|---|
| `KEYWORDS` | 兜底默认关键词（交互输入主题会覆盖它），逗号分隔 |

### 2. LLM 配置

| 变量 | 作用 |
|---|---|
| `LLM_BASE_URL` | LLM 接口地址（OpenAI 兼容，Gemini/DeepSeek/硅基流动等通用） |
| `LLM_API_KEY` | LLM API 密钥 |
| `LLM_MODEL` | 模型名称，默认 `gpt-4o-mini` |
| `LLM_ENABLED` | `true`/`false`，关掉则跳过 LLM（省钱，关键词不扩展、摘要用原简介） |

常见 LLM 服务地址示例：
- OpenAI: `https://api.openai.com/v1`
- DeepSeek: `https://api.deepseek.com/v1`
- Gemini (OpenAI兼容): `https://generativelanguage.googleapis.com/v1beta/openai`

### 3. 推送渠道（按需填写，留空停用）

| 变量 | 作用 |
|---|---|
| `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` | Telegram Bot 推送 |
| `WECOM_WEBHOOK_URL` | 企业微信群机器人（完整 Webhook 地址，★推荐，key 永不过期★） |
| `WECOM_WEBHOOK_KEY` | 企业微信群机器人（仅填 key 段，与上面的 URL 二选一） |
| `PUSHDEER_KEY` | PushDeer 推送 |
| `PUSHPLUS_TOKEN` | PushPlus 推送到个人微信（token 会过期，长期建议用企业微信） |
| `WECHAT_MCP_ENABLED` | 通过 MCP 推送企业微信（需 `pip install mcp` + 系统装 `uvx`） |

### 4. 搜索引擎热点

| 变量 | 作用 |
|---|---|
| `GOOGLE_TRENDS_GEO` | Google 趋势地区代码：`US`=美国, `HK`=香港, `TW`=台湾, `JP`=日本 |

### 5. RSSHub 万能订阅

| 变量 | 作用 |
|---|---|
| `RSSHUB_BASE` | RSSHub 实例地址，默认公共实例 `https://rsshub.app`（建议自建更稳） |
| `RSSHUB_ROUTES` | RSSHub 路由列表，格式 `显示名\|路由`，逗号分隔 |

常用路由示例：
- `/bing/daily-news` — 必应每日新闻
- `/zhihu/hotlist` — 知乎热榜
- `/bilibili/popular/all` — B站综合热门
- `/douyin/hot` — 抖音热点榜
- `/36kr/hot-list` — 36氪热榜

### 6. 第三方 RSS（含微信公众号）

| 变量 | 作用 |
|---|---|
| `EXTRA_RSS` | 任意完整 RSS 地址，格式 `显示名\|完整URL`，逗号分隔 |

微信公众号需经中转生成 RSS，推荐：
- [wechat2rss](https://github.com/ttttmr/wechat2rss)
- [WeRSS](https://github.com/cp0204/wewe-rss)

### 7. 搜索网站（webapp.py）

| 变量 | 作用 |
|---|---|
| `WEB_HOST` / `WEB_PORT` | 监听地址与端口，默认 `0.0.0.0:8000` |
| `SEARCH_ENGINES` | 默认启用的引擎，可选 `bing,baidu,360,weixin` |
| `AD_BLOCK_DOMAINS` | 额外广告域名黑名单（逗号分隔） |
| `CACHE_TTL` | 搜索结果缓存秒数（默认 300 = 5 分钟） |
| `ENGINE_MIN_INTERVAL` | 同一引擎两次请求最小间隔秒数（默认 2.0） |

### 8. 运行参数（后台推送 main.py）

| 变量 | 作用 |
|---|---|
| `POLL_INTERVAL` | 轮询间隔秒数（默认 600 = 10 分钟） |
| `DAILY_PUSH_TIME` | 每日定时推送时刻，逗号分隔（如 `08:00,12:30,20:00`），留空=轮询模式 |
| `MAX_PUSH_PER_ROUND` | 单轮最多推送条数（默认 10，防刷屏） |
| `SEEN_DB_FILE` | 去重记录文件（默认 `seen.json`） |
| `SEEN_MAX` | 去重库最多保留条数（默认 5000，超出淘汰最旧的） |
| `SEEN_TTL_DAYS` | 去重过期天数（默认 7，同一热点过期后再上热搜可再推送；0=永不过期） |

**改频率**：网站防封看 `CACHE_TTL` / `ENGINE_MIN_INTERVAL`；推送看 `POLL_INTERVAL` / `DAILY_PUSH_TIME`。
**改 LLM 密钥**：`LLM_API_KEY`。

---

## 公网部署

### 方式一：Docker（推荐）

```bash
# 构建镜像
docker build -t vibe-hotspot .

# 启动搜索网站
docker run -d --name vibe-hotspot -p 8000:8000 --env-file .env vibe-hotspot

# 后台推送如需运行，另起一个容器：
docker run -d --name vibe-push --env-file .env vibe-hotspot python main.py
```

### 方式二：直接 uvicorn + 进程守护

```bash
uvicorn webapp:app --host 0.0.0.0 --port 8000
# 用 systemd / supervisor / pm2 守护进程
```

### HTTPS（强烈建议）

前面挂一层反向代理自动签证书，最省事用 **Caddy**：

```
example.com {
    reverse_proxy 127.0.0.1:8000
}
```

或 Nginx `proxy_pass http://127.0.0.1:8000;`。也可直接部署到 Render / Railway / Fly.io。

---

## 调参与防封建议（重要）

SERP 抓取（百度/360/搜狗微信尤甚）有反爬，公网高频访问会触发验证码或封 IP。代码已做隔离降级（单引擎失败不影响其它）、TTL 缓存、每引擎限速 + 随机抖动。进一步建议：

- **被封频繁** → `ENGINE_MIN_INTERVAL` 调到 `4`，`CACHE_TTL` 调到 `600`
- **要更实时** → `CACHE_TTL` 调小（如 `120`），被封风险随之上升
- **微信公众号**走搜狗微信，反爬最严，必要时配 Cookie / 降频。更稳的方式是自建 [wechat2rss](https://github.com/ttttmr/wechat2rss) / [WeRSS](https://github.com/cp0204/wewe-rss)，把生成的 RSS 填入 `EXTRA_RSS`
- **长期稳定** → 加**代理池**；想一劳永逸可把 `search_engines.py` 的引擎换成官方 API（Serper.dev / Brave），接口已抽象，改动很小

---

## 已知限制

- **缓存/限速是单进程内存级**。若用多 worker（`uvicorn --workers N`）或多容器，各进程各有一份，防封效果打折——届时需换 **Redis** 做共享缓存 + 分布式限速。
- **SERP 的 HTML class 会被各搜索引擎不定期改版**，解析器（`search_engines.py` 里 `parse_*` 的 CSS 选择器）可能需要随之维护。
- 百度结果链接为 `/link?url=` 跳转链，可正常点击，但不是最终真实 URL。

---

## 维护指引（改代码时看这里）

| 想做的事 | 改哪里 |
|---|---|
| 加/删搜索引擎 | `search_engines.py` 的 `ENGINES` 字典 + 写一个 `search_xxx` |
| 调搜索结果解析规则 | `search_engines.py` 的 `parse_xxx` 里的 CSS 选择器 |
| 改广告判定 | `search_engines.py` 的 `_is_ad` / `DEFAULT_AD_DOMAINS` / `AD_TEXT_HINTS` |
| 改相关度算法 | `search_engines.py` 的 `score_results` |
| 加/删推送数据源 | `main.py` 的 `SOURCES` 列表 |
| 加推送渠道 | `main.py` 的 `push_*` 函数 + `push_all` |
| 改网站页面 | `webapp.py` 的 `INDEX_HTML` |

---

## 技术栈

| 组件 | 技术 |
|---|---|
| Web 框架 | FastAPI + Uvicorn |
| HTTP 客户端 | httpx（异步，全项目统一） |
| HTML 解析 | BeautifulSoup4 + lxml |
| LLM 接口 | OpenAI 兼容格式（支持 OpenAI / DeepSeek / Gemini 等） |
| 配置管理 | python-dotenv（`.env` 文件） |
| 容器化 | Docker（Python 3.11-slim） |
| MCP 集成 | mcp SDK（可选，企业微信推送） |

---

## License

MIT
