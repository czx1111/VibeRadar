#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
config_store.py  —  运行时用户配置(网页可改, 不必重启)
============================================================
把"关注主题 / 推送渠道 / 微信密钥"持久化到一个 JSON 文件(默认 user_config.json),
供 webapp.py(网页配置页)写入、main.py(推送流水线)每轮读取。

取值优先级:  user_config.json  >  .env 环境变量  >  内置默认
这样: 改 .env 仍有效(作兜底); 网页上改了配置则立即覆盖, 下一轮推送即生效。
"""

import os
import json
import logging

from dotenv import load_dotenv

load_dotenv()  # 兜底层: 读 .env
log = logging.getLogger("vibe-hotspot.config")

CONFIG_FILE = os.getenv("USER_CONFIG_FILE", "user_config.json")

# 允许的推送渠道
PUSH_CHANNELS = ("wecom", "pushplus", "mcp", "none")

# 推送调度默认轮询间隔(秒)
DEFAULT_POLL_INTERVAL = 600
# 轮询间隔下限(秒): 防止网页误填成高频, 触发各源限流/封禁
MIN_POLL_INTERVAL = 60


def _env(key: str, default: str = "") -> str:
    return os.getenv(key, default).strip()


def load_config() -> dict:
    """读取 JSON 配置; 文件不存在/损坏则返回空 dict(全部回落 .env)。"""
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}
    except Exception as e:  # noqa: BLE001
        log.warning("[配置] 读取 %s 失败: %s", CONFIG_FILE, e)
        return {}


def save_config(partial: dict) -> dict:
    """合并写入(只覆盖传入的键), 返回合并后的完整配置。"""
    cfg = load_config()
    for k, v in (partial or {}).items():
        cfg[k] = v
    try:
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        log.info("[配置] 已保存到 %s", CONFIG_FILE)
    except Exception as e:  # noqa: BLE001
        log.warning("[配置] 写入 %s 失败: %s", CONFIG_FILE, e)
    return cfg


def _split_keywords(raw) -> list:
    """把字符串/列表统一成去重后的关键词列表(逗号/中文逗号都拆)。"""
    items = raw if isinstance(raw, list) else [raw]
    out = []
    for chunk in items:
        for k in str(chunk or "").replace("，", ",").split(","):
            k = k.strip()
            if k and k not in out:
                out.append(k)
    return out


def get_follow_keywords() -> list:
    """关注关键词: JSON 的 follow_keywords > .env 的 KEYWORDS。"""
    cfg = load_config()
    if cfg.get("follow_keywords"):
        return _split_keywords(cfg["follow_keywords"])
    return _split_keywords(_env("KEYWORDS"))


def get_push_settings() -> dict:
    """推送设置(渠道 + 各密钥), JSON 优先, 逐项回落 .env。"""
    cfg = load_config()

    channel = (cfg.get("push_channel") or "").strip().lower()
    if channel not in PUSH_CHANNELS:
        # .env 没有显式渠道概念: 按已配置的密钥推断一个默认渠道
        if _env("WECOM_WEBHOOK_URL") or _env("WECOM_WEBHOOK_KEY"):
            channel = "wecom"
        elif _env("PUSHPLUS_TOKEN"):
            channel = "pushplus"
        elif _env("WECHAT_MCP_ENABLED", "false").lower() == "true":
            channel = "mcp"
        else:
            channel = "none"

    return {
        "channel": channel,
        "wecom_webhook_url": (cfg.get("wecom_webhook_url")
                              or _env("WECOM_WEBHOOK_URL")),
        "wecom_webhook_key": (cfg.get("wecom_webhook_key")
                              or _env("WECOM_WEBHOOK_KEY")),
        "pushplus_token": cfg.get("pushplus_token") or _env("PUSHPLUS_TOKEN"),
    }


def _parse_times(raw) -> list:
    """把字符串/列表统一成排序去重的 ['HH:MM', ...]; 非法项丢弃。
       接受 '08:00,12:30' / ['08:00','12:30'] / '8:0'(补零) 等。"""
    items = raw if isinstance(raw, list) else str(raw or "").replace("，", ",").split(",")
    out = []
    for t in items:
        t = str(t).strip()
        if not t:
            continue
        try:
            h, m = (int(x) for x in t.split(":"))
        except ValueError:
            continue
        if 0 <= h <= 23 and 0 <= m <= 59:
            hhmm = f"{h:02d}:{m:02d}"
            if hhmm not in out:
                out.append(hhmm)
    return sorted(out)


def get_schedule() -> dict:
    """推送调度设置, JSON 优先, 逐项回落 .env, 返回 effective 模式。
       键: mode('scheduled'|'interval') / push_times(list[HH:MM]) / poll_interval(秒)。
       规则: 标注 scheduled 但没有任何时间点时退化为 interval, 避免主循环空转。"""
    cfg = load_config()

    # 定时点: JSON 的 push_times > .env 的 DAILY_PUSH_TIME
    times = (_parse_times(cfg["push_times"]) if "push_times" in cfg
             else _parse_times(_env("DAILY_PUSH_TIME")))

    # 轮询间隔(秒): JSON 的 poll_interval > .env 的 POLL_INTERVAL > 默认; 有下限
    try:
        interval = int(cfg.get("poll_interval") or _env("POLL_INTERVAL")
                       or DEFAULT_POLL_INTERVAL)
    except (ValueError, TypeError):
        interval = DEFAULT_POLL_INTERVAL
    interval = max(MIN_POLL_INTERVAL, interval)

    mode = (cfg.get("push_mode") or "").strip().lower()
    if mode not in ("scheduled", "interval"):
        # 未显式指定: 沿用 .env 语义 —— 配了定时点即定时模式, 否则间隔轮询
        mode = "scheduled" if times else "interval"
    if mode == "scheduled" and not times:
        mode = "interval"  # 防空转

    return {"mode": mode, "push_times": times, "poll_interval": interval}
