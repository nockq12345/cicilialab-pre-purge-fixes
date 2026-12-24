# -*- coding: utf-8 -*-
"""真实时间感：纯函数，把盘上的时间戳换算成她每拍能读到的事实。

设计边界：
  - 只输出客观时间事实（现在几点、距某件事多久），不写“你应该想他/你很久没见他了”。
  - 所有计算先统一转成本地 aware datetime，展示也用本地时间。
  - 兼容两种时间戳：带 Z/偏移量的（插件写入）和本地 naive 的（wt_live）。
"""
from datetime import datetime

LOCAL_TZ = datetime.now().astimezone().tzinfo


def now_local():
    return datetime.now().astimezone()


def parse_ts(value):
    """把任意时间戳解析成本地 aware datetime；失败返回 None。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=LOCAL_TZ)
        return dt.astimezone(LOCAL_TZ)
    if isinstance(value, (int, float)):
        if value != value:  # NaN
            return None
        sec = float(value)
        if abs(sec) > 1e11:
            sec = sec / 1000.0
        return datetime.fromtimestamp(sec, tz=LOCAL_TZ).astimezone(LOCAL_TZ)
    s = str(value).strip()
    if not s:
        return None
    try:
        if s.endswith(("Z", "z")):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=LOCAL_TZ)
        return dt.astimezone(LOCAL_TZ)
    except Exception:
        return None


def day_phase(hour):
    h = int(hour) % 24
    if 0 <= h < 5:
        return "凌晨"
    if 5 <= h < 8:
        return "清晨"
    if 8 <= h < 12:
        return "上午"
    if 12 <= h < 14:
        return "中午"
    if 14 <= h < 18:
        return "下午"
    if 18 <= h < 20:
        return "傍晚"
    if 20 <= h < 23:
        return "夜里"
    return "深夜"


def fmt_gap(seconds):
    """把秒数说成人话；只描述长短，不做情绪判断。"""
    try:
        s = float(seconds)
    except Exception:
        return ""
    if s != s:  # NaN
        return ""
    if s < 0:
        s = 0.0
    if s < 5:
        return "刚刚"
    if s < 60:
        return "%d 秒" % int(round(s))
    if s < 3600:
        m = int(s // 60)
        sec = int(s % 60)
        return "%d 分 %d 秒" % (m, sec) if sec else "%d 分钟" % m
    if s < 86400:
        h = int(s // 3600)
        m = int((s % 3600) // 60)
        return "%d 小时 %d 分" % (h, m) if m else "%d 小时" % h
    d = int(s // 86400)
    h = int((s % 86400) // 3600)
    return "%d 天 %d 小时" % (d, h) if h else "%d 天" % d


def fmt_clock(value, now=None):
    """对话历史里的短时间：同一天只 HH:MM，更早带日期。"""
    dt = parse_ts(value)
    if not dt:
        return ""
    n = parse_ts(now) or now_local()
    if dt.date() == n.date():
        return dt.strftime("%H:%M")
    if dt.year == n.year:
        return dt.strftime("%m-%d %H:%M")
    return dt.strftime("%Y-%m-%d %H:%M")


WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def fmt_now(value=None):
    dt = parse_ts(value) or now_local()
    return "%s %s %s，%s" % (
        dt.strftime("%Y-%m-%d"),
        WEEKDAYS[dt.weekday()],
        dt.strftime("%H:%M"),
        day_phase(dt.hour),
    )


def time_block(now=None, anchors=None):
    """返回 1~2 行带括号的时间事实，直接拼进 user prompt。"""
    dt = parse_ts(now) or now_local()
    lines = ["（现在：%s。）" % fmt_now(dt)]
    parts = []
    for key, label in (
        ("his", "距他上一句话"),
        ("tick", "距你上一拍"),
        ("proactive", "距你上次主动开口"),
    ):
        t = parse_ts((anchors or {}).get(key))
        if not t:
            continue
        gap = dt.timestamp() - t.timestamp()
        if gap < -120:  # 未来时间（时钟漂移/异常），不写
            continue
        parts.append("%s %s" % (label, fmt_gap(gap)))
    if parts:
        lines.append("（时间线：%s。）" % "；".join(parts))
    return "\n".join(lines)
