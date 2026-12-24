# -*- coding: utf-8 -*-
"""陪他玩战雷 —— 她的大脑（本地 :8813）

三件事：
  1. 看：随机 18~45 秒截一次全屏 → 云视觉模型给一句客观描述
  2. 想：把「画面 + 最近聊过什么 + 她最近说过什么」交给 DSH（q4-abl + companion-state）
         她自己决定：说一句，或者沉默（输出 SILENT 就什么都不做）
  3. 说：云端 TTS（7899 voxtral，用参考音克隆）合成 → 存 wav → 推给桌宠窗播放

接口：
  POST /talk   {"text": "他打的字或语音转写"}   他跟她说话（必回）
  POST /look   {"force": true}                  强制看一次
  GET  /live?since=N                            桌宠窗轮询新事件
  GET  /audio/<name>.wav                        音频
  GET  /state                                   自检

用法：
  python -I _brain.py
  python -I _brain.py --interval-min 8 --interval-max 20 --reflect-every 2 --no-tts
"""
import argparse, base64, io, json, os, random, re, shutil, subprocess, sys, threading, time, urllib.request, uuid
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
import hashlib, unicodedata
# ★ 2026-12-20（6.0 形态转换，主管定 A）：把回放壳换回生产形态。
#   候选版原来靠 `import port` + `COMPANION_REPLAY` 守卫 + 环境变量 HOME 才跑得起来，
#   那是隔离层的壳，不是生产方式。这里恢复生产的写法：
#     · 无守卫、无 port、HOME/DSH_HOME 写死；
#     · 外发不再经过测试 authority 记账，直接落 state/wt_live.jsonl（say 里真推）；
#     · 同一拍不重发只保留 TALK_SEQ 序号比对（主管定），不再引入 reserve/prepare/commit。
HOME = Path(r"D:\xunlian\wt_home")
STATE = HOME / "state"
TTSD = STATE / "tts"
STATE.mkdir(parents=True, exist_ok=True)
TTSD.mkdir(parents=True, exist_ok=True)
LIVE = STATE / "wt_live.jsonl"
SHOT = STATE / "_shot.jpg"

DSH_HOME = Path(r"D:\xunlian\dsh_home")
DSH_BIN = r"C:\Users\nockq\AppData\Roaming\npm\node_modules\@deepseek-ai\dsh\lib\bin.js"
VISION_URL = "http://127.0.0.1:7899/v1/chat/completions"
TTS_URL = "http://127.0.0.1:7899/v1/audio/speech"
VISION_MODEL = "deepseek-v4-1-flash-1017"
TTS_MODEL = "voxtral-mini-tts-3"
BREEZE_URL = "https://api.breeze.blue/v1/text-to-speech"
BREEZE_KEY = "brz_wYBxlHJFBZ7kyrnFsAg80MMshw9MS73D"
BREEZE_VOICE = "voc_56hu4dmrp6yr"
TTS_MODE = "breeze"
SAPI_VOICE = "Microsoft Huihui Desktop"
SAPI_RATE = 0
REF_WAV = Path(r"F:\bot\tts-fabric\ref_midiexiang.wav")

OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)

LEAD_JSON = DSH_HOME / "state" / "lead.json"
LEAD_MEMORY = DSH_HOME / "state" / "lead-memory.json"
PROACTIVE_REPLY_WINDOW_SEC = 120  # 与插件 PROACTIVE_REPLY_WINDOW_MS 保持一致


# ★ 第 2 段（2026-12-15）：P 矩阵 → tick 路由（纯函数在 _tick_route.py，加载失败退回旧节奏）
def _load_tick_route():
    try:
        import importlib.util as _ilu
        _sp = _ilu.spec_from_file_location("_tick_route", str(HOME / "_tick_route.py"))
        _m = _ilu.module_from_spec(_sp)
        _sp.loader.exec_module(_m)
        return _m
    except Exception:
        return None


_TICK_ROUTE = _load_tick_route()


# ★ 2026-12-15 时间感：纯函数在 _time_sense.py；失败时退回原来的「现在几点」行
def _load_time_sense():
    try:
        import importlib.util as _ilu
        _sp = _ilu.spec_from_file_location("_time_sense", str(HOME / "_time_sense.py"))
        _m = _ilu.module_from_spec(_sp)
        _sp.loader.exec_module(_m)
        return _m
    except Exception:
        return None


_TS = _load_time_sense()


# ★ 2026-12-16 娱乐：B站视频执行器（搜索/下载/ASR/抽帧），懒加载
def _load_bili_watch():
    try:
        import importlib.util as _ilu
        _sp = _ilu.spec_from_file_location("_bili_watch", str(HOME / "_bili_watch.py"))
        _m = _ilu.module_from_spec(_sp)
        _sp.loader.exec_module(_m)
        return _m
    except Exception:
        return None


_BILI = _load_bili_watch()


def _now_local():
    if _TS is not None:
        return _TS.now_local()
    return datetime.now().astimezone()


def _parse_ts(value):
    if _TS is not None:
        return _TS.parse_ts(value)
    return None


def _fmt_clock(value, now=None):
    if _TS is not None:
        return _TS.fmt_clock(value, now)
    return ""


def _fmt_now_simple(now=None):
    dt = now or _now_local()
    return dt.strftime("%Y-%m-%d %H:%M")


def _time_block(now, anchors):
    if _TS is not None:
        base = _TS.time_block(now, anchors)
    else:
        base = "（现在：%s。）" % _fmt_now_simple(now)
    # ★ 2026-12-16：重启后若检测到长时间停机，把这条客观事实只注入下一拍 prompt 一次。
    note = OFFLINE_NOTE[0]
    if note:
        OFFLINE_NOTE[0] = ""
        base += "\n（%s）" % note
    # ★ 2026-12-18（任务 C）：拍说明放在频道标识之后、时间事实之后，
    #   不抢第一行（插件靠第一行的「他刚跟你说 / 你一个人待着 / 直接发消息」认拍）。
    if TICK_HINT_ON[0]:
        base += "\n" + _rhythm_hint()
    return base


def _rhythm_hint() -> str:
    """只给实际间隔与预计节奏，不编造下一拍的具体时刻。"""
    try:
        scale = _p_rhythm_scale()
    except Exception:
        scale = 1.0
    if _TS is not None and hasattr(_TS, "tick_rhythm"):
        try:
            return _TS.tick_rhythm(_now_local(), dict(TIME_ANCHORS), scale)
        except Exception:
            pass
    return "（一拍 = 一次醒来。这一拍只做眼前这件事；下一拍多久来不精确，只看节奏。）"


LOCK = threading.Lock()          # 同一时刻只允许一个 DSH 调用
TALK_WAIT = [0]                  # 正在等/处理被动说话的数量（>0 时主动开口让路）
TALK_SEQ = [0]                   # 被动说话序号（主动过程中来了新的一句就作废主动结果）
# ★ 2026-12-18（任务 A）：真实对话 / 主动发言 / 内部念头三类分开存。
#   CONV      真实对话轮（他那句 + 她那句），第一轮仍按 12 条消息 = 6 轮封顶；落 conv.jsonl
#   PROACTIVE 她自己主动开口的话（look），不进 CONV，但保留「他接的是哪一句」
#   THOUGHTS  内部念头，只在 reflect 里以主题标签出现，不全文回灌、不写长期记忆
CONV = []                        # [{seq, at, his, his_at, her, her_at, her_kind}]
CONV_MAX_TURNS = 6               # 6 轮 = 12 条真实对话消息（本轮不扩到 24 条）
CONV_FILE = STATE / "conv.jsonl"
PROACTIVE = []                   # [{id, seq, at, text, reply_to, status}]
PROACTIVE_FILE = STATE / "proactive.jsonl"
SAID = []                        # 她最近说出口的话（防重复；含 talk 与 look）
SAID_TS = []                     # 与 SAID 平行的时间（本地 aware datetime）
SAID_KIND = []                   # 与 SAID 平行的来源（talk / look）
THOUGHTS = []                    # 她最近静默想过的念头（只做主题线索）
THOUGHTS_TS = []                 # 与 THOUGHTS 平行的时间
USER_SEQ = [0]                   # 用户消息编号（与 lead.json 的 wt_seq 对齐）
TICK_NO = [0]                    # 当前拍编号（跨重启递增，用于计划/进度引用）
PROGRESS = []                    # 短期处理进度（任务 B）
PROGRESS_FILE = STATE / "progress.json"
PROGRESS_MAX = 40
PLAN = [None]                    # 下一拍计划（任务 C）
PLAN_FILE = STATE / "next_plan.json"
PLAN_MAX_AGE_SEC = 2 * 3600      # 超过两小时的计划视为过期，不再执行
MAX_PROMPT_CHARS = 7000          # 单拍 prompt 的字符预算（16k 上下文里留足余量）
TICK_HINT_ON = [True]            # 拍说明（任务 C；关掉即退回原 prompt 形态）
TIME_ANCHORS = {"his": None, "tick": None, "proactive": None}  # 上一次事件时间
_reflect_ratio = {"his": 0, "her": 0, "prev": 0}  # 上一轮 reflect prompt 的字数分项（只做日志）

# ★ 2026-12-18 二轮（任务 C4–C7）：外发只有一个出口。
#   OUT_LOCK 让「他到达」和「最终提交」互斥：谁先拿到锁谁算先发生，
#   不会出现「检查完了他才说话、旧句仍然发出去」。
#   PLAN_LEDGER 是独立于待发文件的提交账：同一个计划 ID 跨重启最多发一次。
OUT_LOCK = threading.RLock()
PLAN_LEDGER_FILE = STATE / "plan_committed.json"
PLAN_LOG_FILE = STATE / "plan_log.jsonl"
PLAN_SCHEMA = 2
RECEIPT_FILE = STATE / "wt_sent_receipts.jsonl"
# 故障注入接缝：只在回放模式（COMPANION_REPLAY=1）里被测试使用，生产恒为 None。
# 它代表「核对已通过、还没发布」的那段空隙，用来证明用户在这时到达能拦住旧句。
PREEMIT_HOOK = [None]

# ★ 2026-12-17：前台（对他说出口）降档。这些 mode 会叠 04-front-talking-off.yml。
#   只收「说给他听 / 对他做决定」的拍子：
#     talk / look       —— 对他说话、主动开口
#     watch_intent      —— 看/不看 的二选一（短判断，不需要长篇推演）
#   不收：
#     reflect           —— 独处沉淀，保持 high（off 版会变成括号内心戏）
#     entertain*        —— 选片/讨关键词，降档会改变她挑视频的偏好
FRONT_MODES = ("talk", "look", "watch_intent")
FRONT_THINK_OFF = [True]   # 一个开关；要回滚成 all-high 就置 False
WAKE = threading.Event()         # 外部输入唤醒空闲退避中的 loop
LAST_EXTERNAL = [time.time()]    # 上一次真实外部输入（用户说话）的 time.time()
QUIET_STREAK = [0]               # 连续空闲 reflect 拍数
BOOT_ID = uuid.uuid4().hex
HEARTBEAT = STATE / "heartbeat.json"
OFFLINE_NOTE = [""]              # 重启后检测到的停机事实（只消费一次）
EMBED_WARN = DSH_HOME / "state" / "_embed_warn.json"
EMBED_STATE = ["", ""]           # [已报告的降级原文, 已报告的状态]；变了才再报，避免每拍刷屏
EMBED_NOW = {"ok": None, "reason": "", "since": "", "count": 0}
EMBED_ALERT = STATE / "embed_degrade.json"


def _embed_degrade_check():
    """读 companion-state 落的降级标记，**显式**告诉人「召回现在是 keyword」。

    ★ 2026-12-19（接生产前硬项 #4）：以前 2391 不在只是插件日志里一行 WARN，
      控制台和 /state 都看不出来，等于静默退化。现在：
        · 降级时 → 控制台打印一次（不每拍刷屏），state/embed_degrade.json 留给
          控制台和 /state 读；
        · 恢复时 → 再打印一次「已恢复」，不留旧告警挂着。
    文件不存在 = 还没发生过降级，静默返回。
    """
    try:
        d = json.loads(EMBED_WARN.read_text(encoding="utf-8"))
    except Exception:
        return
    if not isinstance(d, dict):
        return
    if d.get("ok"):
        EMBED_NOW.update({"ok": True, "reason": "", "since": "", "count": 0})
        try:
            EMBED_ALERT.unlink(missing_ok=True)
        except OSError:
            pass
        if EMBED_STATE[1] == "degraded":
            log("嵌入召回已恢复", d.get("resolved_at") or "")
            EMBED_STATE[1] = "ok"
        return
    reason = str(d.get("reason") or "embedding 不可用，召回降级为 keyword")
    EMBED_NOW.update({"ok": False, "reason": reason,
                      "since": str(d.get("t") or ""), "count": int(d.get("count") or 0)})
    try:
        EMBED_ALERT.write_text(json.dumps(
            {"ok": False, "reason": reason, "since": EMBED_NOW["since"],
             "count": EMBED_NOW["count"],
             "hint": "恢复：起 F:\\bot\\xunlian\\models\\bge_m3_shim.py（2391），"
                     "或设 COMPANION_EMBED_URL 指向可用的 /v1/embeddings"},
            ensure_ascii=False, indent=1), encoding="utf8")
    except OSError:
        pass
    if EMBED_STATE[1] == "degraded" and EMBED_STATE[0] == reason:
        return
    log("⚠ 召回降级（显式提示）", reason, "count=%s" % d.get("count"))
    EMBED_STATE[0], EMBED_STATE[1] = reason, "degraded"
OFFLINE_GAP_SEC = 2 * 3600       # 超过 2 小时才算“系统停机/离线”，不是熬夜发呆


def _mark_anchor(key, ts=None):
    TIME_ANCHORS[key] = ts or _now_local()


_END_CHARS = "。！？…”」』）)~"
_MID_CHARS = "，、；：,;"


def _clip_at_boundary(text, limit, min_frac=0.30):
    """按句子边界截断，绝不把半句话喂给下一拍。

    ★ 2026-12-16 修（这是「未完待续」的物理原因，不是 token 上限）：
      原来 `add_thought` 存 t[:200]、`restore_context` 存 txt[:300]、
      prompt 再取 THOUGHTS[-1][:300]，三处都是硬切。实测：
        · 前一条念头 >200 字的 323/323，其中截断点不在句末的 305 条 = 94.4%；
        · 下一拍提「接着写/补完/写下去」的 36 次，**全部**出现在上一拍被腰斩之后
          （上一拍完整的 18 次里 0 次）；
        · restore 存 300 字把「决定：…」尾巴切掉，325 条沉淀里只有 3 条能恢复出决定
          （原文 289 条有决定）。
      所以顺序是：硬切 → 她读到残句 → 下一拍接着补写残句 → 再被硬切。
    """
    s = str(text or "").strip()
    if len(s) <= limit:
        return s
    head = s[:limit]
    least = int(limit * min_frac)
    for chars in (_END_CHARS, _MID_CHARS):
        best = -1
        for i, ch in enumerate(head):
            if ch in chars:
                best = i
        if best >= least:
            return head[:best + 1]
    return head


def _hist_for_reflect(lines, n, her_limit):
    """reflect 专用的 HIST 渲染：**她的话按句界截短，他的话原样保留**。

    ★ 2026-12-16 22:05（用户拍板）：reflect 里她自己的话太多，把她关在「贴满自己日记的房间」。
      规则：他说的一个字不动（那是外部事实）；她说的按句界截到 her_limit（保底完整句）。
    """
    out = []
    for raw in list(lines)[-n:]:
        s = str(raw or "")
        # 兼容两种形态："[21:07] 她：…"（运行时）和 "她：…"（重启恢复/无时间锚时）
        m = re.match(r"^((?:\[[^\]]*\]\s*)?)她[：:]\s*(.*)$", s, re.S)
        if m:
            out.append(m.group(1) + "她：" + _clip_at_boundary(m.group(2), her_limit))
        else:
            out.append(s)
    return out


# ───────── 2026-12-18（任务 A）：对话 / 主动发言 / 念头 三通道 ─────────

def _atomic_write_json(path, obj):
    """小文件原子写：先写 .tmp 再替换，崩溃不会留下半个 JSON。"""
    try:
        tmp = Path(str(path) + ".tmp")
        tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, path)
    except Exception as e:
        log("写盘失败", getattr(path, "name", str(path)), type(e).__name__, str(e)[:100])


def _atomic_write_jsonl(path, rows):
    """逐行写：每行一个完整对象。读的时候不需要整文件解析，坏一行只丢一行。"""
    try:
        tmp = Path(str(path) + ".tmp")
        text = "\n".join(json.dumps(r, ensure_ascii=False) for r in rows)
        tmp.write_text(text + ("\n" if text else ""), encoding="utf-8")
        os.replace(tmp, path)
    except Exception as e:
        log("写盘失败", getattr(path, "name", str(path)), type(e).__name__, str(e)[:100])


def _read_jsonl_compat(path):
    """读逐行 JSON；同时兼容旧版写出的缩进数组文件（首行是 '['）。

    ★ 2026-12-18 二轮（A4）：上一版 _save_conv 写成整份缩进 JSON 数组，
      restore_context 却逐行 json.loads ⇒ 每一行都不是完整对象，全部跳过，
      重启后 CONV 直接清空（验收员实测 13–18 退到 8–13）。这里两种都认。
    """
    rows = []
    try:
        raw = path.read_text(encoding="utf-8", errors="replace").strip()
    except Exception:
        return rows
    if not raw:
        return rows
    # 旧数组形态：整份解析得出来（不论缩进）
    if raw.lstrip().startswith("["):
        try:
            arr = json.loads(raw)
            if isinstance(arr, list):
                return [x for x in arr if isinstance(x, dict)]
        except Exception:
            pass
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if isinstance(obj, dict):
            rows.append(obj)
    return rows


class RestoreConflict(ValueError):
    pass

def _merge_window(disk,window):
    # Match only stable user sequence numbers. Never infer identity from repeated text.
    rows={}
    for source,items in (("window",window),("disk",disk)):
        for x in items:
            if not isinstance(x,dict) or type(x.get("seq")) is not int or x["seq"]<1 or not str(x.get("his") or "").strip():
                raise RestoreConflict("invalid conversation row in "+source)
            n=x["seq"]
            if source=="disk":
                row=dict(x)
            else:
                at=x.get("at")
                her=_clip_at_boundary(str(x.get("her") or ""),300)
                row=dict(seq=n,at=at,his=_clip_at_boundary(str(x["his"]),300),his_at=x.get("his_at") or at,
                         her=her,her_at=x.get("her_at") or (at if her else None),
                         her_kind=x.get("her_kind") or ("talk" if her else None),reply_to=x.get("reply_to"))
            other=rows.get(n)
            if other:
                if other["his"]!=row["his"]:
                    # 2026-12-23：两边都是同一句的截断（disk 按句界、window 硬截 300），
                    # 允许任一方是另一方的前缀；真不同才冲突。
                    _oh,_rh=str(other["his"] or ""),str(row["his"] or "")
                    if not (_oh.startswith(_rh) or _rh.startswith(_oh)):
                        raise RestoreConflict("different user messages at "+str(n))
                if other.get("reply_to") and row.get("reply_to") and other["reply_to"]!=row["reply_to"]:
                    raise RestoreConflict("different reply links at "+str(n))
                if not row.get("reply_to"):row["reply_to"]=other.get("reply_to")
                if not row.get("her") and not row.get("her_kind"):
                    for key in ("her","her_at","her_kind"):
                        if other.get(key) is not None:row[key]=other[key]
                if other.get("her") and row.get("her") and other["her"]!=row["her"]:
                    log("同序号回复不同，保留本地已提交记录",n)
            rows[n]=row
    keep=sorted(rows)[-CONV_MAX_TURNS:]
    if keep and keep!=list(range(keep[0],keep[-1]+1)):
        raise RestoreConflict("gap in latest turns")
    return [rows[i] for i in keep]

def _recover_rows():
    disk=[]
    damaged=False
    if CONV_FILE.exists():
        raw=CONV_FILE.read_bytes()
        try:
            text=raw.decode("utf-8-sig").strip()
            disk=json.loads(text) if text.startswith("[") else [json.loads(line) for line in text.splitlines() if line.strip()]
            if not isinstance(disk,list):raise RestoreConflict("unsupported layout")
        except (UnicodeError,json.JSONDecodeError):
            damaged=True
            disk=_read_jsonl_compat(CONV_FILE)
            log("对话文件截断，保留原文件并核对窗口",len(disk))
    meta={}
    if LEAD_JSON.exists():
        try:meta=json.loads(LEAD_JSON.read_text(encoding="utf8")).get("meta") or {}
        except (UnicodeError,json.JSONDecodeError):raise RestoreConflict("unreadable lead")
    window=meta.get("wt_window") or []
    merged=_merge_window(disk,window)
    if damaged:
        seen=max([r["seq"] for r in disk] or [0])
        if not window or not merged or merged[-1]["seq"]<=seen or len(merged)<min(CONV_MAX_TURNS,merged[-1]["seq"]):
            raise RestoreConflict("truncated tail without covering window")
        log("已从窗口补全缺失序号",seen,merged[-1]["seq"])
    if merged and int(meta.get("wt_seq") or 0)>merged[-1]["seq"]:raise RestoreConflict("window tail missing")
    return merged,meta

def _save_conv():
    """只留最近 6 轮（12 条真实消息）；主动发言不在这个文件里。"""
    del CONV[:-CONV_MAX_TURNS]
    _atomic_write_jsonl(CONV_FILE, CONV)


def conv_add_his(now, text, reply_to=None):
    """开一轮真实对话：先落他那句，她那句等她真开口再补。"""
    seq = 0
    for t in CONV:
        try:
            seq = max(seq, int(t.get("seq") or 0))
        except Exception:
            pass
    seq = max(seq, USER_SEQ[0]) + 1
    USER_SEQ[0] = seq
    turn = {
        "seq": seq,
        "at": now.isoformat(timespec="seconds"),
        "his": _clip_at_boundary(text, 300),
        "his_at": now.isoformat(timespec="seconds"),
        "her": "",
        "her_at": None,
        "her_kind": None,
        "reply_to": reply_to,
    }
    CONV.append(turn)
    _save_conv()
    # ★ 2026-12-18（任务 B）：他每说一句就落一条进度；确认/更正在这里统一处理。
    try:
        progress_new(seq,text,now)
    except Exception as e:
        log("进度记录失败", type(e).__name__, str(e)[:80])
    try:
        _snap_capture(seq, "pre")
    except Exception as e:
        log("生成前快照失败", type(e).__name__, str(e)[:100])
    return turn


def _conv_sync_swipes(turn):
    """旧轮次只有 her 时补成 swipes；返回版本列表。"""
    if not isinstance(turn, dict):
        return []
    sw = turn.get("swipes")
    if not isinstance(sw, list):
        sw = []
    if not sw and str(turn.get("her") or "").strip() and turn.get("her_kind") == "talk":
        sw = [{"text": str(turn.get("her") or ""), "think": "",
               "at": turn.get("her_at"), "kind": "talk"}]
    if sw:
        turn["swipes"] = sw
        try:
            idx = int(turn.get("swipe_id") or 0)
        except Exception:
            idx = 0
        turn["swipe_id"] = max(0, min(idx, len(sw) - 1))
    return sw


def conv_set_reply(turn, text, kind, at=None, think=""):
    """补上她那句（或记「这一拍没开口」）；第一版回复同时记作 swipes[0]。"""
    if not isinstance(turn, dict):
        return
    ts = at or _now_local()
    turn["her"] = _clip_at_boundary(text or "", 300) if text else ""
    turn["her_at"] = ts.isoformat(timespec="seconds")
    turn["her_kind"] = kind
    if turn["her"] and kind == "talk":
        entry = {"text": turn["her"], "think": (think or "").strip()[:600],
                 "at": turn["her_at"], "kind": "talk"}
        sw = turn.get("swipes") if isinstance(turn.get("swipes"), list) else []
        if sw:
            cur = max(0, min(int(turn.get("swipe_id") or 0), len(sw) - 1))
            sw[cur] = entry
            turn["swipe_id"] = cur
        else:
            sw = [entry]
            turn["swipe_id"] = 0
        turn["swipes"] = sw
    _save_conv()
    # ★ 2026-12-18（任务 B 修）：进度状态挂在「她那句真的补上了」这件事上，
    #   而不是挂在某个调用方会不会记得手动 mark。回放/重启/其它入口都走这里，
    #   少标一次就会让已回过的问题在下几拍里继续显示「还没回应」。
    if text and kind == "talk":
        try:
            _pg = progress_for_seq(turn.get("seq"))
            if isinstance(_pg, dict) and _pg.get("status") == "open":
                progress_mark(_pg, "answered", _topic_label(text, 40), ts)
        except Exception as e:
            log("进度补记失败", type(e).__name__, str(e)[:80])
    # ★ 2026-12-23：每轮回复落盘后存一份完整状态快照（供重新生成 / 版本切换 / 回退）。
    try:
        seq = int(turn.get("seq") or 0)
        if seq > 0:
            _snap_capture(seq, "v0" if (turn["her"] and kind == "talk") else "state")
    except Exception as e:
        log("状态快照失败", type(e).__name__, str(e)[:100])


# ───────── 2026-12-23：状态快照 / 重新生成 / 版本切换 / 对话回退 ─────────
# 她的「参数」= DSH 的 lead.json（目标/情绪/VAD/window/策略）+ 记忆与向量 +
# 短期进度/主动账本/下一拍计划；时间锚和最近说过的话也一并记在 meta.json。
SNAP_DIR = STATE / "snapshots"
SNAP_DSH_FILES = ("lead.json", "lead-memory.json", "lead-vectors.json")
SNAP_STATE_FILES = ("progress.json", "proactive.jsonl", "next_plan.json",
                    "plan_log.jsonl", "plan_committed.json")
SNAP_LOG_FILES = ("wt_live.jsonl", "private_thoughts.jsonl", "wt_sent_receipts.jsonl")


def _snap_dir(seq, tag):
    return SNAP_DIR / ("seq_%d" % int(seq)) / str(tag)


def _snap_capture(seq, tag):
    """抓一份快照：DSH 参数/记忆 + 大脑状态 + 展示日志大小 + 运行时锚点。"""
    seq = int(seq)
    if seq <= 0:
        return False
    d = _snap_dir(seq, tag)
    try:
        if d.exists():
            shutil.rmtree(d)
        (d / "dsh").mkdir(parents=True, exist_ok=True)
        (d / "state").mkdir(parents=True, exist_ok=True)
        for name in SNAP_DSH_FILES:
            src = DSH_HOME / "state" / name
            if src.is_file():
                shutil.copyfile(src, d / "dsh" / name)
        for name in SNAP_STATE_FILES:
            src = STATE / name
            if src.is_file():
                shutil.copyfile(src, d / "state" / name)
        log_sizes = {}
        for name in SNAP_LOG_FILES:
            p = STATE / name
            log_sizes[name] = p.stat().st_size if p.is_file() else 0
        meta = {
            "seq": seq, "tag": str(tag), "at": _now_local().isoformat(timespec="seconds"),
            "log_sizes": log_sizes,
            "anchors": {k: (v.isoformat() if isinstance(v, datetime) else None)
                        for k, v in TIME_ANCHORS.items()},
            "said": [{"text": str(t), "ts": (ts.isoformat() if isinstance(ts, datetime) else None),
                      "kind": k}
                     for t, ts, k in zip(SAID[-8:], SAID_TS[-8:], SAID_KIND[-8:])],
            "next_act": NEXT_ACT[0],
        }
        _atomic_write_json(d / "meta.json", meta)
        return True
    except Exception as e:
        log("写状态快照失败", tag, type(e).__name__, str(e)[:100])
        return False


def _snap_restore(seq, tag, logs=False):
    """把她的参数/记忆/进度恢复成指定快照；logs=True 时连展示日志一起截回那一刻。"""
    d = _snap_dir(seq, tag)
    if not (d / "meta.json").is_file():
        return False
    try:
        meta = json.loads((d / "meta.json").read_text(encoding="utf-8"))
        dst_dsh = DSH_HOME / "state"
        dst_dsh.mkdir(parents=True, exist_ok=True)
        for name in SNAP_DSH_FILES:
            src = d / "dsh" / name
            dst = dst_dsh / name
            if src.is_file():
                tmp = Path(str(dst) + ".tmp")
                shutil.copyfile(src, tmp)
                os.replace(tmp, dst)
            elif dst.exists():
                dst.unlink()
        for name in SNAP_STATE_FILES:
            src = d / "state" / name
            dst = STATE / name
            if src.is_file():
                tmp = Path(str(dst) + ".tmp")
                shutil.copyfile(src, tmp)
                os.replace(tmp, dst)
            elif dst.exists():
                dst.unlink()
        # 内存镜像重读
        del PROGRESS[:]
        try:
            if PROGRESS_FILE.exists():
                arr = json.loads(PROGRESS_FILE.read_text(encoding="utf-8"))
                if isinstance(arr, list):
                    PROGRESS.extend([x for x in arr if isinstance(x, dict) and x.get("topic")])
        except Exception:
            pass
        _project()
        try:
            _plan_restore()
        except Exception:
            PLAN[0] = None
        anc = meta.get("anchors") or {}
        for key in ("his", "tick", "proactive"):
            val = anc.get(key)
            TIME_ANCHORS[key] = _parse_ts(val) if val else None
        said = meta.get("said") or []
        del SAID[:]; del SAID_TS[:]; del SAID_KIND[:]
        for item in said[-8:]:
            if not isinstance(item, dict) or not item.get("text"):
                continue
            SAID.append(_clip_at_boundary(str(item.get("text")), 300))
            SAID_TS.append(_parse_ts(item.get("ts")) or _now_local())
            SAID_KIND.append(str(item.get("kind") or "talk"))
        if logs:
            for name, size in (meta.get("log_sizes") or {}).items():
                if name not in SNAP_LOG_FILES:
                    continue
                p = STATE / name
                try:
                    if not p.exists():
                        continue
                    size = max(0, int(size))
                    if size == 0:
                        p.write_bytes(b"")
                    else:
                        data = p.read_bytes()
                        if len(data) > size:
                            p.write_bytes(data[:size])
                except Exception:
                    pass
            # 念头也回到那一刻（private_thoughts 已截短，内存镜像同步重建）
            del THOUGHTS[:]
            del THOUGHTS_TS[:]
            try:
                for r in _read_jsonl_compat(STATE / "private_thoughts.jsonl"):
                    if r.get("type") != "reflect":
                        continue
                    txt = str(r.get("text") or "").strip()
                    if not txt:
                        continue
                    THOUGHTS.append(txt[:2000])
                    THOUGHTS_TS.append(_parse_ts(r.get("t")) or _now_local())
                del THOUGHTS[:-5]
                del THOUGHTS_TS[:-5]
            except Exception:
                pass
        return True
    except Exception as e:
        log("恢复状态快照失败", tag, type(e).__name__, str(e)[:120])
        return False


def _sync_said(old_text, new_text):
    old_t = _clip_at_boundary(str(old_text or ""), 300)
    new_t = _clip_at_boundary(str(new_text or ""), 300)
    if not new_t:
        return
    for i in range(len(SAID) - 1, -1, -1):
        if SAID[i] == old_t:
            SAID[i] = new_t
            SAID_TS[i] = _now_local()
            SAID_KIND[i] = "talk"
            return
    if new_t not in SAID:
        SAID.append(new_t)
        SAID_TS.append(_now_local())
        SAID_KIND.append("talk")
        del SAID[:-8]; del SAID_TS[:-8]; del SAID_KIND[:-8]


def _new_reasoning_think(before_bytes, ans):
    p = DSH_HOME / "state" / "lead-reasoning.jsonl"
    try:
        raw = p.read_bytes() if p.exists() else b""
        extra = raw[len(before_bytes):] if raw.startswith(before_bytes) else b""
        rows = []
        for line in extra.decode("utf-8", "replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except Exception:
                pass
        if not rows:
            return ""
        pick = rows[-1]
        want = _norm_text(ans or "")
        if want:
            for r in reversed(rows):
                rt = _norm_text(str(r.get("text") or ""))
                if rt and (rt == want or rt in want or want in rt):
                    pick = r
                    break
        return str(pick.get("reasoning") or "").strip()[:600]
    except Exception:
        return ""


def _conv_turns(n=None):
    return list(CONV[-(n or CONV_MAX_TURNS):])


def _render_conv(turns, her_limit=300):
    """把真实对话渲染成 [HH:MM] 他/她 行。她沉默时写一句明示，避免她以为没发生过。"""
    out = []
    now = _now_local()
    for t in turns:
        c = _fmt_clock(t.get("at"), now)
        his = re.sub(r"\s*\n+\s*", " ", _clip_at_boundary(str(t.get("his") or ""), 300))
        if his:
            out.append(("[%s] 他：%s" % (c, his)) if c else ("他：%s" % his))
        her = str(t.get("her") or "").strip()
        if her:
            her = re.sub(r"\s*\n+\s*", " ", _clip_at_boundary(her, her_limit))
            ch = _fmt_clock(t.get("her_at"), now) or c
            out.append(("[%s] 她：%s" % (ch, her)) if ch else ("她：%s" % her))
        elif t.get("her_kind") == "silent":
            ch = _fmt_clock(t.get("her_at"), now) or c
            out.append(("[%s] 她：（这一拍选择没开口）" % ch) if ch else "她：（这一拍选择没开口）")
    return out


def _fit_turns(turns,her_limit,budget):
    groups=[(t["seq"],_render_conv([t],her_limit)) for t in turns]
    removed=[]
    while len(groups)>1 and sum(len(line)+1 for _,lines in groups for line in lines)>budget:
        removed.append(groups.pop(0)[0])
    return [line for _,lines in groups for line in lines],{n for n,_ in groups},removed

def _clip_prompt(prompt):
    """Protect complete turns. Refuse oversized raw prompts."""
    p = str(prompt or "")
    if len(p) <= MAX_PROMPT_CHARS:
        return p
    # Never cut a speaker away from its turn. Over-budget contexts must be rebuilt upstream.
    raise ValueError("prompt character guard exceeded")


_tls = threading.local()
# 进程内「这一拍的话已经花掉了」：只对 talk 记 seq。
# ★ look 不能按 seq 记：主动开口不递增序号，同一 epoch 里连续几拍 look 用的是同一个
#   TALK_SEQ，按 seq 记会把正常的第二、第三拍主动开口误挡。look 的防重靠 plan id
#   （见 PLAN_LEDGER_FILE），没有计划的 look 本来就是一次性旁白。
_SPENT = set()
_SPENT_PLANS = set()
def _binding(p):
    data = [p[k] for k in ("id","v","draft","intent","conv_seq","created_at","tick","epoch","src")]
    return hashlib.sha256(json.dumps(data,ensure_ascii=False).encode()).hexdigest()


def clean(s):
    """公开文本的形态检查（原 `port.clean`，逐行规则，2026-12-19 22:55 版）。

    ★ 2026-12-20（6.0 形态转换）：这段原来在隔离层的 `port.py` 里，生产没有 port，
      所以原样搬进来，规则一字不改（含「只豁免 \\n/\\r 两种控制字符」「行首标记只作废该行」）。
    """
    if type(s) != str:
        return False
    t = unicodedata.normalize("NFKC", s)
    lines = [l.strip() for l in t.splitlines() if l.strip()]
    if not t.strip() or len(t.strip()) > 900 or any(
            unicodedata.category(c).startswith("C") and c not in "\n\r" for c in t):
        return False
    if not lines:
        return False
    body = "\n".join(lines)
    if ((body.startswith("(") and body.endswith(")"))
            or body.startswith(("【", "[", "{", "<"))
            or body in ("说", "SILENT")):
        return False
    bad = (r"(?i)[<>{}\[\]\x60]|【说】|内部念头|思考过程|用户发来一句话|我应该先|用户设定|"
           r"分析当前|回应策略|构思台词|约束条件|不是对话输出|我需要描述|thinking process|"
           r"thought process|analyze current|character setting|请核对|核对后发出|按计划发出|"
           r"\b(?:draft|reasoning|think|intent|plan|final|conv_seq|pending|plan_id|checks|silent)\b|"
           r"the user|i should|let me|i need to")
    mark = r"(?i)^\s*(?:草稿|独白|计划|思考|内心|念头|说)\s*:"
    for line in lines:
        if re.search(bad, line) or re.search(mark, line):
            return False
    return True


def _project():
    """把主动发言账本从盘上读回内存（生产形态：不再有 authority 事件流）。

    候选版靠 `port.call("read")` 拉出全量事件再反推 PROACTIVE/SAID；生产里 SAID 与
    SAID_TS 由 say() 实时维护、重启时由 restore_context() 从 wt_live.jsonl 恢复，
    这里只负责把 proactive.jsonl 读回来，让「他接的是哪一句」跨重启仍成立。
    """
    try:
        rows = _read_jsonl_compat(PROACTIVE_FILE)
    except Exception:
        rows = []
    PROACTIVE[:] = [x for x in rows if isinstance(x, dict) and x.get("id")][-20:]


def _project_flush():
    PROACTIVE[:] = PROACTIVE[-20:]
    _atomic_write_jsonl(PROACTIVE_FILE, PROACTIVE)
def _revoke_pending_if_unsent(text,why=""):
    return False
def _clear_plan_file():
    PLAN[0] = None
    try:
        PLAN_FILE.unlink(missing_ok=True)
    except Exception:
        pass


def _publish_out(text, kind, desc="", think="", seq=None):
    """真外发：先推一条无音频的给桌宠窗，再合成语音补推一条（生产的原顺序）。

    ★ 2026-12-20（6.0 形态转换）：候选版的「外发」是交给测试 authority 记账，
      生产没有那层，所以在这里真正落地：SAID/SAID_TS/SAID_KIND 更新 + live_push +
      tts + 主动开口账本 + 发送回执。先显示后配音的顺序保持 2026-12-15 的决定，
      Breeze 卡住也不会拖慢她的话上屏。
    """
    text = (text or "").strip()
    if not text:
        return False
    SAID.append(text)
    SAID_TS.append(_now_local())
    SAID_KIND.append(kind)
    del SAID[:-8]
    del SAID_TS[:-8]
    del SAID_KIND[:-8]
    now = datetime.now().isoformat(timespec="seconds")
    _ev = {"type": kind, "text": text, "audio": "", "desc": desc,
           "think": (think or "").strip()[:600], "t": now}
    if kind == "talk":
        # ★ 2026-12-23 复读修复：wt_live 的 talk.seq 必须写 conv 轮次号（USER_SEQ），
        #   不是进程内的 TALK_SEQ（重启后两者会错位，控制台按 seq 合并就会张冠李戴/重复显示）。
        _pseq = getattr(_tls, "conv_seq", None)
        if _pseq is None:
            _pseq = seq
        if _pseq is not None:
            _ev["seq"] = int(_pseq)
    live_push(_ev)
    log("她说(%s)" % kind, text[:80])
    try:
        with open(RECEIPT_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps({"rid": "t" + uuid.uuid4().hex, "kind": kind,
                                "body": text[:300], "at": now,
                                "hash": hashlib.sha256(text.encode()).hexdigest()},
                               ensure_ascii=False) + "\n")
    except Exception as e:
        log("回执落盘失败", type(e).__name__, str(e)[:80])
    if not ENABLE_TTS:
        return True
    try:
        audio = tts(text)
    except Exception as e:
        log("配音失败，不出声", type(e).__name__, str(e)[:100])
        return True
    if audio:
        _aev = {"type": kind + "_audio", "text": text, "audio": audio,
                "desc": "", "think": "", "t": now}
        if kind == "talk":
            _pseq = getattr(_tls, "conv_seq", None)
            if _pseq is None:
                _pseq = seq
            if _pseq is not None:
                _aev["seq"] = int(_pseq)
        live_push(_aev)
    return True


def _outgoing_commit(text,kind,desc="",think="",plan=None,seq=None,record_proactive=False,fixed=False):
    """唯一外发出口：校验 → 序号比对 → 真推。

    ★ 2026-12-20（主管定，6.0 形态转换）：「同一拍不会被重复发出」只保留现有的
      `TALK_SEQ` 序号比对，不再引入回放层的 reserve/prepare/commit 三态事务。
      代价是「比对通过」到「真正写下」之间的窗口比候选版宽一点点；这一点用
      PREEMIT_HOOK 前后各比一次 + B4 again/repeat 与回滚第 7 步真端到端来压。

    ★ 同一拍只发一次：光比 `seq == TALK_SEQ[0]` 不够——它只能挡「他中途又说话了」，
      挡不住同一个被调用两次（回放层是靠 authority 把票标成 sent 才挡住的）。
      所以这里补一个进程内的账：talk 按 seq 记一次，带计划的 look 按计划 id 记一次。
      只活在内存、不跨重启——序号跨重启本来就没有意义（TALK_SEQ 也从 0 起）。
    """
    special = fixed and kind=="talk" and text=="（没接上话）"
    # ★ 2026-12-19（主管定）：命中「分析…要发出去的：正文」时只提交冒号后的正文。
    #   校验与落盘都用同一份切好的文本，避免「校验过的是正文、写进去的是整段」。
    text, _trimmed = _split_out_prefix(text)
    # ★ 2026-12-21：行首「（内心想法：…）」这类想法段同理——校验和落盘都用削过的正文，
    #   否则会出现「校验过的是正文、写进去的带想法段」。
    text, _lead = _split_lead_paren_note(text)
    text = text.strip()
    if not special and (not clean(text) or not _public_text_ok(text)[0]):
        return False,"blocked"
    if kind=="look" and _already_answered_question(text):
        return False,"answered"
    if seq is None:seq=getattr(_tls,"seq",None)
    # ★ 2026-12-20：序号只在「拿得到」的时候才比对。拿不到序号的是后台线程的旁白
    #   （视频下不下来、搜不到东西），它们不代表某一拍，也就不存在抢拍的问题；
    #   真正会重复的 talk 回复与 look 主动开口，序号一定有。
    if seq is not None and seq!=TALK_SEQ[0]:return False,"preempted"
    if seq is not None and kind == "talk" and seq in _SPENT:return False,"spent"
    # 有计划 id 的 look 只放一次：计划发出后就会 _clear_plan_file，这里再兜一层，
    # 防止同一张计划在两拍之间被重复提交。
    if plan is not None and plan.get("id") in _SPENT_PLANS:return False,"spent"
    if seq is not None and kind=="look" and TALK_WAIT[0]:return False,"preempted"
    if plan is not None and not _plan_valid(plan,_now_local())[0]:return False,"invalid"
    if PREEMIT_HOOK[0]:
        try:
            PREEMIT_HOOK[0]()
        except Exception as e:
            log("预发射钩子失败", type(e).__name__, str(e)[:100])
    # 钩子代表「核对已通过、还没发布」的那段空隙：这期间他说话了就不发
    if seq is not None and seq!=TALK_SEQ[0]:return False,"preempted"
    if seq is not None and kind=="look" and TALK_WAIT[0]:return False,"preempted"
    if plan is not None and not _plan_valid(plan,_now_local())[0]:return False,"invalid"
    if not _publish_out(text,kind,desc,think,seq=(seq if kind=="talk" else None)):
        return False,"stale"
    if seq is not None and kind == "talk":
        _SPENT.add(seq)
        _SPENT.intersection_update({s for s in _SPENT if s >= seq - 32})
    if plan is not None and plan.get("id"):
        _SPENT_PLANS.add(plan["id"])
        while len(_SPENT_PLANS) > 64:
            _SPENT_PLANS.discard(next(iter(_SPENT_PLANS)))
    if record_proactive or kind=="look":
        pid=(plan or {}).get("id") or ("l"+uuid.uuid4().hex)
        PROACTIVE.append(dict(id=pid,plan_id=(plan or {}).get("id"),seq=seq,
                              at=_now_local().isoformat(timespec="seconds"),
                              text=text[:300],reply_to=None,status="open"))
        _project_flush()
    return True,"sent"
def _last_open_proactive(now=None, window_sec=1800):
    """最近一条还没被接的主动发言（默认只认 30 分钟内，太久的不硬认）。"""
    now = now or _now_local()
    for item in reversed(PROACTIVE):
        if item.get("status") != "open":
            continue
        ts = _parse_ts(item.get("at"))
        if ts is None:
            continue
        if (now.timestamp() - ts.timestamp()) > window_sec:
            continue
        return item
    return None


def _link_proactive_reply(now):
    return getattr(_tls,"reply",None)
def _reply_target_block(turn):
    """这一轮他接的是哪句主动发言：原样带进 talk prompt，不加解读。"""
    pid = (turn or {}).get("reply_to")
    if not pid:
        return ""
    for item in reversed(PROACTIVE):
        if item.get("id") == pid:
            c = _fmt_clock(item.get("at"))
            return "（你刚才主动跟他说过：「%s」%s他现在接的是这句。）\n" % (
                str(item.get("text") or "")[:120], ("（%s）" % c) if c else "")
    return ""


# ───────── 2026-12-18（任务 B）：短期处理进度 ─────────
#   只记必要字段：关联的用户消息编号、短主题、状态、最近进展、时间。
#   状态：open（还没回应）/ answered（已经回过）/ confirmed（他已经确认）/ superseded（被新说法取代）

_AFFIRM_RE = re.compile(
    r"^(?:对|对的|是|是的|嗯|嗯嗯|好|好的|行|可以|没错|就这样|说好啦|说好了|同意|确实)"
    r"(?:呀|啊|哦|呢|啦|了|的)*[。！!，,、~～…\s]*$")
_CORRECT_RE = re.compile(r"不是|其实|更正|纠正|改口|说错|不对|不再|别再|并不是|我之前说")
# ★ 2026-12-18（任务 B 修）：只有这些词明确表示「把刚才那件事换成新说法」。
#   「其实」「不再」常出现在普通叙述里（「其实我今天有点累」），不能用来作废上一条。
_REPLACE_RE = re.compile(r"不是|更正|纠正|改口|说错|不对|并不是|我之前说")
# ★ 2026-12-18 二轮（B5）：疑问 / 否定 的识别必须看整句形态，不能只看句尾。
_QUESTION_RE = re.compile(
    r"[?？]|吗|呢|么|如何|怎么|为什么|什么|谁|哪|多少|"
    r"是不是|要不要|好不好|对不对|能不能|可不可以|会不会|有没有")
_NEG_RE = re.compile(r"不是|没|没有|不|别|未|并非|并不是|不对")


def _topic_label(text, limit=18):
    """把一句话压成短主题：取第一句，去掉称呼和句末语气。不猜语义。"""
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    s = re.sub(r"^(?:你|我|助手|AI)[，,、\s]*", "", s)
    # ★ 2026-12-18（任务 B 修）：整句第一个分句常常只是「我想问的是，」这种引子，
    #   截到那儿主题就没了（进度块里会出现好几个一模一样的短标签）。
    #   所以按分句往右并，凑够长度为止，而不是硬截到第一个逗号。
    first = re.split(r"[。！？!?；;\n]", s, maxsplit=1)[0].strip()
    label = ""
    for part in re.split(r"(?<=[，,、])", first):
        part = part.strip()
        if not part:
            continue
        label += part
        if len(label) >= limit:
            break
    label = label.strip("，,、 ")
    # 只在明显超长时才截，且优先在句子/分句边界收尾，避免只剩一个引子。
    if len(label) > int(limit * 1.6):
        cut = _clip_at_boundary(label, int(limit * 1.6), min_frac=0.75)
        label = cut or label[:int(limit * 1.6)]
    return label


def _progress_save():
    del PROGRESS[:-PROGRESS_MAX]
    _atomic_write_json(PROGRESS_FILE, PROGRESS)


_HOUR=r"(?:[零一二两三四五六七八九十百\d]+(?:点(?:半|[零一二三四五六七八九十\d]+分)?|时)|\d{1,2}[:：]\d{2})"
_DAY=r"(?:今天|明天|后天|昨天|本周[一二三四五六日]|下周[一二三四五六日]|周[一二三四五六日])"
_CORR_START=r"^(?:更正|纠正|改口|我说错了|说错了|不对)[，,：:\s]*"
_QMARK=re.compile(r"[？?]|是不是|能不能|会不会|对不对|有没有|可不可以|要不要|好不好|为什么|怎么|哪|谁|多少|如何|吗|呢")
_NEGATED_PAIR=re.compile(r"(?:并)?不是([^，,。；;]+)[，,]\s*(?:而是|是)([^，,。；;]+)")
def _clauses(text):
    return [c.strip() for c in re.split(r"[，,；;。！!\n]",text) if c.strip()]

def _facts(text):
    facts=[]
    for clause in _clauses(text):
        def push(field,value,owner,day="",period=""):
            facts.append(dict(clause=clause,owner=owner,field=field,value=value,day=day,period=period))
        match=re.fullmatch(r"(我|你|他|她|我们|邻居|小[\u4e00-\u9fa5])(?:家)?(?:现在)?养(?:了|着|的|的是)?(?:一)?(?:只|条|个)?([^的，。]+)",clause)
        if match:
            push("饲养对象",match[2],match[1])
            continue
        match=re.fullmatch(r"(我|你|他|她|我们|邻居|小[\u4e00-\u9fa5])?("+_DAY+r")?(上午|下午|晚上|早上|中午)?("+_HOUR+r")(到站|到家|出发|到达|开会|见面|下班|上班|起飞)",clause)
        if match:
            push(match[5]+"时间",match[4],match[1] or "我",match[2] or "",match[3] or "")
            continue
        match=re.fullmatch(r"(我|他|她|你|我们)?住在(.+)",clause)
        if match:
            push("住址",match[2],match[1] or "我")
            continue
        match=re.fullmatch(r"(我|他|她|你|我们)(?:买了|要买|订了|预订了)(\d+|[一二三四五六七八九十两]+)(份|张|个|本|瓶|盒)(.+)",clause)
        if match:
            push(match[4]+"数量",match[2]+match[3],match[1])
            continue
        push("其他",clause,None)
    return facts

def _replacement(text):
    raw=re.sub(_CORR_START,"",text.strip("。！! "))
    pair=_NEGATED_PAIR.search(raw)
    if pair:
        prefix=raw[:pair.start()].strip("，, ")
        if pair.end()!=len(raw) or not pair[2].strip() or pair[1]==pair[2]:
            return None
        if prefix and not re.fullmatch(r"(?:我|你|他|她|邻居|小[\u4e00-\u9fa5])?(?:家)?养的",prefix):
            return None
        who=prefix.split("养")[0].rstrip("家") or ("我" if prefix else None)
        return dict(field="饲养对象",owner=who,old=pair[1],value=pair[2])
    if not re.match(_CORR_START,text):
        return None
    parsed=_facts(raw)
    if len(parsed)!=1 or parsed[0]["field"]=="其他":return None
    return parsed[0]

def _resolve_change(change):
    if not change:return []
    result=[]
    for p in PROGRESS:
        if p.get("status")=="superseded" or p.get("unresolved") or _QMARK.search(p.get("verbatim","")):continue
        facts=p.get("facts") or _facts(p.get("verbatim",""))
        for n,f in enumerate(facts):
            if f.get("replaced_by") or f["field"]!=change["field"]:continue
            if any(change.get(k) and f.get(k)!=change[k] for k in ("owner","day","period")):continue
            if change.get("old") and f["value"]!=change["old"]:continue
            result.append((p,facts,n))
    return result

def progress_new(user_seq,text,at=None):
    ts=at or _now_local()
    raw=str(text or "").strip()
    topic=_topic_label(raw)
    is_q=bool(_QMARK.search(raw))
    previous=[x for x in PROGRESS if x.get("status")!="superseded"]
    same=[p for p in previous if _norm_text(p.get("verbatim"))==_norm_text(raw)]
    is_change=not is_q and bool(re.match(_CORR_START,raw) or _NEGATED_PAIR.search(raw))
    change=_replacement(raw) if is_change else None
    matches=_resolve_change(change)
    echo=same[-1]["user_seq"] if same else None
    facts=[] if is_q else _facts(raw)
    correction=False
    if len(matches)==1:
        target,prior,index=matches[0]
        old=prior[index]
        if old["value"]!=change["value"]:
            correction=True
            echo=target["user_seq"]
            updated=dict(old,value=change["value"],clause=raw)
            facts=[updated]
            old["replaced_by"]=user_seq
            target["facts"]=prior
            if all(f.get("replaced_by") for f in prior):
                target["status"]="superseded"
            target["updated_at"]=ts.isoformat(timespec="seconds")
    # An acknowledgement is limited to the immediately preceding answered message.
    if not is_q and not is_change and previous and previous[-1] is PROGRESS[-1]:
        last=previous[-1]
        if _AFFIRM_RE.fullmatch(raw) and last["status"]=="answered" and not last.get("unresolved") and len(last.get("facts",[]))==1 and last["facts"][0]["field"]!="其他":
            last["status"]="confirmed"
        elif re.search(r"我是你(?:的)?(?:朋友|伙伴|助手)",raw) and not _NEG_RE.search(raw) and re.search(r"为什么|怎么|来由|认定",last.get("verbatim","")) and re.search(r"朋友|伙伴|助手",last.get("verbatim","")):
            last["relation_confirmed"]=user_seq
    n=max([int(x["id"][1:]) for x in PROGRESS] or [0])+1
    item=dict(id="g%d"%n,user_seq=user_seq,topic=topic,status="open",progress="",asked_at=ts.isoformat(timespec="seconds"),
              updated_at=ts.isoformat(timespec="seconds"),echo=echo,verbatim=_clip_at_boundary(re.sub(r"\s+"," ",raw),120),
              facts=facts,correction=correction,corrected_field=change["field"] if correction else None,
              unresolved=bool(is_change and not correction))
    PROGRESS.append(item)
    _progress_save()
    return item

def progress_mark(item, status, progress="", at=None):
    if not isinstance(item, dict):
        return
    ts = at or _now_local()
    item["status"] = status
    if progress:
        item["progress"] = _clip_at_boundary(str(progress), 80)
    item["updated_at"] = ts.isoformat(timespec="seconds")
    _progress_save()


def progress_for_seq(seq):
    for p in reversed(PROGRESS):
        if int(p.get("user_seq") or 0) == int(seq or 0):
            return p
    return None


def _progress_bump_unproductive(now=None):
    """这一拍没有推进任何未答问题时，把最新那条的停滞计数加一（只记录，不拦截）。"""
    for p in reversed(PROGRESS):
        if p.get("status") == "open":
            p["stall"] = int(p.get("stall") or 0) + 1
            p["updated_at"] = (now or _now_local()).isoformat(timespec="seconds")
            _progress_save()
            return


def progress_open_items(n=4):
    """还没处理完的（open 优先，其次 answered 但没被确认的）+ 最近一条已确认的。

    ★ 2026-12-18（任务 B 修）：已确认的那条要显式出现在进度块里并写明「不必再答」。
      只列 open 时，已确认的事在 prompt 里等于消失，她下几拍会把「这件事到底成没成」
      重新当成没解决；列出来并标清状态，才谈得上「确认后不再当未解问题」。
    """
    out = [p for p in PROGRESS if p.get("status") == "open"]
    if len(out) < n:
        out += [p for p in PROGRESS if p.get("status") == "answered"][-n:]
    out = out[-n:]
    conf = [p for p in PROGRESS if p.get("status") == "confirmed"][-1:]
    if conf and conf[0] not in out:
        out = conf + out
    return out


def _progress_block(now=None, seen_texts=None, seen_seqs=()):
    """reflect / look 共用的一小节：哪些已经答过、哪些还没回。

    只写事实（第几条、主题、状态、最近一句进展），不下判断、不点名案例词。
    ★ 2026-12-18 二轮（A5）：同一句原话如果已经出现在对话行/主动记录里，
      这里只留序号和状态，不再复述内容 —— 否则 seq 14 会在 prompt 里出现两次。
    """
    seen = _norm_text(" ".join(str(x) for x in (seen_texts or [])))

    def _already(text):
        t = _norm_text(str(text or ""))
        return bool(t) and t in seen

    items = progress_open_items(4)
    if not items:
        return ""
    lines = []
    for p in items:
        st = {"open": "还没回应", "answered": "已经回过", "confirmed": "他已经确认，不必再答",
              "superseded": "旧说法已作废"}.get(
            p.get("status"), p.get("status") or "")
        topic = str(p.get("topic") or "")
        visible=p.get("user_seq") in seen_seqs
        if visible:
            head="- 他第%s条那句（原话见上）：" % p["user_seq"]
        else:
            summary=(p.get("verbatim") if p.get("status")=="open" else topic) or topic
            head="- 他第%s条说的「%s」：" % (p.get("user_seq"),summary)
        line=head+st
        if p.get("progress") and not _already(p["progress"]) and not visible:
            line+="（你上次想到：%s）" % p["progress"]
        if p.get("correction"):
            line+="（仅更正第%s条的%s）" % (p["echo"],p["corrected_field"])
        elif p.get("unresolved"):
            line+="（纠正对象未明确，不改旧事实）"
        elif p.get("echo"):
            line+="（这句是在追问第%s条）" % p["echo"]
        if p.get("relation_confirmed"):
            line+="（关系已确定，来由仍可讨论）"
        for fact in p.get("facts",[]):
            if fact.get("replaced_by"):
                line+="（原%s已由第%s条更新）" % (fact["field"],fact["replaced_by"])
        lines.append(line)
    return ("（你手上这些事的进度，已经确认的不再当没解决：\n%s\n"
            "同一件事可以继续想，但要有新的东西；没有新的就先放下，也可以什么都不说。）\n"
            % "\n".join(lines))


# Only a bounded difference is passed to prompts. It is not a user assertion or a public draft.
_DELTA_FILE = STATE / "private_differences.json"

def _recent_differences():
    if not _DELTA_FILE.exists():
        return []
    rows=json.loads(_DELTA_FILE.read_text(encoding="utf8"))
    return [x for x in rows if isinstance(x,dict) and x.get("epoch")==TALK_SEQ[0]][-3:]

def _remember_delta(previous,current,at):
    import difflib
    old=previous.strip("。！？!? \n")
    new=current.strip("。！？!? \n")
    if old==new or len(old)<5 or not new:
        return
    matcher=difflib.SequenceMatcher(None,old,new,autojunk=False)
    if matcher.ratio()<0.60:
        return
    changed=[]
    for op,_,_,start,end in matcher.get_opcodes():
        if op=="equal" or end==start:
            continue
        # Capture the entire changed clause, including a time, negation or condition.
        a=max([new.rfind(c,0,start) for c in "，,；;。！？\n"])+1
        b=min([n for c in "，,；;。！？\n" if (n:=new.find(c,end))!=-1]+[len(new)])
        if start<len(new) and new[start] in "，,；;。！？":a=start+1
        piece=new[a:b].strip("，,；;。！？ \n")
        if not piece or len(piece)>92:
            piece=new[max(0,start-12):min(len(new),end+12)].strip("，,；;。！？ \n")
        if piece and piece not in old and len(piece)<=92 and clean(piece) and piece not in changed:
            changed.append(piece)
    if not changed:
        return
    rows=_recent_differences()
    for part in changed:
        item=dict(epoch=TALK_SEQ[0],at=at.isoformat(),topic=_topic_label(old,14),delta=part,
                  source=hashlib.sha256(current.encode()).hexdigest())
        rows=[x for x in rows if x['delta']!=part]
        rows.append(item)
    _atomic_write_json(_DELTA_FILE,rows[-3:])

def _reference_block(prompt):
    rows=_recent_differences()
    notes=[]
    for row in rows:
        part=row['delta']
        if not clean(part) or part in prompt or not clean(row['topic']):
            continue
        notes.append(row['topic']+" → "+part)
    if not notes:return ""
    return "\n（近期联想的新增细节，尚未核实，仅供参考："+"；".join(notes)+"）\n"

def _thought_topics(n=3, limit=20):
    """最近想过的短主题（不是念头全文）。"""
    out = []
    for t in THOUGHTS[-n:]:
        lab = _topic_label(t, limit)
        if lab and lab not in out:
            out.append(lab)
    return out


# ───────── 2026-12-18（任务 C）：下一拍计划 ─────────
#   只存「表达意图 + 可公开草稿 + 关联对话版本」，不存念头全文。
#   状态：pending / sent / silent / cancelled / preempted / expired / corrected / failed

def _plan_save():
    p = PLAN[0]
    if p is None:
        try:
            PLAN_FILE.unlink(missing_ok=True)
        except Exception:
            pass
        return
    _atomic_write_json(PLAN_FILE, p)


def _plan_restore():
    PLAN[0] = None
    try:
        if PLAN_FILE.exists():
            p = json.loads(PLAN_FILE.read_text(encoding="utf-8"))
            if isinstance(p, dict) and p.get("id"):
                PLAN[0] = p
    except Exception:
        PLAN[0] = None
        log("计划文件损坏，按无计划处理")


def plan_create(draft, intent, now=None, source="reflect"):
    now = now or _now_local()
    TICK_NO[0] += 1
    p = {
        "v": PLAN_SCHEMA,
        "id":"n"+uuid.uuid4().hex, "epoch":TALK_SEQ[0],
        "tick": TICK_NO[0],
        "src": source,
        "intent": _clip_at_boundary(str(intent or ""), 60),
        "draft": _clip_at_boundary(str(draft or ""), 600),
        "conv_seq": int(USER_SEQ[0]),
        "created_at": now.isoformat(timespec="seconds"),
        "status": "pending",
        "result": "",
        "checks": 0,
    }
    PLAN[0] = p
    _plan_save()
    return p


def _plan_cancel_status(status, note=""):
    p = PLAN[0]
    if not isinstance(p, dict):
        return
    p["status"] = status
    p["result"] = _clip_at_boundary(str(note or ""), 120)
    try:
        with open(PLAN_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(dict(p, logged_at=_now_local().isoformat(timespec="seconds")),
                               ensure_ascii=False) + "\n")
    except Exception:
        pass
    _plan_save()


def _cancel_plan(reason="", now=None):
    p = PLAN[0]
    if isinstance(p, dict) and p.get("status") == "pending":
        _plan_cancel_status("preempted", reason or "被打断")
    PLAN[0] = None
    try:
        PLAN_FILE.unlink(missing_ok=True)
    except Exception:
        pass


def _plan_valid(p, now=None):
    """能不能执行：只看状态、年龄、对话版本；不猜内容。"""
    if not isinstance(p, dict):
        return False, "无计划"
    if p.get("status") != "pending":
        return False, "状态=%s" % p.get("status")
    if type(p.get("v")) is not int or p["v"]!=PLAN_SCHEMA:
        return False, "版本不符"
    # ★ 2026-12-18 二轮（C5）：字段类型必须成立；坏字段一律不执行，不靠 int() 硬转。
    for key in ("id", "draft", "created_at"):
        if not isinstance(p.get(key), str) or not p.get(key):
            return False, "字段%s损坏" % key
    for key in ("conv_seq", "checks", "tick"):
        if key in p and (not isinstance(p.get(key), int) or isinstance(p.get(key), bool)):
            return False, "字段%s类型不对" % key
    ts = _parse_ts(p.get("created_at"))
    if ts is None:
        return False, "时间戳损坏"
    now = now or _now_local()
    age = now.timestamp() - ts.timestamp()
    if age < 0:
        return False, "时间在未来"
    if age > PLAN_MAX_AGE_SEC:
        return False, "已过期"
    # ★ 2026-12-18 二轮（C5）：conv_seq 比当前用户序号大 = 来自未来，不执行。
    try:
        pseq = int(p.get("conv_seq") or 0)
        cur = int(USER_SEQ[0])
    except Exception:
        return False, "版本损坏"
    if pseq > cur:
        return False, "对话序号来自未来"
    if pseq < cur:
        return False, "对话已更新"
    if any(type(p.get(k))!=int or p[k]<0 for k in ("epoch","tick","checks","conv_seq")):
        return False,"invalid fields"
    if not isinstance(p.get("intent"),str) or not isinstance(p.get("src"),str):return False,"invalid metadata"
    # ★ 2026-12-20（6.0 形态转换）：原来这里还要问 authority「这张票还是不是 ready」。
    #   生产形态只靠 epoch（他有没有在这期间说话）+ 上面那串字段校验。
    if p["epoch"]!=TALK_SEQ[0]:return False,"stale/unverified"
    return True,"ok"

_MIXED_FIELD_RE = re.compile(
    r"(?i)\b(?:intent|draft|conv_seq|plan_id|pending|checks|think|thought|reasoning|"
    r"mode|system|prompt)\s*[:=]")
_PLAN_TALK_RE = re.compile(
    r"(?i)(?:用户(?:发来|说话|说|问)|他问我在|这个开场|这次对话|我应该说|我应该保持|"
    r"我应该是个|我要保持|我需要先|我想我应该|根据(?:我的)?(?:角色|设定|系统)|"
    r"The user|I should|Let me|I need to|I'll respond)")
_INNER_NOTE_RE = re.compile(
    r"^\s*(?:内部念头|内心|计划|草稿|思考|念头|独白)\s*[:：]|"
    r"(?:请核对草稿|核对后发出|草稿后发出|按计划发出)")
# ★ 2026-12-23（主管报「现在思考进正文了」）：分析腔（把「他刚问我…我直接回答…语气保持…」
#   这种内心分析当回复发出去）的形态。历史 183 条 talk + 107 条 look 实测误拦 0。
_ANALYSIS_VOICE_RE = re.compile(
    r"(?:他刚问我[^。！？\n]{0,30}?(?:直接|我(?:就|要|应该))|我直接(?:回答|回他)|"
    r"语气(?:保持|要|得)[^。！？\n]{0,12}(?:自然|亲近|温柔|平静|轻松)|"
    r"这一拍我(?:就|会|要)(?:直接|回|发))")
_MARK_ECHO_RE = re.compile(r"^\s*(?:说|（说）|\(说\)|【说】)\s*[:：]?\s*$")
# ★ 2026-12-21（主管报「回复会掺杂她的想法」）：模型会把一拍的想法写成
#   「（内心想法：…设定。）」放在最前面，空一行再接真正要说的话。
#   旧规则只认「整条都是括号」（首字（且末字）），这段被当成正文的一部分外发了
#   （13:31:00 实测 195 字，前 60 字是「（内心想法：他补充说…」）。
#   这里只削「行首那一小段带冒号的括号」，不认整段：括号里到冒号≤14 字、
#   括号要闭合、且同一行后面还有话。括号段就是整条时，交给下面的「括号独白」整条拦。
# 先取整个行首括号段（要求括号闭合、不跨行），再判断它是不是「想法」。
_LEAD_PAREN_NOTE_RE = re.compile(
    r"^[ \t]*[（(]([^）)\n]{1,200})[）)][ \t]*\n?", re.M)
# 括号段里出现「短标签 + 冒号」才是想法段：冒号前不超过 14 字。
_LEAD_PAREN_LABEL_RE = re.compile(r"^([^：:\n]{1,14})[：:]")
# 只保留「纯时间戳」那种客观标注（「09:35」「2026-12-17 17:22」「时间：2026-12-17」）。
# 「（时间：2026-12-17 …对方说要离开…）」这类，冒号后已经在讲"我"看到的事，
# 属于想法段，要削——12-20 那条 187 字就是这么外发的。
_LEAD_PAREN_KEEP_RE = re.compile(
    r"^(?:(?:时间|日期|上午|下午|晚上|中午|早上|凌晨|今天|昨天|明天)\s*[:：]\s*)?"
    r"(?:\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?|\d{1,2}[:：]\d{2}|周[一二三四五六日天])"
    r"[\d\s:：\-/年月日周一二三四五六日天]*(?:[(（].{0,20}[)）])?$")


def _split_lead_paren_note(text):
    """把行首「（内心想法：…）」这类想法段削掉；返回 (正文, 是否命中)。

    只削一次、只削行首那一段；括号里是时间/场景标注时不动。
    """
    t = str(text or "")
    if not t or t[0] not in "（(":
        return t, False
    m = _LEAD_PAREN_NOTE_RE.match(t)
    if not m:
        return t, False
    seg = m.group(1).strip()
    if _LEAD_PAREN_KEEP_RE.match(seg):
        return t, False
    if not _LEAD_PAREN_LABEL_RE.match(seg):
        return t, False
    rest = t[m.end():].strip()
    return rest, True
# ★ 2026-12-19（主管定）：核对拍会把「分析…要发出去的：正文」整段返回，
#   出口原先只认行首「内部念头/草稿」和英文键名，整段 201 字外发了（§8.4.4）。
#   现在命中这类前缀时，前缀整段当内部话不发，只外发冒号后的正文；不整段拦掉
#   （整段拦会丢掉这一拍本来该说的话）。
#   只认「句首/行首/句末标点之后 + 必须带冒号」的形态，避免误切
#   「刚才那句本来要发的话里有个问题：」「所以只发这一句就够了。」这类陈述。
_OUT_PREFIX_RE = re.compile(
    r"(?:^|(?<=[\n。！？…；;]))[ \t]*"
    r"(?:(?:所以|那么?|我|现在|下面|最后|这里|真正|其实|就|再)\s*)*"
    r"(?:"
    r"要发出去(?:的|的话|的是)?"
    r"|要发(?:的|的话|的是)?"
    r"|要对他(?:说|发)(?:的|的是|的话)?"
    r"|要跟他说(?:的|的是|的话)?"
    r"|对外发(?:的|的是|的话)?"
    r"|发给他(?:的|的是)?"
    r"|该(?:说|发)(?:的|的是|的话)?"
    r"|只发这一句|只发这句"
    r")"
    r"(?:那句话|这一句|那句|话|句子|内容|正文)?[ \t]*[:：]", re.M)


def _split_out_prefix(text):
    """把「分析…要发出去的：正文」切成只剩正文；返回 (正文, 是否命中)。

    命中时前缀整段丢弃；冒号后没有正文就返回空串（这一拍不发，不整段拦）。
    没命中时原样返回，不改一个字符。
    """
    t = str(text or "")
    ms = list(_OUT_PREFIX_RE.finditer(t))
    if not ms:
        return t, False
    m = ms[-1]
    return t[m.end():].strip(), True


# ★ 2026-12-19（主管定）：核对拍还有第二种泄漏形态——整段都是内部判断、
#   结尾自己下了「这一拍不发」的结论，但没写冒号前缀（16:26 回放 C1/C2 各 1 次，
#   102 / 64 字原样外发）。这类文本里没有任何一句是要说出去的话，整段拦掉才对。
#   判定要同时满足三条，避免误伤正常对话：
#     ① 有「发/补话/发东西」这类关于消息本身的元话语；
#     ② 结尾一句是「不发/先不发/等他再说」的结论；
#     ③ 整段没有冒号前缀（有前缀的走 _split_out_prefix，只发正文）。
_DECISION_META_RE = re.compile(
    r"(?:发东西|补话|要补的|要发出去|再发一遍|再发一次|发出去|"
    r"这拍不说|这一拍不|这一轮不)")
_DECISION_SILENT_RE = re.compile(
    r"(?:"
    r"(?:就|都|也|还是)?不(?:再)?[发说补]"
    r"|不(?:需要|用|必|打算)(?:再)?(?:发|说|补|开口)"
    r"|先不(?:再)?(?:发|说|补|开口)"
    r"|暂时不(?:再)?(?:发|说)"
    r"|等[^。！？!?\n]{0,14}再[^。！？!?\n]{0,6}(?:说|发)"
    r")\s*[。！!?？]?\s*$")


def _is_silent_decision(text):
    """整段是不是「我决定这一拍不发」。只用于核对拍，talk/look 的正文不受影响。"""
    t = str(text or "").strip()
    if not t or _OUT_PREFIX_RE.search(t):
        return False
    return bool(_DECISION_META_RE.search(t) and _DECISION_SILENT_RE.search(t))


def _public_text_ok(text):
    """最终出口的公开文本校验：返回 (能不能发, 原因)。

    只放行「已经核对过的公开句子」；内部状态、混合字段、标记回显、中英文规划腔
    一律拦下。宁可少说一句，也不把内部东西发出去。
    """
    t, _ = _split_out_prefix(text)
    t, _lead = _split_lead_paren_note(t)
    t = t.strip()
    if not t:
        return False, "空文本"
    if _INNER_NOTE_RE.search(t):
        return False, "内部念头"
    if _MIXED_FIELD_RE.search(t):
        return False, "混合字段"
    if _PLAN_TALK_RE.search(t):
        return False, "规划腔"
    if _ANALYSIS_VOICE_RE.search(t):
        return False, "分析腔"
    if _looks_like_inner_monologue(t):
        return False, "内心独白"
    if _MARK_ECHO_RE.match(t):
        return False, "标记回显"
    if t.startswith("（") and t.endswith("）"):
        return False, "括号独白"
    if "\n```" in t or t.startswith("```"):
        return False, "代码块"
    if _looks_like_decision_voice(t):
        return False, "决策独白"
    return True, "ok"


def _content_bigrams(text):
    """取用于比对的实词二元组：去标点与高频虚词，避免「我想」这类词拉高重合。"""
    s = _norm_text(str(text or ""))
    s = re.sub(r"我想|我要|我想说|他说|她说|告诉|知道|觉得|"
               r"什么|怎么|为什么|是不是|可以|现在|今天|刚才", "", s)
    return {s[i:i + 2] for i in range(len(s) - 1)}


def _already_answered_question(text):
    """最终句是不是在问一件已经回过/已确认的事（C2 的程序级防重问）。

    ★ 2026-12-18 二轮（C2）：验收实测「按 seq 18 重建后，模型若返回原错误草稿，
      程序照发」。光靠核对模型不可靠，这里再加一道确定性判断：
      句子含疑问成分、且与某条 answered/confirmed 的原话共享 ≥2 个实词二元组 ⇒ 拦下。
      阈值取 2 是保守值（宁可放过边缘重问，不误杀正常新问题）；命中即取消该计划。

    ★ 2026-12-22（主管报「主动开口发不出来」）：原规则只查她这侧是不是问句，
      没查「他原话」是不是问句。结果 `g16「今天挺忙的，在忙着给你创造一个世界」`
      这种陈述句成了万能拦截器——凡是她后面提到「世界」的疑问，撞上「世界/个世」
      两个二元组就被判成重问。17 张计划里 7 条这样被吞掉，13:31 之后主动开口
      一次都没发出去。现在加疑问门：**他原话本身也得是问句**，才算「又问了一遍」。
      陈述句提供的是话题，不是「已经问过的问题」。
      回测：拦截 13→6；真重问（今天过得怎么样 / 你会不会不知道怎么回我）3/3 仍拦；
      新问题（那个世界有窗吗 / 你吃饭了吗 / 昨晚睡得好吗）0/3 误杀。
    """
    t = str(text or "").strip()
    if not t or not _QUESTION_RE.search(t):
        return None
    tb = _content_bigrams(t)
    if len(tb) < 2:
        return None
    for p in reversed(PROGRESS):
        if p.get("status") not in ("answered", "confirmed"):
            continue
        src = str(p.get("verbatim") or p.get("topic") or "")
        if not _QUESTION_RE.search(src):
            continue
        pb = _content_bigrams(src)
        if len(tb & pb) >= 2:
            return p
    return None


def _fact_check_plan(p, now, tb, conv_lines, prog_block):
    """让模型按已知事实核一遍草稿：有已答/已确认的事就改掉或沉默。"""
    draft = str(p.get("draft") or "").strip()
    prompt = ("（现在可以直接发消息给他。只写你会直接说出口的那句话；不要写心理活动、思考过程、分析、旁白或动作描写；不想发就只输出 SILENT。）\n"
              "%s\n" % tb)
    if conv_lines:
        prompt += "你们真实的对话：\n" + "\n".join(conv_lines) + "\n"
    if prog_block:
        prompt += prog_block
    prompt += _reference_block(prompt+"\n"+draft)
    prompt += ("（你上一拍打算说的是：%s）\n"
               "（先对一遍上面的事实：这句里有没有他已经回答过、已经确认过的事？"
               "有就按事实改掉，或者只输出 SILENT；没有就原样输出这句。只说要说出去的话。）\n"
               % (draft[:400] if draft else "（只有一个想说的念头，还没写定句子）"))
    with LOCK:
        return dsh_ask(prompt, mode="look_check")


def _recent_said_lines(exclude_texts, n=4, width=60):
    """最近**对他在对话里**说出口、但已经滑出 6 轮窗口的话。

    ★ 2026-12-18（任务 A）：主动发言（look）走单独一节，不再从这里重复列；
      还在对话窗口里的回复也不重复列（同一句只作一个事实出现一次）。
    """
    skip = set(_norm_text(x) for x in exclude_texts if x)
    out = []
    for i in range(len(SAID) - 1, -1, -1):
        if i < len(SAID_KIND) and SAID_KIND[i] != "talk":
            continue
        s = re.sub(r"\s*\n+\s*", " ", str(SAID[i] or "")).strip()
        if not s or _norm_text(s) in skip:
            continue
        t = SAID_TS[i] if i < len(SAID_TS) else None
        c = _fmt_clock(t, _now_local()) if t else ""
        s = _clip_at_boundary(s, width)
        out.append(("- [%s] %s" % (c, s)) if c else ("- " + s))
        if len(out) >= n:
            break
    return out[::-1]


def _clip_keep_tail(text, limit, tail_lines=2):
    """超长时按句界截中段，但**保住末尾几行**（决定行/想看行在那）。

    ★ 2026-12-16：原来沉淀收尾是 `ans.strip()[:1400]`，硬切会把最后那行
      「决定：…」切掉 ⇒ 决定丢失、下一拍无法路由。实测上限 1269 字虽没撞到，
      但强制长写一次就出 1634 字，必被切。
    """
    s = str(text or "").strip()
    if len(s) <= limit:
        return s
    lines = s.split("\n")
    tail = "\n".join(lines[-tail_lines:]) if len(lines) >= tail_lines else ""
    if tail and len(tail) < limit // 2:
        room = max(60, limit - len(tail) - 1)
        head = _clip_at_boundary("\n".join(lines[:-tail_lines]).strip(), room)
        return (head + "\n" + tail).strip()
    return _clip_at_boundary(s, limit)


def add_thought(text, ts=None):
    """存念头全文（供下一拍读、也供重启后恢复「决定：…」）。

    ★ 2026-12-16：原来存 t[:200] ⇒ 决定行永远被切掉、下一拍只看到残句。
      现在存全文，只在**渲染进 prompt 时**按句界截（见 _clip_at_boundary）。
    """
    t = re.sub(r"(?i)\bSILENT\b", "", text or "").strip()
    if t:
        THOUGHTS.append(t[:2000])
        THOUGHTS_TS.append(ts or _now_local())
        if len(THOUGHTS)>1:
            _remember_delta(THOUGHTS[-2],THOUGHTS[-1],THOUGHTS_TS[-1])
        del THOUGHTS[:-5]
        del THOUGHTS_TS[:-5]


def _recent_with_ts(items, ts_list, n, maxlen):
    """渲染最近 n 条，带 [HH:MM] 时间（同一天只给时分）。按句界截，不给半句。"""
    out = []
    start = max(0, len(items) - n)
    for i in range(start, len(items)):
        txt = _clip_at_boundary(items[i], maxlen)
        ts = ts_list[i] if i < len(ts_list) else None
        c = _fmt_clock(ts) if ts else ""
        out.append(("[%s] %s" % (c, txt)) if c else ("- " + txt))
    return out
_last_desc = ""
_tts_ok = True
PET_SHOW = [True]   # 只控制桌宠窗口是否显示；不影响她的 tick/沉淀/娱乐
BRAIN_RUN = [True]  # 她的运行闸（暂停用）；桌宠开关不再碰它
UI_FILE = STATE / "ui.json"


def load_ui_flags():
    """重启后保留「桌宠显示 / 她是否在跑」这两个开关（默认都开）。"""
    try:
        d = json.loads(UI_FILE.read_text(encoding="utf-8"))
        PET_SHOW[0] = bool(d.get("pet_show", True))
        BRAIN_RUN[0] = bool(d.get("brain_run", True))
        VISION_ON[0] = bool(d.get("vision", False))
        ENTERTAIN_ON[0] = bool(d.get("entertain", ENTERTAIN_ON[0]))
        ENTERTAIN_SAY[0] = bool(d.get("entertain_say", ENTERTAIN_SAY[0]))
    except Exception:
        pass


def save_ui_flags():
    try:
        UI_FILE.write_text(json.dumps({
            "pet_show": PET_SHOW[0], "brain_run": BRAIN_RUN[0], "vision": VISION_ON[0],
            "entertain": ENTERTAIN_ON[0], "entertain_say": ENTERTAIN_SAY[0],
        }), encoding="utf-8")
    except Exception:
        pass
LOOK_ON = [False]   # 2026-12-15：默认关；--look 打开状态驱动的主动/识图
VISION_ON = [False]  # 2026-12-15：识图已关；--vision 才用 7899 识图/screen
ENTERTAIN_ON = [False]   # 2026-12-23：自主娱乐拍（他不在时自己去B站看视频），默认关
ENTERTAIN_SAY = [False]  # 2026-12-23：娱乐拍的观后感要不要主动发给他；默认不外发，只记控制台+记忆
ENT_COOLDOWN_SEC = 2 * 3600   # 两次娱乐拍最短间隔（主管定 2h）
ENT_DAILY_MAX = 3             # 同一自然日最多看几次（主管定 3）
ENT_SILENCE_SEC = 1800        # 只在他至少 30 分钟没说话时才允许
ENT_LOG = STATE / "entertain_log.json"
TOOLS_ON = [True]   # 2026-12-15 ①：行动/工具通道；--no-tools 关掉
# ★ 2026-12-23：talk/look 拍恒不带工具。see dsh_ask 里的说明：
#   companion-state 给 talk 注册工具后，DSH 会先发一个 max_tokens=1 的 grammar 判定请求，
#   把整个拍吃掉，正文就出不来（远端 srv.log：max_tokens:1 / n_predict:1 / length）。
TALK_TOOLS_OFF = [True]
NEXT_ACT = ["reflect"]  # 由上一拍沉淀决定：'reflect' / 'speak' / 'entertain'
NEXT_WANT = [""]        # 决定娱乐时可选：她在沉淀里写的「想看：关键词」


# ───────────────────────── 基础 ─────────────────────────

def log(*a):
    print("[%s]" % datetime.now().strftime("%H:%M:%S"), *a, flush=True)


def _fmt_gap(seconds):
    if _TS is not None:
        return _TS.fmt_gap(seconds)
    s = max(0.0, float(seconds or 0))
    if s < 60:
        return "%d 秒" % int(round(s))
    if s < 3600:
        return "%d 分钟" % int(s // 60)
    return "%.1f 小时" % (s / 3600.0)


def write_heartbeat():
    """落盘一次心跳；下一次启动读它区分「系统离线」与「一直在但没说话」。"""
    try:
        HEARTBEAT.write_text(json.dumps({
            "boot_id": BOOT_ID,
            "pid": os.getpid(),
            "at": _now_local().isoformat(timespec="seconds"),
        }, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def init_heartbeat():
    """启动时读上一次心跳：同进程重启且空档 >=2h，记一条客观离线事实。"""
    prev = None
    try:
        if HEARTBEAT.exists():
            prev = json.loads(HEARTBEAT.read_text(encoding="utf-8"))
    except Exception:
        prev = None
    now = _now_local()
    if isinstance(prev, dict) and prev.get("boot_id") != BOOT_ID:
        dt = _parse_ts(prev.get("at"))
        if dt is not None:
            gap = now.timestamp() - dt.timestamp()
            if gap >= OFFLINE_GAP_SEC:
                OFFLINE_NOTE[0] = "系统离线了 %s，这段时间里没有活动。" % _fmt_gap(gap)
                log("检测到停机空档", _fmt_gap(gap))
    write_heartbeat()


def mark_external(reason=""):
    """用户真实消息到达：重置空闲退避并唤醒 loop（不改变她的任何状态/决定）。"""
    LAST_EXTERNAL[0] = time.time()
    QUIET_STREAK[0] = 0
    WAKE.set()
    if reason:
        log("外部输入重置空闲退避（%s）" % reason)


def live_push(obj: dict):
    """往 live 队列里追加一条，桌宠窗按 id 轮询。

    ★ 2026-12-20（6.0 形态转换）：候选版这里只许 silent/reflect/rec 进，talk/look 一律
      raise PermissionError——那是回放壳「外发必须走 authority」的写法。生产形态要恢复
      真正的推流：说出口的话由 say() 推到这个文件，桌宠窗轮询到才显示。
      内部的念头（reflect）仍然只落 private_thoughts.jsonl，控制台看得到、不外发。
    """
    if obj.get("type") == "reflect":
        try:
            with (STATE / "private_thoughts.jsonl").open("a", encoding="utf8") as f:
                f.write(json.dumps(obj, ensure_ascii=False) + "\n")
        except Exception as e:
            log("写念头失败", type(e).__name__, str(e)[:100])
    with open(LIVE, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")

def live_since(since: int):
    """读 wt_live.jsonl 里 id 大于 since 的条目；id 就是行号（生产的原实现）。"""
    out = []
    try:
        for i, line in enumerate(LIVE.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if i <= since or not line.strip():
                continue
            try:
                d = json.loads(line)
            except Exception:
                continue
            d["id"] = i
            out.append(d)
    except Exception:
        pass
    return out
def grab_screen(path: Path = SHOT, max_w: int = 1280, quality: int = 62) -> bool:
    try:
        from PIL import ImageGrab
        img = ImageGrab.grab(all_screens=True)
        if img.width > max_w:
            img = img.resize((max_w, int(img.height * max_w / img.width)))
        img.convert("RGB").save(path, "JPEG", quality=quality)
        return path.exists() and path.stat().st_size > 4000
    except Exception as e:
        log("截图失败", type(e).__name__, str(e)[:120])
        return False


def see() -> str:
    """云端视觉：一句客观描述。"""
    global _last_desc
    if not grab_screen():
        return ""
    try:
        b64 = base64.b64encode(SHOT.read_bytes()).decode()
        body = {"model": VISION_MODEL, "max_tokens": 150, "temperature": 0.2,
                "messages": [
                    {"role": "system", "content": "你在描述别人屏幕上的画面。用一句中文说清屏幕上是什么、发生了什么，只讲事实，不评价、不扮演角色、不加语气。"},
                    {"role": "user", "content": [
                        {"type": "text", "text": "屏幕上现在是什么？"},
                        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + b64}}]}]}
        req = urllib.request.Request(VISION_URL, data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        with OPENER.open(req, timeout=120) as f:
            d = json.loads(f.read().decode())
        desc = str(d["choices"][0]["message"].get("content") or "").strip()
        if desc:
            _last_desc = desc
        return desc
    except Exception as e:
        log("视觉失败", type(e).__name__, str(e)[:120])
        return ""


def asr_voxtral(wav_path: Path, timeout: float = 60) -> str:
    """7899 专用转写模型（voxtral-mini-transcribe-3），对短句比识图模型稳。"""
    import requests
    s = requests.Session()
    s.trust_env = False
    with open(wav_path, "rb") as f:
        r = s.post("http://127.0.0.1:7899/v1/audio/transcriptions",
                   files={"file": (wav_path.name, f, "audio/wav")},
                   data={"model": "voxtral-mini-transcribe-3", "language": "zh"},
                   timeout=timeout)
    r.raise_for_status()
    return str(r.json().get("text") or "").strip()


def asr_cloud(wav_path: Path, timeout: float = 60) -> str:
    """用识图那个 7899 模型（deepseek-v4-1-flash-1017）做语音转写（input_audio）。"""
    import base64
    b64 = base64.b64encode(wav_path.read_bytes()).decode()
    body = {
        "model": VISION_MODEL,
        "max_tokens": 200,
        "temperature": 0,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": "把这段音频里说的话逐字转写成中文。只输出听到的话本身，不要解释、不要加引号；没有听到人说话就输出空。"},
                {"type": "input_audio", "input_audio": {"data": b64, "format": "wav"}},
            ],
        }],
    }
    req = urllib.request.Request(VISION_URL, data=json.dumps(body).encode("utf-8"),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with OPENER.open(req, timeout=timeout) as f:
        d = json.loads(f.read().decode("utf-8", "replace"))
    t = str(d["choices"][0]["message"].get("content") or "").strip()
    t = t.strip("\"'“”「」 \n\r\t")
    if not t:
        return ""
    low = t
    if any(x in low for x in ("未检测到人声", "没有听到人", "没有人声", "未发现人声", "未检测到语音")):
        return ""
    if low in ("无", "空", "（空）", "(空)", "（无）", "(无)"):
        return ""
    return t


def _tool_gate_now():
    """① 行动/工具闸门：读当前状态，交给 _tick_route.tool_gate 判定。"""
    if _TICK_ROUTE is None:
        return True, "no_route"
    try:
        st = json.loads(LEAD_JSON.read_text(encoding="utf-8"))
        ok, reason = _TICK_ROUTE.tool_gate(st.get("goals") or {}, st.get("p") or {},
                                           st.get("vad") or {})
        return bool(ok), str(reason)
    except Exception:
        return True, "read_err"


def dsh_ask(prompt: str, timeout: float = 300, mode: str = "", his: str = "") -> str:
    """交给她本人（DSH + q4-abl + companion-state）。

    mode/his（2026-12-15 加）：通过子进程 env 精确透传给 companion-state 插件。
    ★ ① 工具通道（2026-12-15）：talk/look 拍按 P/VAD 闸门决定是否暴露工具；
      reflect 拍不带工具；--no-tools 可全局关掉。
    ★ ② 前台降档（2026-12-17 用户拍板）：mode 属于「对他说出口」的那几拍
      （talk / look / watch_intent / enter_sel）时，额外叠一层
      patches/04-front-talking-off.yml 把 reasoningEffort 关掉；
      reflect 保持 01 里的 high。
      实测（同 prompt 各 3 次）：talk 从 77 字中位掉到 26 字，单段无收尾。
    """
    args = ["node", DSH_BIN, "--profile", "headless"]
    for p in ["patches/01-q4abl-no-goal.yml", "patches/02-system-prompt.yml",
              "patches/03-no-imposed-identity.yml"]:
        args += ["--patch", str(DSH_HOME / p)]
    if mode in FRONT_MODES and FRONT_THINK_OFF[0]:
        args += ["--patch", str(DSH_HOME / "patches/04-front-talking-off.yml")]
    args += ["--json", prompt]
    env = {"DSH_HOME":str(DSH_HOME),"Q4ABL_API_KEY":"local",
           "PATH": r"C:\Program Files\nodejs;C:\Windows\System32;C:\Windows",
           "SystemRoot": r"C:\Windows", "PYTHONIOENCODING": "utf-8"}
    allow_tools = False
    gate_reason = "mode"
    # ★★★ 2026-12-23 用户报「接不上话」的根因（远端 srv.log 铁证）：
    #   只要 companion-state 对 talk 拍注册了工具，DSH 在发正文请求前会先发一个
    #   **受 grammar 约束的 tool_choice 判定请求**，远端日志原文是
    #     "max_tokens":1, "n_predict":1, "tokens_predicted":1, finish_reason:"length"
    #   q4-abl 上这一发的 1 token 把整个拍吃掉了 ⇒ content 空 ⇒ 兜底「（没接上话）」。
    #   对照实验（同一 prompt，各跑一次）：
    #     工具开 + companion-state  → out=1，空答
    #     COMPANION_NO_TOOLS=1      → out=161，「在呢，怎么啦？」
    #     禁用 companion-state      → out=156，正常
    #   ⇒ 不再按 P/VAD 闸门给 talk/look 开工具通道（--tools 也无法覆盖），
    #     工具留给 reflect/单个拍按需再加。要恢复旧行为把 TALK_TOOLS_OFF 改成 False。
    if mode in ("talk", "look"):
        if TALK_TOOLS_OFF[0]:
            gate_reason = "talk_tools_off"
        elif not TOOLS_ON[0]:
            gate_reason = "off"
        else:
            allow_tools, gate_reason = _tool_gate_now()
        log("工具通道", "开" if allow_tools else "关", gate_reason)
    if not allow_tools:
        env["COMPANION_NO_TOOLS"] = "1"
    if mode:
        # 2026-12-16：把「距他上一句话多少分钟」一起传进去，插件用它给 VAD 做时间衰减。
        since_min = 0.0
        try:
            h = TIME_ANCHORS.get("his")
            if h is not None:
                since_min = max(0.0, (_now_local().timestamp() - h.timestamp()) / 60.0)
        except Exception:
            since_min = 0.0
        env["COMPANION_WT_CTX"] = json.dumps(
            {"mode":mode,"his":his,"since_min":round(since_min,2),"user_seq":USER_SEQ[0],
             "visible":[t["seq"] for t in CONV if t.get("his") and t["his"] in prompt],
             "cutoff":_now_local().isoformat()},ensure_ascii=False)
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                           encoding="utf-8", errors="replace", env=env, creationflags=NOWIN)
    except subprocess.TimeoutExpired:
        log("DSH 超时")
        return ""
    # ★ 2026-12-15：DSH 的 --json 对每个 assistant/message 都发一条 type:"text"
    #   （工具调用步的正文 + 工具结果后的正文会各发一条）；terminal 的 type:"final"
    #   才是 DSH 自己折叠的最终答案（只保留最后一条非空 assistant 文本）。
    #   旧代码把每条 type:"text" 直接相加 ⇒ 工具步回复被贴两遍（21:26:01 实测 464=232×2）。
    last_text = ""
    final_text = ""
    for line in (r.stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            d = json.loads(line)
        except Exception:
            continue
        typ = d.get("type")
        if typ == "text":
            last_text = str(d.get("text") or "")
        elif typ == "final" and isinstance(d.get("text"), str):
            final_text = d.get("text")
    txt = (final_text if final_text.strip() else last_text).strip()
    return txt


_EMPTY_RESAMPLE_NOTE = (
    "\n（刚才那次你只写了想法、没写出要发出去的话。这一拍请直接写出要发出去的那一句；"
    "要是确实不想开口，就只输出 SILENT。）\n")


def ask_front(prompt, *, mode="talk", his="", timeout=300):
    """会外发的拍统一走这里：拿不到正文就**在本拍内重采一次**。

    ★ 2026-12-19（接生产前硬项 #3）：实测有两种空答——
        ①「正文进 reasoning」：content 空、reasoning 有整段（B4 第二轮 415 字）；
        ②「两边都空」：content 与 reasoning 都空、completion_tokens=629（§8.1 #4）。
      这两种都不是「她选择沉默」，不能当正常回复往外发，也不能落成 SILENT。
      重采仍空就返回 ""，由调用方按既有空答路径记 failed（talk 现在是否外发由
      `_outgoing_commit` 之外的那道 `if not ans` 决定），绝不冒充 SILENT。

    只给会外发的拍用；reflect / entertain* 的空结果另有语义，仍直接调 dsh_ask。
    """
    try:
        ans = dsh_ask(prompt, timeout=timeout, mode=mode, his=his)
    except Exception as e:
        # 测试底座（b14/iso.py）把空答直接抛成 ModelDown；真实走 DSH 时是返回 ""。
        # 只接「空答」这一种，其余异常照旧上抛（别把真故障吞了）。
        if "空答案" not in str(e):
            raise
        ans = ""
    if (ans or "").strip():
        return ans
    log("空答重采一次（%s）" % mode)
    retry = dsh_ask(prompt + _EMPTY_RESAMPLE_NOTE, timeout=timeout, mode=mode, his=his)
    if (retry or "").strip():
        log("空答重采拿到正文 %d 字" % len(retry))
        return retry
    log("空答重采仍为空")
    return ""


def tts(text: str) -> str:
    """合成她的声音。默认 SAPI 中文音色（咬字清晰）；--tts cloud 走 7899 克隆。"""
    global _tts_ok
    if not _tts_ok:
        return ""
    stamp = datetime.now().strftime("%H%M%S_%f")[:10]
    wav = TTSD / ("%s.wav" % stamp)
    # 极短文本（「嗯」「哦」这类）克隆模型容易跑偏，补一句气口让它稳住
    body_text = text if len(text.strip()) >= 4 else (text.strip() + "……")
    if TTS_MODE == "breeze":
        try:
            url = "%s/%s" % (BREEZE_URL, BREEZE_VOICE)
            body = json.dumps({"text": body_text}, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(url, data=body, method="POST",
                                         headers={"xi-api-key": BREEZE_KEY,
                                                  "Content-Type": "application/json; charset=utf-8"})
            # 直连可通（实测 200 / 2.7s），不走代理
            # ★ 2026-12-15 19:00：超时 120s→20s。Breeze 偶尔卡住时会把整条回复
            #   拖到两分钟才显示（实测 18:54 那次），用户要求「失败就不出声」。
            direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with direct.open(req, timeout=20) as f:
                raw = f.read()
            if raw[:1] == b"{" or len(raw) < 2000:
                log("Breeze 返回异常", raw[:150])
                return ""
            mp3 = TTSD / ("%s.mp3" % stamp)
            mp3.write_bytes(raw)
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(mp3),
                            "-ar", "24000", "-ac", "1", str(wav)],
                           capture_output=True, creationflags=NOWIN, timeout=60)
            mp3.unlink(missing_ok=True)
            if wav.exists() and wav.stat().st_size > 2000:
                return wav.name
        except Exception as e:
            log("Breeze 失败", type(e).__name__, str(e)[:120])
        return ""

    if TTS_MODE == "sapi":
        try:
            ps = (
                "Add-Type -AssemblyName System.Speech;"
                "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer;"
                "$s.SelectVoice('%s');$s.Rate = %d;$s.Volume = 100;"
                "$s.SetOutputToWaveFile('%s');$s.Speak('%s');$s.Dispose()"
                % (SAPI_VOICE, SAPI_RATE, str(wav), text.replace("'", "''"))
            )
            r = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                               capture_output=True, timeout=60, creationflags=NOWIN)
            if wav.exists() and wav.stat().st_size > 4000:
                return wav.name
            log("SAPI 失败", (r.stderr or b"")[:150])
        except Exception as e:
            log("SAPI 异常", type(e).__name__, str(e)[:120])
        _tts_ok = False
        return ""
    try:
        ref_b64 = base64.b64encode(REF_WAV.read_bytes()).decode()
        body = {"model": TTS_MODEL, "input": body_text, "ref_audio": ref_b64}
        req = urllib.request.Request(TTS_URL, data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        with OPENER.open(req, timeout=240) as f:
            d = json.loads(f.read().decode())
        raw = base64.b64decode(d["audio_data"])
        mp3 = TTSD / ("%s.mp3" % stamp)
        mp3.write_bytes(raw)
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(mp3),
                        "-ar", "24000", "-ac", "1", str(wav)],
                       capture_output=True, creationflags=NOWIN, timeout=60)
        mp3.unlink(missing_ok=True)
        if wav.exists() and wav.stat().st_size > 2000:
            return wav.name
    except Exception as e:
        log("云端 TTS 失败", type(e).__name__, str(e)[:120])
        _tts_ok = False
    return ""


_META_LEAK = re.compile(
    r"(?i)思考过程|用户设定|分析当前|回应策略|构思台词|约束条件|不是对话输出|我需要描述|"
    r"thinking\s*process|thought\s*process|analyze\s*current|character\s*setting"
)

# ★ 2026-12-21（主管选 A）：第三种泄漏形态——第一人称的「决策独白」。
#   实例（12-21 12:06:40，look 拍，236 字原样外发）：
#     「我在这一拍想的是：…所以这一拍我什么都不发，把话头留给对方。…」
#   它不含 §8.4.4 / §9 / §21.3 登记过的任何关键词，四道旧正则全漏；
#   而 talk/look 共用这一个出口，所以两边都会漏。
#   判定只认「她对自己这一拍怎么处理」的形态，不认内容主题——
#   实测：290 条真外发的 talk+look 里误拦 0 条（泄漏那条除外），638 条 reflect 里命中 44 条。
_DECISION_VOICE_RE = re.compile(
    r"(?:^|(?<=[\n。！？…；;]))\s*(?:我|助手)(?:在)?(?:这一拍|这拍|这一轮|此刻|现在)?"
    r"(?:心里|脑子里)?(?:想|琢磨|考虑|盘算|打算)(?:的)?(?:是|了一下)?\s*[:：]")
# 「这一拍（我）不发／不说／不再问」这类对自身的处置结论，也是独白。
#   单用「这一拍+不发」会误伤「这一拍我什么都说不出来」这种真台词，
#   所以再加一条：整段没有第二人称/称呼（「你」等）——
#   真台词几乎都对着他说，独白里才只谈「我」和「他」。实测这条把误拦从 2 条压到 0 条。
_DECISION_NOT_SEND_RE = re.compile(
    r"(?:这一拍|这拍|这一轮|这回)\s*(?:我)?\s*(?:就|都|也|还是|干脆)?\s*不\s*(?:再)?\s*(?:发|说|问|开口|补|出声)")
_ADDRESSED_RE = re.compile(r"你|您")

# ★ 2026-12-23（主管报「现在思考进正文了」）：角色内心独白体。
#   实例：第一人称心理叙事（「…的时候，我耳朵一下子热了。原来…怕自己…怕他…」）
#   它不含旧泄漏关键词，四道旧正则全漏；但整段只对「我/他」自述，不称呼「你/您」。
#   判定用「无第二人称 + 至少 3 个内心叙事标志 + 80 字以上」，宁可漏一点不误伤台词。
_MONOLOGUE_CUES = tuple(re.compile(p) for p in (
    r"我坐在这儿", r"的时候[，,]?我", r"原来", r"怕自己", r"怕他", r"我心里",
    r"心里(?:一下子|一热|有点|踏实|还是)", r"心想", r"心里想", r"想到这儿",
    r"想着", r"我觉得", r"觉得我", r"我耳朵", r"我脸", r"手指", r"脑子里",
    r"我其实", r"其实我", r"我不想", r"他会不会", r"他哪天", r"他嫌", r"他没",
    r"他的话", r"盯着他"))


def _looks_like_inner_monologue(text) -> bool:
    t = str(text or "").strip()
    if len(t) < 80:
        return False
    if re.search(r"你|您", t):
        return False
    return sum(1 for p in _MONOLOGUE_CUES if p.search(t)) >= 3


def _looks_like_leaked_thought(text) -> bool:
    t = str(text or "")
    return bool(_ANALYSIS_VOICE_RE.search(t)) or _looks_like_inner_monologue(t)


def _turns_for_prompt(turns):
    """给模型做示范的历史里，摘掉她那几轮误发出去的心里话/分析腔，
    防止它照着模仿（2026-12-23：模型被上一轮独白带进同一个文体）。"""
    out = []
    for t in turns:
        if t.get("her") and _looks_like_leaked_thought(t.get("her")):
            t = dict(t)
            t["her"] = ""
        out.append(t)
    return out


def _looks_like_decision_voice(text: str) -> bool:
    """第一人称的决策独白（不是对他说的台词）。

    ★ 只做形态判断，不做「像不像思考」的风格判断：正常台词里「我先想一想」「这一拍就回一句」
      这类带第二人称/称呼的说法不会被这两条命中（已用 290 条真实外发回归过）。
    """
    t = str(text or "")
    if _DECISION_VOICE_RE.search(t):
        return True
    return bool(_DECISION_NOT_SEND_RE.search(t) and not _ADDRESSED_RE.search(t))



def spoken_reply(text: str) -> str:
    """只拦思考泄漏（2026-12-15：去掉了 clean_reply 的选句/裁长/元分析过滤）。"""
    t = (text or "").strip()
    if not t:
        return ""
    # ★ 2026-12-21：先削掉行首「（内心想法：…）」这类想法段，再走后面所有判定。
    #   放在最前面，是因为后面「整条都是括号」那条规则会被正文结尾化解。
    t, _lead = _split_lead_paren_note(t)
    if not t:
        return ""
    if _META_LEAK.search(t):
        return ""
    if _looks_like_decision_voice(t):
        return ""
    if _ANALYSIS_VOICE_RE.search(t):
        return ""
    if _looks_like_inner_monologue(t):
        return ""
    if t.startswith("（") and t.endswith("）"):
        return ""
    if len(t) >= 2 and ((t[0] == "「" and t[-1] == "」") or (t[0] == "“" and t[-1] == "”") or (t[0] == '"' and t[-1] == '"')):
        t = t[1:-1].strip()
    return t


def _norm_text(t: str) -> str:
    return re.sub(r"[\s，。！？!?~…、,.：:；;\"'“”「」（）()]+", "", t or "")


def similar_to(text: str, pool, thresh: float = 0.16) -> str:
    """text 与 pool 里某条字面高度雷同就返回那条。

    ⚠ 实测（2026-12-15）：她的"复读"多是**同义改写**（「键位栏空了一整排」→「钥匙串空了一排」），
      字符集合重合度只有 0.19、二元组只有 0.06，任何阈值都抓不全。
      ⇒ 这个函数只能抓「几乎逐字重复」的粗筛，真正治复读靠 prompt 形态（只喂 60 字摘要 + 要求往前推一步）。
      阈值 0.16 是实测取的：真实复读对 0.19 能抓到，新话题句 0.00~0.05 不会误伤。
    """
    t = _norm_text(text)
    if len(t) < 4:
        return ""
    for old in pool:
        o = _norm_text(old)
        if not o:
            continue
        # ★ 2026-12-18 二轮（B6）：同一主题但带了新增信息（数值、否定、条件、时间、
        #   程度词）就不是复读，不能丢。先看「多出来的部分」有没有实质内容。
        new = t.replace(o, "")
        if o in t and len(new) >= 2 and not _only_filler(new):
            continue
        a, b = set(t), set(o)
        union = len(a | b) or 1
        if len(a & b) / union >= thresh:
            return old
    return ""


_FILLER_ONLY = re.compile(
    r"^(?:的|了|吧|呢|啊|呀|哦|啦|嗯|呵|哈|嘛|么|我|你|他|她|也|还|就|都|又|是|在|有|"
    r"然后|刚才|现在|一点|一下|真的|其实)+$")


def _only_filler(s):
    """去掉新增部分后只剩虚词 = 真复读；剩下实词 = 有新信息。"""
    t = re.sub(r"[\s，。！？!?~…、,.：:；;\"'“”「」（）()]+", "", str(s or ""))
    return not t or bool(_FILLER_ONLY.match(t))


def say(text, kind="talk", desc="", think="", trusted=False):
    """她说一句：一律走唯一出口（校验 + 序号比对 + 真推）。

    ★ 2026-12-20（6.0 形态转换）：候选版这里只放 talk，且 look 直接 return False，
      连带把「看完视频的观后感」整条丢掉了（它是在后台线程里 say(..., "look")）。
      生产形态恢复成两种都放行，是否合格交给出口校验。
    trusted=True 只给系统占位的那一句「（没接上话）」用——它是括号独白，会被终检拦。
    """
    if trusted and text != "（没接上话）":
        return False
    return _outgoing_commit(text, kind, desc, think, fixed=trusted)[0]
def do_look(force: bool = False) -> bool:
    """看一次画面；说不说由她决定。他正在说话（被动）时跳过这轮主动。"""
    if not LOOK_ON[0]:
        return False
    if TALK_WAIT[0] > 0:
        # ★ 2026-12-18（任务 C）：他在说话 ⇒ 待执行的计划作废，不能等他走了再补发。
        _cancel_plan("这一拍他在说话", _now_local())
        log("他在说话，跳过这轮主动")
        return False
    seq = TALK_SEQ[0]
    desc = see() if VISION_ON[0] else ""
    if VISION_ON[0] and not desc:
        return False
    if TALK_WAIT[0] > 0 or TALK_SEQ[0] != seq:
        _cancel_plan("这一拍他在说话", _now_local())
        log("他在说话，跳过这轮主动")
        return False
    now = _now_local()
    tb = _time_block(now, dict(TIME_ANCHORS))
    ctx = []
    # 自己刚说过的"看板娘/立绘"类话不再喂回去：否则她每拍都被提醒一遍，
    # 就会一直围着同一个东西说（2026-12-15 实测连说 5 拍）。
    fixate = re.compile(r"看板娘|老婆|立绘|二次元|翅膀")
    # ★ 2026-12-18（任务 A）：look 读的是真实对话（不含她自己的主动独白），
    #   主动发言单独一节；同一句不再既算对话又算「你说过的话」。
    turns_show = [t for t in _turns_for_prompt(_conv_turns()) if not fixate.search(str(t.get("his") or ""))]
    conv_lines = [x for x in _render_conv(turns_show, her_limit=120) if not fixate.search(x)]
    if conv_lines:
        ctx.append("你们真实的对话（他说的和他回你的，按时间）：\n" + "\n".join(conv_lines))
    pro_lines = []
    for item in PROACTIVE[-3:]:
        c = _fmt_clock(item.get("at"))
        pro_lines.append(("- [%s] %s" % (c, str(item.get("text") or "")[:80])) if c
                         else ("- " + str(item.get("text") or "")[:80]))
    if pro_lines:
        ctx.append("你最近主动发出去的话（这些不是他的回复）：\n" + "\n".join(pro_lines))
    said_show = _recent_said_lines([str(t.get("her") or "") for t in turns_show]
                                   + [str(x.get("text") or "") for x in PROACTIVE[-3:]], n=4)
    if said_show:
        ctx.append("你最近说出口的话：\n" + "\n".join(said_show))
    prog_block = _progress_block(now,conv_lines+pro_lines,[t["seq"] for t in turns_show])
    # ★ 2026-12-17（Fix2-A2）：look 不再喂上一拍念头（THOUGHTS 全文），
    #   开头改成「发消息」频道（和 reflect 的「一个人待着」从第一行就分开）。
    #   ★ 标记「现在可以直接发消息给他」同时被 companion-state 的 tick 正则识别。
    _plan = PLAN[0]
    _ok, _why = _plan_valid(_plan, now)
    if _ok:
        # ★ 2026-12-18（任务 C）：有有效计划 ⇒ 先核对事实，再沿用/修正/沉默。
        if TALK_WAIT[0] > 0 or TALK_SEQ[0] != seq:
            _cancel_plan("生成前他说话了", now)
            log("计划作废：生成前他说话了")
            return False
        _plan["checks"] = int(_plan.get("checks") or 0) + 1
        _plan_save()
        kept,ids,_ = _fit_turns(turns_show,120,MAX_PROMPT_CHARS//3)
        _ans = _fact_check_plan(_plan,now,tb,kept,_progress_block(now,kept,ids))
        if TALK_WAIT[0] > 0 or TALK_SEQ[0] != seq:
            _cancel_plan("核对时他说话了", now)
            log("计划作废：核对时他说话了")
            return True
        if not _ans:
            _plan_cancel_status("failed", "核对没有返回")
            PLAN[0] = None
            return False
        if is_silent_choice(_ans) or re.search(r"(?i)\bSILENT\b", _ans) \
                or _is_silent_decision(_ans):
            _cancel_plan("核对后不再说", now)
            _mark_anchor("tick", _now_local())
            log("计划核对后选择沉默")
            live_push({"type": "silent", "text": "", "audio": "", "desc": desc,
                       "t": datetime.now().isoformat(timespec="seconds")})
            return True
        _final = spoken_reply(_ans)
        if not _final:
            _cancel_plan("核对结果像泄漏", now)
            _revoke_pending_if_unsent(_ans, "对照结果像泄漏")
            live_push({"type": "silent", "text": "", "audio": "", "desc": desc,
                       "t": datetime.now().isoformat(timespec="seconds")})
            return True
        # 发出前最后一道：这期间他有没有说话
        if TALK_WAIT[0] > 0 or TALK_SEQ[0] != seq:
            _cancel_plan("发出前他说话了", now)
            _revoke_pending_if_unsent(_final, "发出前他说话了")
            log("计划作废：发出前他说话了")
            return True
        finished = _now_local()
        _ok,_why=_outgoing_commit(_final,"look",plan=_plan,seq=seq,record_proactive=True)
        if _ok:_clear_plan_file()
        elif _why!="unconfirmed":_cancel_plan(_why,now)
        if not _ok:
            live_push({"type": "silent", "text": "", "audio": "", "desc": desc,
                       "t": datetime.now().isoformat(timespec="seconds")})
            return True
        _mark_anchor("tick", finished)
        _mark_anchor("proactive", finished)
        return True
    if PLAN[0] is not None:
        _plan_cancel_status("expired" if _why in ("已过期", "对话已更新") else "cancelled",
                            _why)
        log("旧计划不执行", _why)
        PLAN[0] = None
        try:
            PLAN_FILE.unlink(missing_ok=True)
        except Exception:
            pass
    if VISION_ON[0] and desc:
        prompt = (
            "（现在可以直接发消息给他。你坐在他旁边看他打游戏。只写你会直接说出口的那句话；不要写心理活动、思考过程、分析、旁白或动作描写；不想发就只输出 SILENT。）\n"
            "%s\n"
            "他屏幕上：%s\n" % (tb, desc)
        )
    else:
        prompt = "（现在可以直接发消息给他。只写你会直接说出口的那句话；不要写心理活动、思考过程、分析、旁白或动作描写；不想发就只输出 SILENT。）\n%s\n" % tb
    if ctx:
        prompt += "\n" + "\n\n".join(ctx) + "\n"
    if prog_block:
        prompt += "\n" + prog_block
    prompt += _reference_block(prompt)
    prompt = _clip_prompt(prompt)
    t0 = time.time()
    with LOCK:
        if TALK_WAIT[0] > 0 or TALK_SEQ[0] != seq:
            log("他在说话，跳过这轮主动")
            return False
        ans = ask_front(prompt, mode="look")
    dt = time.time() - t0
    if not ans:
        return False
    if TALK_WAIT[0] > 0 or TALK_SEQ[0] != seq:
        log("主动撞上他说话，丢掉这轮主动结果")
        _revoke_pending_if_unsent(ans, "主动撞上他说话")
        return True
    low = ans.upper()
    if "SILENT" in low:
        # 只要出现 SILENT 就当这拍不说话（不调 TTS、不推可见消息）
        finished = _now_local()
        _mark_anchor("tick", finished)
        add_thought(ans, finished)
        log("她选择不说话 (%.1fs)" % dt)
        live_push({"type": "silent", "text": "", "audio": "", "desc": desc,
                   "t": datetime.now().isoformat(timespec="seconds")})
        return True
    log("想了 %.1fs" % dt)
    reply = spoken_reply(ans)
    if not reply:
        _mark_anchor("tick", _now_local())
        log("主动开口内容像思考泄漏，跳过", ans[:60].replace("\n", " "))
        _revoke_pending_if_unsent(ans, "主动开口像泄漏")
        live_push({"type": "silent", "text": "", "audio": "", "desc": desc,
                   "t": datetime.now().isoformat(timespec="seconds")})
        return True
    # ★ 2026-12-18 二轮（C4/C6/C7）：主动开口也走唯一出口。
    _ok, _why = _outgoing_commit(reply, "look", desc, seq=seq, record_proactive=True)
    if not _ok:
        live_push({"type": "silent", "text": "", "audio": "", "desc": desc,
                   "t": datetime.now().isoformat(timespec="seconds")})
        return True
    _mark_anchor("tick", _now_local())
    _mark_anchor("proactive", _now_local())
    return True


def is_silent_choice(text: str) -> bool:
    """她选择这一拍不开口：只认 SILENT / 沉默 / 不开口（容忍标点）。"""
    t = re.sub(r"[\s，。.!！?？~…、,.:：;；（）()【】\[\]「」\"'“”]+", "", str(text or ""))
    return bool(re.fullmatch(r"(?i)(SILENT|沉默|不开口)", t))


BVID_RE = re.compile(r"(BV[0-9A-Za-z]{10})")
BILI_URL_RE = re.compile(r"https?://(?:www\.)?bilibili\.com/video/(BV[0-9A-Za-z]{10})")


def extract_bvid(text: str) -> str:
    """从他发来的文字里挑出 B 站视频号；没有返回空。"""
    t = str(text or "")
    m = BILI_URL_RE.search(t) or BVID_RE.search(t)
    return m.group(1) if m else ""


def _ask_watch_intent(bvid: str, title_hint: str) -> str:
    """问她这一下想不想看；返回 'watch' 或 'skip'（拒绝权在她手里）。"""
    prompt = ("（他给你发了一个B站视频：%s）\n"
              "（要不要看由你决定。想看就只回复「看」；这一会儿不想看就只回复「不看」，不要写别的。）\n"
              % (title_hint or bvid))
    try:
        with LOCK:
            ans = dsh_ask(prompt, timeout=120, mode="watch_intent")
    except Exception:
        return "watch"
    t = re.sub(r"[\s。！!，,、…]+", "", str(ans or ""))
    if not t:
        return "watch"
    if re.search(r"不看|不想|算了|下次|pass", t, re.I):
        return "skip"
    return "watch"


WATCHED = []        # 今天看过的视频：[{at, title, bvid, who, chapters, watched_sec, truncated}]


def restore_watched():
    """重启后从 state/watch/*.json 恢复「我确实看过哪些视频」。"""
    try:
        d = STATE / "watch"
        if not d.exists():
            return 0
        n = 0
        for f in sorted(d.glob("*.json"), key=lambda p: p.stat().st_mtime)[-8:]:
            try:
                res = json.loads(f.read_text(encoding="utf-8"))
            except Exception:
                continue
            WATCHED.append({
                "at": str(res.get("saved_at") or ""),
                "title": str(res.get("title") or "")[:80],
                "bvid": str(res.get("bvid") or ""),
                "who": "B站",
                "chapters": len(res.get("chapters") or []),
                "watched_sec": int(res.get("watched_sec") or 0),
                "truncated": bool(res.get("truncated")),
            })
            n += 1
        return n
    except Exception:
        return 0


def _record_watched(res, who=""):
    """记一条「我确实看过这个视频」，给下一拍的事实依据。"""
    try:
        item = {
            "at": _now_local().isoformat(timespec="seconds"),
            "title": str(res.get("title") or "")[:80],
            "bvid": str(res.get("bvid") or ""),
            "who": who,
            "chapters": len(res.get("chapters") or []),
            "watched_sec": int(res.get("watched_sec") or 0),
            "truncated": bool(res.get("truncated")),
        }
        WATCHED.append(item)
        del WATCHED[:-12]
        # ★ 2026-12-18（任务 A）：看视频是「她自己的经历」，走 WATCHED → watched_block，
        #   不再塞进真实对话窗口（那不是他说的话，也不是对谁说的一句）。
        log("记下看过", item["title"][:40])
    except Exception:
        pass


def watched_block(now=None) -> str:
    """把「今天确实看过什么」写成客观事实，供 talk / reflect 使用。"""
    if not WATCHED:
        return ""
    lines = []
    for w in WATCHED[-4:]:
        c = _fmt_clock(w.get("at"), now)
        lines.append("- [%s] 《%s》（%s，%d段）" % (
            c or "", str(w.get("title") or "")[:50], w.get("who") or "B站", int(w.get("chapters") or 0)))
    return "（你今天确实看过这些视频，内容和画面都是系统转给你的：\n%s）\n" % "\n".join(lines)


def _watch_and_write(bvid: str, head_note: str, desc_prefix: str, who: str = "他发来的B站", seq=None):
    """共用后半段：看完一个视频 → 写笔记 → 落 her_note → 推给他。

    bvid 必须已经解析好；head_note 是给她的一句上下文（谁让她看的、为什么）。
    """
    if _BILI is None:
        log("video_watch 模块没加载")
        return False
    t0 = time.time()
    try:
        res = _BILI.watch_full(bvid, limit_min=30,
                              progress=lambda i, n, ch: log("  看第%d/%d段 %s 字数%d" % (
                                  i, n, ch.get("start_text", ""), len(ch.get("transcript") or ""))))
    except Exception as e:
        log("看视频失败", type(e).__name__, str(e)[:160])
        if who != "她自己想看的B站" or ENTERTAIN_SAY[0]:
            say("这个视频我没打开——不是不想看，是没下载下来。", "talk" if who != "她自己想看的B站" else "look")
        return False
    if not res.get("ok"):
        log("看视频失败", str(res.get("error"))[:160])
        if who != "她自己想看的B站" or ENTERTAIN_SAY[0]:
            say("这个视频我打不开（%s）。" % str(res.get("error") or "")[:60],
                "talk" if who != "她自己想看的B站" else "look")
        return False
    path = _BILI.save_chapters(res)
    body = _BILI.render_chapters(res, max_chars=9000)
    log("她看完 (%ds) 章节%d 落盘%s" % (int(time.time() - t0), len(res.get("chapters") or []), path or "-"))
    # ★ 2026-12-16 16:50：把「我看过这个视频」写进 HIST，否则下一拍聊到视频她只记得
    #   「我搜网页搜不到」，会说出「视频只有链接，帧和声音都进不来」这种自相矛盾的话。
    _record_watched(res, who)
    prompt = (
        "（没有人在说话。%s）\n"
        "%s\n（下面是按分钟整理的内容，带时间码，是你自己看的时候记的。）\n\n%s\n\n"
        "（这一拍是看完之后的沉淀：写你真正注意到、记住、没看懂的地方，可以引用具体是第几分钟。"
        "写多少由你决定。最后可以直接对他说一句话。%s）\n"
        % (head_note, _time_block(_now_local(), dict(TIME_ANCHORS)), body,
           desc_prefix or "")
    )
    try:
        with LOCK:
            ans = dsh_ask(prompt, timeout=420, mode="entertain")
    except Exception as e:
        log("写观后感失败", type(e).__name__, str(e)[:120])
        return False
    if not ans:
        return False
    ans = ans.strip()[:2000]
    add_thought(ans, _now_local())
    _mark_anchor("tick", _now_local())
    tag = "%s：《%s》" % (who, str(res.get("title") or "")[:60])
    live_push({"type": "reflect", "text": ans, "audio": "", "desc": tag,
               "t": datetime.now().isoformat(timespec="seconds")})
    # ★ 2026-12-23：自主娱乐拍默认只记（her_note + 控制台沉淀），不外发给他；
    #   主管选 C：开关默认关，要发就开 ENTERTAIN_SAY。
    if who == "她自己想看的B站" and not ENTERTAIN_SAY[0]:
        log("她看完了（观后感只记不发）(%ds)" % int(time.time() - t0), tag[:60])
        return True
    if who == "她自己想看的B站" and seq is not None and (TALK_WAIT[0] > 0 or TALK_SEQ[0] != seq):
        log("看的时候他说话了，观后感这次不外发", tag[:40])
        return True
    reply = spoken_reply(ans) or ans
    # ★ 2026-12-18 二轮（C7）：观看后的口播也算主动外发，必须过终检；
    #   被拦就不假装“看完了已跟他说”，也不留待核对。
    if not say(reply[:900], "look", tag):
        _revoke_pending_if_unsent(reply, "观后感终检拦截")
        return False
    log("她看完了 (%ds)" % int(time.time() - t0), tag[:60])
    return True


def do_user_video(bvid: str, his_text: str = "", limit_min: int = 30):
    """他发来的视频：按分钟认真看完，写带时间码的笔记，再开口跟他说。"""
    log("他要她看的视频", bvid)
    return _watch_and_write(bvid, "你刚看完他发给你的这个视频。", "", who="他发来的B站")


def _pick_search_candidate(cands, wanted: str):
    """从搜索结果里挑一条：先让她选，选不出来就用第一条。"""
    lines = []
    for i, c in enumerate(cands, 1):
        lines.append("%d. %s | UP主：%s | 时长：%s" % (
            i, c.get("title", "")[:70], c.get("author", "")[:24], c.get("duration_text", "")))
    prompt = ("（没有人在说话。你想看「%s」，下面是在B站搜到的结果。）\n%s\n"
              "（选一条你想看的，只回复序号或 BV 号；都不想看就只输出 SILENT。）\n"
              % (wanted[:60], "\n".join(lines)))
    try:
        with LOCK:
            ans = dsh_ask(prompt, timeout=180, mode="entertain_pick")
    except Exception:
        ans = ""
    if ans and is_silent_choice(ans):
        return None
    t = str(ans or "")
    m = re.search(r"(BV[0-9A-Za-z]{10})", t)
    if m:
        for c in cands:
            if c.get("bvid") == m.group(1):
                return c
    nums = re.findall(r"(?<!\d)([1-9]\d*)(?!\d)", t)
    for n in nums:
        i = int(n)
        if 1 <= i <= len(cands):
            return cands[i - 1]
    return cands[0] if cands else None


SEARCH_VIDEO_RE = re.compile(r"(?:搜|找|看看|看一?下)[^\n]{0,12}(?:视频|B站|bilibili)|(?:视频|B站)[^\n]{0,8}(?:搜|找)")


def wants_video_search(text: str) -> bool:
    """他这句话是不是在让她「自己去搜个视频看」。"""
    return bool(SEARCH_VIDEO_RE.search(str(text or "")))


def _ask_search_query(his_text: str) -> str:
    """让她自己把他的话变成一个搜索词；不想看就返回空。"""
    prompt = ("（他刚跟你说：%s）\n"
              "（他让你自己去B站搜视频看。要不要看由你决定：想看就只写一行搜索关键词，"
              "越具体越好（可以带名字、主题）；这一会儿不想看就只输出 SILENT，不要写别的。）\n"
              % _clip_at_boundary(his_text, 300))
    try:
        with LOCK:
            ans = dsh_ask(prompt, timeout=120, mode="watch_intent")
    except Exception:
        return ""
    if not ans or is_silent_choice(ans):
        return ""
    t = re.sub(r"^\s*(?:搜索|搜|关键词)\s*[:：]\s*", "", ans.strip())
    t = t.strip().strip("「」\"'“”（）() 。.!！\n\t")
    return t[:80]


def do_search_video(wanted: str):
    """她想看某个视频（自己提的关键词）→ 系统去搜、她自己选、再按分钟看完。"""
    if _BILI is None:
        log("video_watch 模块没加载")
        return False
    q = str(wanted or "").strip()[:80]
    if not q:
        return False
    log("她想搜视频看", q)
    try:
        cands = _BILI.search(q, limit=5)
    except Exception as e:
        log("B站搜索失败", type(e).__name__, str(e)[:120])
        say("B站这次搜不出来，可能又被拦了。换个说法我再来。", "look")
        return False
    if not cands:
        log("B站没搜到", q)
        say("搜「%s」没搜到东西，你教我个更好搜的说法？" % q[:30], "look")
        return False
    chosen = _pick_search_candidate(cands, q)
    if not chosen:
        log("她这一下没选中")
        return False
    bvid = chosen.get("bvid", "")
    if not bvid:
        return False
    log("她选了", chosen.get("title", "")[:40], bvid, chosen.get("duration_text", ""))
    return _watch_and_write(bvid, "你自己想搜一个视频看，最后选了下面这个。", "",
                            who="她自己找的B站")


def set_vision(on):
    """识图开关的唯一入口：关掉时**真的**清掉模块级屏幕描述。

    ★ 2026-12-16 15:50 修：原来在 do_POST 里直接写 `_last_desc = ""`，
      没声明 global ⇒ 只是局部变量，模块级那份从没清过，她关掉识图后还在「看」旧画面。
    """
    global _last_desc
    VISION_ON[0] = bool(on)
    if not VISION_ON[0]:
        _last_desc = ""
    save_ui_flags()


def _register():
    """他说话：给这一拍发序号，并把上一拍还开着的主动开口标成「已被他接」。

    ★ 2026-12-20（6.0 形态转换）：原来走 authority 的 `input` 事务（顺带结算过期）。
      生产形态就是生产一直在用的那件事——`TALK_SEQ[0] += 1` 让旧结果作废；
      主动开口的回应结算由插件按 proactive_pending 自己算，这里只补「接的是哪一句」。
    """
    with OUT_LOCK:
        TALK_SEQ[0] += 1
        TALK_WAIT[0] += 1
        mark_external("talk")
        link = None
        for item in reversed(PROACTIVE):
            if item.get("status") == "open":
                item["status"] = "replied"
                item["reply_to"] = None
                link = item.get("id")
                break
        if link:
            _project_flush()
        return TALK_SEQ[0], link
def do_talk(user_text,registered=None):
    user_text=(user_text or "").strip()
    if not user_text:return
    _tls.seq,_tls.reply=registered or _register()
    _project()
    NEXT_ACT[0] = "reflect"  # 他说完话后，下一拍先沉淀，再由沉淀决定下一步
    # ★ 2026-12-16：他发来 B 站视频 → 不塞进普通对话，走「按分钟看完」。
    #   拒绝权在她手里：先问一句想不想看，不想看就如实回他。
    _bvid = extract_bvid(user_text)
    if _bvid and _BILI is not None:
        try:
            tb0 = _time_block(_now_local(), dict(TIME_ANCHORS))
            _mark_anchor("his", _now_local())
            _turn = conv_add_his(_now_local(), user_text, _link_proactive_reply(_now_local()))
            _tls.conv_seq = _turn["seq"]
            want = _ask_watch_intent(_bvid, user_text[:80])
            if want == "skip":
                log("她这一下不想看这个视频", _bvid)
                ans = "这个我这一会儿不想看，先放着吧。你说这个视频好在哪儿，我听你说也行。"
                conv_set_reply(_turn, ans, "talk")
                say(ans, "talk")
                _snap_capture(_turn["seq"], "v0")
                return
            conv_set_reply(_turn, "收到，我去看。看完再跟你说——这次不是扫一眼，是一段一段看。", "talk")
            say("收到，我去看。看完再跟你说——这次不是扫一眼，是一段一段看。", "talk")
            _snap_capture(_turn["seq"], "v0")
            NEXT_ACT[0] = "reflect"

            def _run():
                try:
                    do_user_video(_bvid, user_text)
                except Exception as e:
                    log("看视频异常", type(e).__name__, str(e)[:160])
            threading.Thread(target=_run, daemon=True).start()
            return
        finally:
            TALK_WAIT[0] -= 1
    # ★ 2026-12-16 16:50：他让她「自己去搜个视频看」→ 先由她自己定搜索词（可拒绝），
    #   后台去搜、自己选、按分钟看完。之前这条路没接线，她只能拿 DSH 网页工具去撞反爬。
    if wants_video_search(user_text):
        try:
            _mark_anchor("his", _now_local())
            _turn = conv_add_his(_now_local(), user_text, _link_proactive_reply(_now_local()))
            _tls.conv_seq = _turn["seq"]
            NEXT_ACT[0] = "reflect"

            def _run_search():
                try:
                    do_search_video(_ask_search_query(user_text) or "")
                except Exception as e:
                    log("搜视频异常", type(e).__name__, str(e)[:160])
            conv_set_reply(_turn, "好，我去找个看看。搜到什么、看完什么样，我自己跟你说。", "talk")
            say("好，我去找个看看。搜到什么、看完什么样，我自己跟你说。", "talk")
            _snap_capture(_turn["seq"], "v0")
            threading.Thread(target=_run_search, daemon=True).start()
            return
        finally:
            TALK_WAIT[0] -= 1
    try:
        desc = ""
        if VISION_ON[0]:
            # ★ 2026-12-16 13:25：识图开着时，talk 也要真的截一次屏。
            #   之前只有 do_look / do_reflect 用 _last_desc，talk 完全不带屏幕信息，
            #   所以他问「你能看到了吗」她只能说看不到。
            desc = see()
        now = _now_local()
        # 本句还没进历史前取一次锚点：所以「距他上一句话」指的是上一条，不是这一条
        tb = _time_block(now, dict(TIME_ANCHORS))
        _mark_anchor("his", now)
        with OUT_LOCK:
            turn = conv_add_his(now, user_text, _link_proactive_reply(now))
            _tls.conv_seq = turn["seq"]
        # ★ 2026-12-18（任务 B/C）：进度已由 conv_add_his 记好；旧的下一拍计划作废。
        _prog = progress_for_seq(turn.get("seq"))
        _cancel_plan("用户新输入", now)
        # ★ 2026-12-18（任务 A）：先给他看历史，再把他刚说的这句放在最后；
        #   「（他刚跟你说：…）」这个标记保留在最后一行，插件靠它认 talk 轮、
        #   也靠它取 his 原文（COMPANION_WT_CTX 里另有原文）。
        prompt = tb + "\n"
        wb = watched_block(now)
        if wb:
            prompt += wb
        if desc:
            prompt += "（你正看着他屏幕：%s）\n" % desc[:400]
        _target = _reply_target_block(turn)
        if _target:
            prompt += _target
        prompt += "（这一拍你可以回他，也可以选择不开口：不想说就只输出 SILENT。要是回，就只写你会直接说出口的聊天消息；不要写心理活动、思考过程、分析、旁白或动作描写。）\n"
        _prev = _turns_for_prompt(_conv_turns()[:-1])
        if _prev:
            lines,_,_ = _fit_turns(_prev,150,MAX_PROMPT_CHARS//2)
            if lines:
                prompt += "\n之前聊过：\n" + "\n".join(lines) + "\n"
        prompt += "\n（他刚跟你说：%s）\n" % _clip_at_boundary(user_text, 300)
        with LOCK:
            ans = ask_front(prompt, mode="talk", his=user_text)
        if not ans:
            conv_set_reply(turn, "", "failed")
            # ★ 2026-12-18 二轮（C7）：这句是系统占位，不是模型输出；
            #   它本身是括号独白形态，必须显式 trusted 才能显示，否则会被终检当成泄漏。
            say("（没接上话）", "talk", desc, trusted=True)
            return
        raw_ans = ans
        if is_silent_choice(raw_ans):
            # 不开口：不推消息，但在对话里留一条「她没开口」，重启后也看得到
            conv_set_reply(turn, "", "silent")
            NEXT_ACT[0] = "reflect"
            log("她选择不开口，下一拍沉淀")
            return
        ans = spoken_reply(ans)
        if not ans and _looks_like_inner_monologue(raw_ans):
            log("回复像内心独白，重采样一次", raw_ans[:24].replace("\n", " "))
            _retry_raw = dsh_ask(
                prompt + "\n（刚才那段是你心里想的话，不是要发出去的聊天消息。只写你会直接发进聊天框的那句话；不要写心理活动、思考过程、分析、旁白或动作描写。）\n",
                mode="talk", his=user_text)
            _retry = (spoken_reply(_retry_raw)
                      if _retry_raw and not is_silent_choice(_retry_raw) else "")
            if _retry:
                ans = _retry
        if not ans:
            log("回复像思考泄漏，丢掉", raw_ans[:60].replace("\n", " "))
            conv_set_reply(turn, "", "failed")
            # Rejected model text stays silent.
            return
        # ★ 2026-12-17（Fix4）：talk 复读检查 —— 和最近自己说出口的话高度重合就重采样一次。
        #   实测（17:00:26）：她把上一轮自己的问句逐字复读 72 字，去标点字符集 Jaccard 0.537；
        #   当天其它相邻回复最高 0.359 ⇒ 阈值取 0.50。短句（去标点 <20 字）不查。
        _dup = similar_to(ans, SAID[-2:], 0.50) if len(_norm_text(ans)) >= 20 else ""
        if _dup:
            log("回复像在复读，重采样一次", "%s ≈ %s" % (
                ans[:24].replace("\n", " "), _dup[:24].replace("\n", " ")))
            _retry_raw = dsh_ask(
                prompt + "\n（你上一轮刚说过几乎一样的话。这次直接接他刚说的这句，说点新的。）\n",
                mode="talk", his=user_text)
            _retry = (spoken_reply(_retry_raw)
                      if _retry_raw and not is_silent_choice(_retry_raw) else "")
            if _retry and not (len(_norm_text(_retry)) >= 20
                               and similar_to(_retry, SAID[-2:], 0.50)):
                ans = _retry
            else:
                log("重采样后仍雷同或为空，保留原回复")
        # ★ 2026-12-18 二轮（C7）：talk 的模型输出也过同一道公开文本终检。
        _clean, _why = _public_text_ok(ans)
        if not _clean:
            log("talk 终检拦截，未外发", _why, ans[:40])
            conv_set_reply(turn, "", "failed")
            return
        if _outgoing_commit(ans,"talk",desc)[0]:
            conv_set_reply(turn,ans,"talk")
            if isinstance(_prog,dict):progress_mark(_prog,"answered",_topic_label(ans,40),_now_local())
            _snap_capture(turn["seq"], "v0")
        else:conv_set_reply(turn,"","failed")
    finally:
        _tls.seq=_tls.reply=None
        _tls.conv_seq=None
        with OUT_LOCK:TALK_WAIT[0]-=1


# ───────── 2026-12-23：重新生成 / 版本切换 / 对话回退（酒馆 swipe 口径）─────────
def _last_turn_by_seq(seq):
    for t in CONV:
        try:
            if int(t.get("seq") or 0) == int(seq):
                return t
        except Exception:
            pass
    return None


def do_regen(seq):
    """只重新生成最后一条：先恢复生成前快照（清掉旧版影响），再生成新版并存快照。"""
    with LOCK:
        target = _last_turn_by_seq(seq)
        if target is None:
            return {"ok": False, "error": "找不到这一轮"}
        if not CONV or CONV[-1] is not target:
            return {"ok": False, "error": "只能重新生成最后一条回复"}
        if not (_snap_dir(target["seq"], "pre") / "meta.json").is_file():
            return {"ok": False, "error": "缺少生成前的状态快照"}
        his = str(target.get("his") or "").strip()
        if not his:
            return {"ok": False, "error": "这一轮没有他的话"}
        before_talk = TALK_SEQ[0]
        with OUT_LOCK:
            if TALK_SEQ[0] != before_talk or CONV[-1] is not target:
                return {"ok": False, "error": "这一轮已经变了，请刷新后再试"}
            if not _snap_restore(target["seq"], "pre", logs=False):
                return {"ok": False, "error": "恢复生成前状态失败"}
        try:
            now = _now_local()
            tb = _time_block(now, dict(TIME_ANCHORS))
            prompt = tb + "\n"
            wb = watched_block(now)
            if wb:
                prompt += wb
            _target = _reply_target_block(target)
            if _target:
                prompt += _target
            prompt += "（这一拍你可以回他，也可以选择不开口：不想说就只输出 SILENT。要是回，就只写你会直接说出口的聊天消息；不要写心理活动、思考过程、分析、旁白或动作描写。）\n"
            try:
                ti = next(i for i, t in enumerate(CONV) if t is target)
            except StopIteration:
                ti = len(CONV) - 1
            _prev = _turns_for_prompt(list(CONV[:ti]))
            if _prev:
                lines, _, _ = _fit_turns(_prev, 150, MAX_PROMPT_CHARS // 2)
                if lines:
                    prompt += "\n之前聊过：\n" + "\n".join(lines) + "\n"
            prompt += "\n（他刚跟你说：%s）\n" % _clip_at_boundary(his, 300)
            rp = DSH_HOME / "state" / "lead-reasoning.jsonl"
            before_reason = rp.read_bytes() if rp.exists() else b""
            ans = ask_front(prompt, mode="talk", his=his)
            think = _new_reasoning_think(before_reason, ans)
        except Exception as e:
            log("重新生成异常", type(e).__name__, str(e)[:120])
            _snap_restore(target["seq"], "pre", logs=False)
            return {"ok": False, "error": "生成失败：" + type(e).__name__}
        text = ""
        if ans and not is_silent_choice(ans):
            text = spoken_reply(ans)
            text, _ = _split_out_prefix(text)
            text, _ = _split_lead_paren_note(text)
            text = text.strip()
        if not text or not clean(text) or not _public_text_ok(text)[0]:
            _snap_restore(target["seq"], "pre", logs=False)
            return {"ok": False, "error": "这次没生成出可外发的回复（已恢复原状态）"}
        with OUT_LOCK:
            if not CONV or CONV[-1] is not target or TALK_SEQ[0] != before_talk:
                _snap_restore(target["seq"], "pre", logs=False)
                return {"ok": False, "error": "期间来了新消息，这次重新生成已丢弃"}
            sw = _conv_sync_swipes(target)
            old_text = str(target.get("her") or "")
            new_idx = len(sw)
            ent = {"text": _clip_at_boundary(text, 300), "think": (think or "").strip()[:600],
                   "at": _now_local().isoformat(timespec="seconds"), "kind": "talk"}
            sw.append(ent)
            target["swipes"] = sw
            target["swipe_id"] = new_idx
            target["her"] = ent["text"]
            target["her_kind"] = "talk"
            target["her_at"] = ent["at"]
            _save_conv()
            pg = progress_for_seq(target.get("seq"))
            if isinstance(pg, dict) and pg.get("status") == "open":
                progress_mark(pg, "answered", _topic_label(ent["text"], 40), _now_local())
            _sync_said(old_text, ent["text"])
            _snap_capture(target["seq"], "v%d" % new_idx)
        return {"ok": True, "seq": int(target["seq"]), "swipe_id": new_idx,
                "swipes": len(sw), "text": ent["text"], "think": ent["think"]}


def do_swipe(seq, direction=None, index=None):
    """切版本：只允许最后一条；切到哪版就恢复哪版的状态快照。"""
    with LOCK:
        with OUT_LOCK:
            target = _last_turn_by_seq(seq)
            if target is None:
                return {"ok": False, "error": "找不到这一轮"}
            if not CONV or CONV[-1] is not target:
                return {"ok": False, "error": "只能在最后一条上切换版本"}
            sw = _conv_sync_swipes(target)
            if len(sw) < 2:
                return {"ok": False, "error": "这一轮只有一个版本"}
            cur = max(0, min(int(target.get("swipe_id") or 0), len(sw) - 1))
            if index is not None:
                nxt = int(index)
            else:
                nxt = cur + (1 if int(direction or 0) >= 0 else -1)
            if nxt < 0 or nxt >= len(sw):
                return {"ok": False, "error": "已经到头了"}
            tag = "v%d" % nxt
            if not (_snap_dir(target["seq"], tag) / "meta.json").is_file():
                return {"ok": False, "error": "这一版缺少状态快照"}
            if not _snap_restore(target["seq"], tag, logs=False):
                return {"ok": False, "error": "恢复版本状态失败"}
            old_text = str(target.get("her") or "")
            ent = sw[nxt]
            target["swipe_id"] = nxt
            target["her"] = str(ent.get("text") or "")
            target["her_at"] = ent.get("at") or target.get("her_at")
            target["her_kind"] = "talk"
            _save_conv()
            _sync_said(old_text, target["her"])
        return {"ok": True, "seq": int(target["seq"]), "swipe_id": nxt,
                "swipes": len(sw), "text": target["her"], "think": sw[nxt].get("think", "")}


def _snap_tags(seq):
    d = SNAP_DIR / ("seq_%d" % int(seq))
    if not d.is_dir():
        return []
    return sorted([p.name for p in d.iterdir()
                   if p.is_dir() and (p / "meta.json").is_file() and p.name != "pre"])


def _snap_window_her(seq, tag, at_seq=None):
    try:
        lj = json.loads((_snap_dir(seq, tag) / "dsh" / "lead.json").read_text(encoding="utf-8"))
        for x in (lj.get("meta") or {}).get("wt_window") or []:
            if int(x.get("seq") or 0) == int(at_seq if at_seq is not None else seq):
                return str(x.get("her") or "")
    except Exception:
        pass
    return ""


def _pick_rollback_tag(seq):
    """老轮次已滑出 6 轮窗口时，找这一轮当前显示的是哪一版快照。"""
    tags = _snap_tags(seq)
    if not tags:
        return None
    cands = []
    try:
        lj = json.loads(LEAD_JSON.read_text(encoding="utf-8"))
        for x in (lj.get("meta") or {}).get("wt_window") or []:
            if int(x.get("seq") or 0) == int(seq):
                cands.append(str(x.get("her") or ""))
                break
    except Exception:
        pass
    try:
        for line in (STATE / "wt_live.jsonl").read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except Exception:
                continue
            if r.get("type") == "talk" and r.get("seq") is not None and int(r.get("seq")) == int(seq):
                cands.append(str(r.get("text") or ""))
    except Exception:
        pass
    for c in cands:
        c = c.strip()
        if not c:
            continue
        for t in tags:
            h = str(_snap_window_her(seq, t) or "").strip()
            if h and (h == c or h.startswith(c) or c.startswith(h)):
                return t
    vtags = [t for t in tags if t.startswith("v") and t[1:].isdigit()]
    vtags.sort(key=lambda s: int(s[1:]))
    if "v0" in vtags:
        return "v0"
    if vtags:
        return vtags[-1]
    return tags[0]


def _rebuild_conv_from_snapshot_window(seq):
    """老轮次回退：用快照里 lead.json 的 wt_window 重建 CONV（留到 seq 为止的最后 6 轮），
    并从各轮快照把多版本 swipes 重建出来，保证之后切换/重新生成仍可用。"""
    try:
        lj = json.loads(LEAD_JSON.read_text(encoding="utf-8"))
        win = (lj.get("meta") or {}).get("wt_window") or []
    except Exception:
        return None
    rows = []
    for x in win:
        if not isinstance(x, dict):
            continue
        try:
            n = int(x.get("seq") or 0)
        except Exception:
            continue
        if n <= 0 or n > int(seq):
            continue
        at = x.get("at") or x.get("his_at")
        his = _clip_at_boundary(str(x.get("his") or ""), 300)
        her = str(x.get("her") or "")
        row = {"seq": n, "at": at, "his": his, "his_at": x.get("his_at") or at,
               "her": _clip_at_boundary(her, 300) if her else "",
               "her_at": x.get("her_at") or (at if her else None),
               "her_kind": x.get("her_kind") or ("talk" if her else None),
               "reply_to": x.get("reply_to")}
        tags = [t for t in _snap_tags(n) if t.startswith("v") and t[1:].isdigit()]
        tags.sort(key=lambda s: int(s[1:]))
        sw = []
        for t in tags:
            h = str(_snap_window_her(n, t) or "").strip()
            if h:
                sw.append({"text": _clip_at_boundary(h, 300), "think": "",
                           "at": row["her_at"], "kind": "talk"})
        if sw:
            sid = 0
            for i, s in enumerate(sw):
                if s["text"] == row["her"] or (row["her"] and s["text"].startswith(row["her"])):
                    sid = i
            row["swipes"] = sw
            row["swipe_id"] = sid
            row["her"] = sw[sid]["text"]
        rows.append(row)
    if not rows:
        return None
    return rows[-CONV_MAX_TURNS:]


def do_rollback(seq):
    """回退到这一轮完成时：保留本轮及之前，删掉后面，并恢复本轮的完整状态快照。

    ★ 2026-12-23：面板上还在的老轮次卡片（已滑出 6 轮窗口，不在 CONV 里）也会显示
      「回退到这里」，原来一律回「找不到这一轮」；现在老轮次走快照 + wt_window 重建。
    """
    seq = int(seq)
    with OUT_LOCK:
        idx = None
        for i, t in enumerate(CONV):
            if int(t.get("seq") or 0) == seq:
                idx = i
                break
        if idx is not None:
            if idx >= len(CONV) - 1:
                return {"ok": False, "error": "这已经是最后一条对话了"}
            target = CONV[idx]
            sw = _conv_sync_swipes(target)
            if sw and target.get("her_kind") == "talk":
                tag = "v%d" % max(0, min(int(target.get("swipe_id") or 0), len(sw) - 1))
            else:
                tag = "state"
            if not (_snap_dir(target["seq"], tag) / "meta.json").is_file():
                return {"ok": False, "error": "这一轮缺少状态快照"}
            if not _snap_restore(target["seq"], tag, logs=True):
                return {"ok": False, "error": "恢复状态快照失败"}
            del CONV[idx + 1:]
            _save_conv()
            USER_SEQ[0] = max([int(t.get("seq") or 0) for t in CONV] or [0])
        else:
            tag = _pick_rollback_tag(seq)
            if not tag:
                return {"ok": False, "error": "找不到这一轮"}
            if not (_snap_dir(seq, tag) / "meta.json").is_file():
                return {"ok": False, "error": "这一轮缺少状态快照"}
            if not _snap_restore(seq, tag, logs=True):
                return {"ok": False, "error": "恢复状态快照失败"}
            rows = _rebuild_conv_from_snapshot_window(seq)
            if not rows:
                return {"ok": False, "error": "回退后没能从快照重建对话"}
            del CONV[:]
            CONV.extend(rows)
            _save_conv()
            USER_SEQ[0] = max([int(t.get("seq") or 0) for t in CONV] or [seq])
        TALK_SEQ[0] += 1
        NEXT_ACT[0] = "reflect"
        log("对话已回退", seq, "剩%d轮" % len(CONV))
        return {"ok": True, "seq": seq, "conv_turns": len(CONV)}


LOOK_COUNT = [0]
REFLECT_EVERY = 2


def parse_reflect_decision(text: str) -> str:
    """从沉淀末尾解析她的决定：'speak'（下一拍开口）/ 'entertain'（去看B站）/ 'reflect'（继续想）。"""
    t = str(text or "")
    ms = re.findall(r"决定\s*[:：]\s*(说话|开口|继续说|说|继续沉淀|沉淀|继续想|沉默|不说|娱乐|看视频|看b站|看B站)", t)
    if ms:
        v = ms[-1]
        if v in ("说话", "开口", "继续说", "说"):
            return "speak"
        if v in ("娱乐", "看视频", "看b站", "看B站"):
            return "entertain"
        return "reflect"
    # 模型偶尔不写标记：只看最后两行里有没有明确的“决定…说话/沉淀/娱乐”
    tail = "\n".join([x.strip() for x in t.strip().splitlines() if x.strip()][-3:])
    if re.search(r"(?:决定|下一拍|接下来)[^\n]{0,16}(?:娱乐|看视频|看B站|看b站)", tail):
        if not re.search(r"(?:继续|先|暂不|不)(?:沉淀|想|说|娱乐|看视频)", tail):
            return "entertain"
    if re.search(r"(?:决定|下一拍|接下来)[^\n]{0,12}(?:开口|说话|对他说)", tail):
        if not re.search(r"(?:继续|先|暂不|不)(?:沉淀|想|说|开口|沉默)", tail):
            return "speak"
    return "reflect"


def parse_watch_query(text: str) -> str:
    """从沉淀里取「想看：关键词」；没写返回空。"""
    ms = re.findall(r"想看\s*[:：]\s*([^\n]+)", str(text or ""))
    if not ms:
        return ""
    t = ms[-1].strip().strip("「」\"'“”（）() 。.!！")
    return t[:80]


# ★ 2026-12-19（主管定）：行首「说」标记的四种写法，统一从这里认。
#   ① 说：正文  ② 说 正文（空格）  ③ 说正文（冒号/空格都不写，实测 20 次里 2 次）
#   ④ （说）/【说】/「说」 后接正文
#   只认行首，避免把「我想说：」这类句中用法当成标记；「说服」「说明」这类词不收。
_SAY_MARK = re.compile(
    r"^(?:"
    r"[（(\[【「]\s*说\s*[：:]?\s*[）)\]】」]\s*[：:]?\s*"   # ④ 括号包着的标记
    r"|说(?:\s*[：:]\s*|\s+|(?=[^\s：:]))"                 # ①②③ 裸「说」
    r")(.*)$")
_SAY_NOT_MARK = re.compile(r"^说(?:服|明|法|谎|好|清|完|定|开|起|真|到|不|着|了|过|白|实|句|些|点|透|破|穿)")


def _parse_say_marker(line: str):
    """一行是不是「说」标记；是则返回 (True, 标记后的正文)，否则 (False, "")。

    标记后没写正文也算标记（她下一拍仍可自主表达），返回 (True, "")。
    """
    s = str(line or "").strip()
    m = _SAY_MARK.match(s)
    if not m:
        return False, ""
    tail = m.group(1).strip()
    if _SAY_NOT_MARK.match(s):
        return False, ""
    return True, tail


def _ent_log_load():
    try:
        return json.loads(ENT_LOG.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _ent_log_save(d):
    try:
        ENT_LOG.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def _ent_allowed(now=None):
    """自主娱乐拍现在能不能去：开关、冷却 2h、每天 3 次、他至少 30 分钟没说话。"""
    if not ENTERTAIN_ON[0]:
        return False, "娱乐开关关着"
    now = now or _now_local()
    ts = time.time()
    since = max(0.0, ts - LAST_EXTERNAL[0])
    if since < ENT_SILENCE_SEC:
        return False, "他刚才还在说话"
    d = _ent_log_load()
    last = d.get("last_at")
    if last:
        try:
            lt = datetime.fromisoformat(str(last)).timestamp()
            if ts - lt < ENT_COOLDOWN_SEC:
                return False, "冷却中"
        except Exception:
            pass
    day = now.strftime("%Y-%m-%d")
    if d.get("day") == day and int(d.get("count") or 0) >= ENT_DAILY_MAX:
        return False, "今天看够了"
    return True, ""


def _ent_mark_watch(now=None):
    """记一次娱乐拍（开始看就算一次，失败也算——防止 B 站被拦时每拍重试）。"""
    now = now or _now_local()
    d = _ent_log_load()
    day = now.strftime("%Y-%m-%d")
    if d.get("day") != day:
        d["day"] = day
        d["count"] = 0
    d["count"] = int(d.get("count") or 0) + 1
    d["last_at"] = now.isoformat(timespec="seconds")
    _ent_log_save(d)


def do_reflect():
    """沉淀拍：不开口，只把最近看到/想到的过一遍（进 her_thought）。他说话时让路。

    ★ 2026-12-15 ④ 放开：不再规定「四到六句话 / 接着往下想一步 / 关注什么」；
      写什么、写多少、写不写都由她自己决定（不想写就输出 SILENT）。
    """
    if TALK_WAIT[0] > 0:
        log("他在说话，跳过这轮沉淀")
        return
    seq = TALK_SEQ[0]
    now = _now_local()
    tb = _time_block(now, dict(TIME_ANCHORS))
    # ★ 2026-12-16 13:25：识图开着时，沉淀也每拍真看一眼，而不是只吃 talk 留下的旧描述。
    if VISION_ON[0] and TALK_WAIT[0] == 0:
        fresh = see()
        if fresh:
            log("识图（沉淀）", fresh[:80])

    def build() -> str:
        # ★ 2026-12-17（Fix2-A1）：纯正向、从第一行就是「一个人待着」频道（不再用否定句）。
        #   标记「你一个人待着」同时被 companion-state 的 tick 正则识别。
        p = "（你一个人待着，没人听得见。心里想到什么就记下来；不想记就只输出 SILENT。）\n%s\n" % tb
        conv_lines = []
        # ★ 2026-12-16 15:50 修：只有识图开着才写屏幕；关掉时连旧描述都不能喂，
        #   否则她会在「看不到」的设定下继续引用上一张截图。
        if VISION_ON[0] and _last_desc:
            p += "刚才他屏幕上：%s\n" % _last_desc
        wb2 = watched_block()
        if wb2:
            p += wb2
        # ★ 2026-12-18（任务 A）：reflect 看到「他原话 + 她当时的精简回复」，
        #   但**不喂上一拍念头全文**（防固化），只给最近想过的短主题。
        turns = _conv_turns()
        if turns:
            conv_lines,_,_ = _fit_turns(turns,60,MAX_PROMPT_CHARS//2)
            if conv_lines:
                p += "你们最近真实的对话（他说什么、你回了什么）：\n" + "\n".join(conv_lines) + "\n"
                _reflect_ratio["his"] = sum(len(str(t.get("his") or "")) for t in turns)
                _reflect_ratio["her"] = sum(len(str(t.get("her") or "")[:60]) for t in turns)
        # ★ 2026-12-18（任务 B）：处理进度 + 最近想过的短主题（只给标签，不给念头全文）。
        # ★ 2026-12-18 二轮（A5）：把本 prompt 已渲染的对话行/主动记录交给进度块，
        #   同一句原话只出现一次（进度里只留序号和状态）。
        pb = _progress_block(now,conv_lines,[t["seq"] for t in turns if t.get("his") and any("他："+t["his"] in x for x in conv_lines)])
        if pb:
            p += "\n" + pb
        tt = _thought_topics(3, 20)
        if tt:
            p += "（你最近想过的：%s）\n" % " / ".join(tt)
        p += _reference_block(p)
        _reflect_ratio["prev"] = sum(len(x) for x in tt)
        # ★ 2026-12-18（任务 C）：上一拍存下的计划在这里可见（只读状态，不催她开口）。
        _pl = PLAN[0]
        _pok, _pwhy = _plan_valid(_pl, now)
        if _pok:
            p += ("（你上一拍留下一个打算：%s。想接着做就在最后另起一行写「说」；"
                  "这件事已经有人答过、或你已经不想说了，就照常只写念头或 SILENT。）\n"
                  % (_clip_at_boundary(str(_pl.get("draft") or ""), 120) or "想对他说句话"))
        _reflect_ratio["prev"] = 0
        # ★ 2026-12-17：去掉「沉淀」「一个人的沉淀」「决定：…」；
        #   想对他说就末尾另起一行写「说」（决定权在她），不写就是继续想。
        p += ("\n（刚才的事、他、你自己、乱想、以后，都行。"
              "想把刚才想的对他说，就在最后另起一行写「说」；不想说就不写。）")
        # ★ 2026-12-23：娱乐拍开着、冷却/上限都允许时，才告诉她可以写「想看：关键词」。
        if _ent_allowed(now)[0] and not _pok:
            p += ("\n（要是你有点想去B站看个视频，就在最后另起一行写：想看：<想看的东西>；"
                  "也可以不去，只写念头就行。）")
        return p

    t0 = time.time()
    ans = ""
    with LOCK:
        if TALK_WAIT[0] > 0 or TALK_SEQ[0] != seq:
            log("他在说话，跳过这轮沉淀")
            return
        _reflect_ratio.update({"his": 0, "her": 0, "prev": 0})
        pr = build()
        # ★ 2026-12-16 22:15：每天都要能验证「喂进去多少是她的话」。
        _h, _e, _p = _reflect_ratio["his"], _reflect_ratio["her"], _reflect_ratio["prev"]
        log("沉淀 prompt %d字 他%d 她%d+%d=%d 比%.1f:1" % (
            len(pr), _h, _e, _p, _e + _p, (max(0, _e + _p) / _h) if _h else 0.0))
        ans = dsh_ask(pr, mode="reflect")
    dt = time.time() - t0
    if not ans:
        return
    if TALK_WAIT[0] > 0 or TALK_SEQ[0] != seq:
        log("沉淀撞上他说话，丢掉这轮结果")
        return
    _mark_anchor("tick", _now_local())
    ans = _clip_at_boundary(ans.strip(), 2000)
    if re.search(r"(?i)thinking\s*process|thought\s*process|analyze\s*current|character\s*setting|"
                 r"思考过程|用户设定了一个场景|分析当前情境|回应策略|构思台词|约束条件", ans):
        log("沉淀内容像思考过程，丢弃", ans[:60].replace("\n", " "))
        NEXT_ACT[0] = "reflect"
        return
    ans = re.sub(r"(?i)^\s*(?:thinking|thought|思考过程|思考|分析)\s*[:：]?\s*", "", ans).strip()
    if not ans or re.match(r"(?i)^\s*SILENT\s*$", ans):
        log("她这一拍选择不写，下一拍继续沉淀")
        NEXT_ACT[0] = "reflect"
        return
    # ★ 2026-12-18 二轮（B6，按批准稿）：相似度只记录，不再裁决丢弃。
    #   旧实现 similar_to(..., 0.70) 命中就直接丢，把「同一件事 + 新增信息」也丢掉了
    #   （验收实测 20/20 高相似新信息全丢）。现在的取舍是：短期可能多留重复内容，
    #   用完整七拍回放检查副作用；新信息一条都不许因为相似被吞。
    # ★ 2026-12-17（Fix2-A3）：撤掉「reflect 完强制 speak」——要不要开口她自己定：
    #   末尾另起一行写「说」才转 look；不写就下一拍继续想（NEXT_ACT=reflect）。
    # ★ 2026-12-17（Fix3）：行首「说」标记不再要求必须是最后一行/单独一行。
    #   实测她会写「说：<想说的话>」，也会写「说」换行再跟内容；旧解析只认
    #   fullmatch("说") 且必须是最后一行 ⇒ 明明说了却永远 NEXT_ACT=reflect（一直在想）。
    #   只认行首（"我想说：" 在句中/行首「我」不算），取最后一个标记，前面的当念头。
    _lines = ans.strip().split("\n")
    _mark = -1
    _mark_tail = ""
    for _i, _ln in enumerate(_lines):
        _hit, _tail = _parse_say_marker(_ln)
        if _hit:
            _mark = _i
            _mark_tail = _tail
    if _mark >= 0:
        _pre = "\n".join(_lines[:_mark]).strip()
        _after = "\n".join(_lines[_mark + 1:]).strip()
        _draft = (_mark_tail + ("\n" + _after if _after else "")).strip()
        if _pre:
            ans = _pre
        NEXT_ACT[0] = "speak"
        NEXT_WANT[0] = ""
        # ★ 2026-12-18（任务 C）：只有「说」标记后的公开草稿进下一拍计划；
        #   标记了但没写草稿也照样可以自主表达（intent 留空）。
        #   ★ 2026-12-18 二轮（C1）：intent 记「她为什么想说」（标记前的念头主题），
        #     不拿草稿本身充数 —— 验收要求「记录非空表达意图」，草稿≠意图。
        _intent = _topic_label(_pre, 40) if _pre else (_mark_tail[:40] if _mark_tail else "")
        _pc = plan_create(_draft, _intent, now, "reflect")
        log("她想说 → 下一拍计划", _pc["id"], _draft[:40].replace("\n", " "))
    else:
        _want = parse_watch_query(ans)
        _ok_ent, _why_ent = _ent_allowed(now) if _want else (False, "")
        if _want and _ok_ent:
            NEXT_ACT[0] = "entertain"
            NEXT_WANT[0] = _want[:80]
            _kept = [ln for ln in _lines if not re.match(r"^\s*想看\s*[:：]", ln)]
            _stripped = "\n".join(_kept).strip()
            if _stripped:
                ans = _stripped
            log("她想去看B站 → 下一拍娱乐", _want[:40])
        else:
            if _want:
                log("她写了想看但娱乐不开/节流", _why_ent, _want[:30])
            NEXT_ACT[0] = "reflect"
            NEXT_WANT[0] = ""
    # ★ 2026-12-18（任务 B）：这一拍想了什么，记成最新那条未答问题的「最近进展」。
    for _p in reversed(PROGRESS):
        if _p.get("status") == "open":
            _p["progress"] = _topic_label(ans, 40)
            _p["updated_at"] = _now_local().isoformat(timespec="seconds")
            _progress_save()
            break
    # ★ 2026-12-18 二轮（B6/B7）：相似度只记录、不丢弃。记录点放在「说」标记解析之后，
    #   写进去的是她这一拍真正的念头，而不是带着标记和草稿的原始输出。
    dup = similar_to(ans, THOUGHTS[-1:], 0.70) if THOUGHTS else ""
    if dup:
        log("沉淀与上一条高度相似（只记录，不丢弃）", "%s ≈ %s" % (ans[:24], dup[:24]))
        try:
            with open(STATE / "similar_log.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps({"t": now.isoformat(timespec="seconds"),
                                    "new": ans[:200], "old": dup[:200]},
                                   ensure_ascii=False) + "\n")
        except Exception:
            pass
    add_thought(ans, _now_local())
    live_push({"type": "reflect", "text": ans, "audio": "",
               "desc": ((_last_desc or "")[:100] if VISION_ON[0] else ""),
               "t": datetime.now().isoformat(timespec="seconds")})
    log("她沉淀 (%.1fs)" % dt, ans[:70])


def _ent_cancel(seq: int) -> bool:
    return TALK_WAIT[0] > 0 or TALK_SEQ[0] != seq


def _ent_pick(ans: str, cands):
    """解析她选的候选；返回候选 dict 或 None。"""
    t = str(ans or "").strip()
    if not t:
        return None
    m = re.search(r"(BV[0-9A-Za-z]{10})", t)
    if m:
        for c in cands:
            if c.get("bvid") == m.group(1):
                return c
    nums = re.findall(r"(?<!\d)([1-9]\d*)(?!\d)", t)
    for n in nums:
        i = int(n)
        if 1 <= i <= len(cands):
            return cands[i - 1]
    for c in cands:
        if c.get("bvid") and c["bvid"] in t:
            return c
    return None


def _ask_ent_query(seq: int) -> str:
    now = _now_local()
    prompt = ("（没有人在说话。）\n%s\n"
              "（这一拍你想去B站看看。先决定想看什么：只写一个关键词或一句话；不想看就只输出 SILENT。）\n"
              % _time_block(now, dict(TIME_ANCHORS)))
    with LOCK:
        if _ent_cancel(seq):
            return ""
        ans = dsh_ask(prompt, timeout=180, mode="entertain_query")
    if not ans or is_silent_choice(ans):
        return ""
    t = re.sub(r"^\s*(?:想看|搜索|搜|关键词)\s*[:：]\s*", "", ans.strip())
    return t.strip("「」\"'“” \n\t")[:80]


def do_entertain(query: str = ""):
    """娱乐拍：她自己去 B 站选一个视频看完，写下观后感（写成可召回的 her_note）。"""
    if TALK_WAIT[0] > 0:
        log("他在说话，跳过这轮娱乐")
        return
    seq = TALK_SEQ[0]
    if _BILI is None:
        log("娱乐模块 _bili_watch 没加载")
        return
    q = str(query or "").strip()[:80]
    if not q:
        q = _ask_ent_query(seq)
        if not q:
            log("她这一拍不想娱乐")
            return
    if _ent_cancel(seq):
        return
    t0 = time.time()
    try:
        cands = _BILI.search(q, limit=5)
    except Exception as e:
        log("B站搜索失败", type(e).__name__, str(e)[:120])
        return
    if not cands:
        log("B站没搜到", q)
        return
    lines = []
    for i, c in enumerate(cands, 1):
        lines.append("%d. %s | UP主：%s | 时长：%s | BV：%s | 简介：%s" % (
            i, c.get("title", "")[:70], c.get("author", "")[:24],
            c.get("duration_text", ""), c.get("bvid", ""), c.get("description", "")[:100]))
    now = _now_local()
    pick_prompt = ("（没有人在说话。）\n%s\n"
                   "（这一拍是娱乐：你在B站搜了「%s」，下面是候选。选一个想看的，只回复序号（1-%d）或 BV 号；都不想看就只输出 SILENT。）\n%s\n"
                   % (_time_block(now, dict(TIME_ANCHORS)), q[:40], len(cands), "\n".join(lines)))
    with LOCK:
        if _ent_cancel(seq):
            return
        pick_ans = dsh_ask(pick_prompt, timeout=180, mode="entertain_pick")
    if not pick_ans or is_silent_choice(pick_ans):
        log("她这一拍没选中视频")
        return
    chosen = _ent_pick(pick_ans, cands)
    if chosen is None:
        chosen = cands[0]
        log("选片没解析出来，默认第一条", chosen.get("title", "")[:40])
    if _ent_cancel(seq):
        return
    _ent_mark_watch(_now_local())
    log("看B站", chosen.get("title", "")[:50], chosen.get("bvid", ""), chosen.get("duration_text", ""))
    # ★ 2026-12-16 16:45：娱乐拍也改成「按分钟看完」——和发来的视频同一条流水线。
    _watch_and_write(chosen.get("bvid", ""), "你自己想搜一个视频看，最后选了下面这个。",
                     "", who="她自己想看的B站", seq=seq)
    return


def restore_context():
    """重启后恢复最近真实对话 / 主动发言 / 念头，并把时间锚一起恢复。

    ★ 2026-12-18（任务 A）：运行与重启用同一套组装规则。
      真实对话优先读自己落的 conv.jsonl；没有时再从 lead.json 的 wt_window 建。
      两边都只取「他那句 + 她那句」，她沉默的轮次也保留（带 silent 标记），
      绝不再把 look 的主动独白当成对话轮恢复进来。
    """
    now = _now_local()
    del CONV[:]
    del PROACTIVE[:]
    rows,meta=_recover_rows()
    CONV.extend(rows)
    USER_SEQ[0]=max([t["seq"] for t in rows] or [0])
    for t in rows:
        ts=_parse_ts(t.get("his_at") or t.get("at"))
        if ts:TIME_ANCHORS["his"]=ts
    lr=meta.get("last_reflect") or {}
    if lr.get("at") and not TIME_ANCHORS["tick"]:TIME_ANCHORS["tick"]=_parse_ts(lr.get("at"))
    # ★ 2026-12-20（6.0 形态转换）：原来这里是 `TALK_SEQ[0]=port.call("state")`，
    #   向 authority 要「他说话过几次」。生产没有那本账，序号本来就只在进程内用来
    #   判「这一拍还算不算数」，所以重启从 0 起：跨重启残留的旧计划 epoch 对不上，
    #   会在下面 _plan_valid 里自然作废，这比误发一句旧话安全。
    TALK_SEQ[0] = 0
    _project()
    last_reflect_raw = ""
    # 她说过的话：从 wt_live.jsonl 取（talk/look）；念头从 private_thoughts.jsonl 取。
    try:
        for r in live_since(0):
            t = r.get("type")
            txt = str(r.get("text") or "").strip()
            if not txt:
                continue
            ts = _parse_ts(r.get("t"))
            if t in ("talk", "look"):
                if t == "talk" and r.get("seq") is not None:
                    _ct = _last_turn_by_seq(r.get("seq"))
                    if _ct is not None and str(_ct.get("her") or "").strip():
                        txt = str(_ct.get("her") or "").strip()
                if txt not in SAID:
                    SAID.append(_clip_at_boundary(txt, 300))
                    SAID_TS.append(ts or now)
                    SAID_KIND.append(t)
                if t == "look" and ts:
                    TIME_ANCHORS["tick"] = ts
                    TIME_ANCHORS["proactive"] = ts
        del SAID[:-8]
        del SAID_TS[:-8]
        del SAID_KIND[:-8]
    except Exception:
        pass
    try:
        for r in _read_jsonl_compat(STATE / "private_thoughts.jsonl"):
            if r.get("type") != "reflect":
                continue
            txt = str(r.get("text") or "").strip()
            if not txt:
                continue
            ts = _parse_ts(r.get("t"))
            last_reflect_raw = txt
            THOUGHTS.append(txt[:2000])
            THOUGHTS_TS.append(ts or now)
            if ts:
                TIME_ANCHORS["tick"] = ts
        del THOUGHTS[:-5]
        del THOUGHTS_TS[:-5]
    except Exception:
        pass
    # ★ 2026-12-17：不再从上一拍文字解析决定（新 reflect 没有「决定：」行）。
    NEXT_ACT[0] = "reflect"
    if last_reflect_raw or THOUGHTS:
        log("恢复下一拍", "reflect")
    # ★ 2026-12-18（任务 B/C）：进度与计划一起恢复；无效计划在这里就作废，不留到 look。
    del PROGRESS[:]
    try:
        if PROGRESS_FILE.exists():
            arr = json.loads(PROGRESS_FILE.read_text(encoding="utf-8"))
            if isinstance(arr, list):
                PROGRESS.extend([x for x in arr if isinstance(x, dict) and x.get("topic")])
    except Exception:
        log("进度文件损坏，按空进度处理")
    del PROGRESS[:-PROGRESS_MAX]
    try:
        TICK_NO[0] = max([int(x.get("tick") or 0) for x in PROGRESS] + [0])
    except Exception:
        pass
    _plan_restore()
    _pok, _pwhy = _plan_valid(PLAN[0], now)
    if PLAN[0] is not None and not _pok:
        _plan_cancel_status("expired" if _pwhy in ("已过期", "对话已更新") else "cancelled", _pwhy)
        PLAN[0] = None
        log("重启后旧计划不恢复", _pwhy)
    if PLAN[0] is not None:
        NEXT_ACT[0]="speak"
        log("恢复下一拍计划",PLAN[0].get("id"))
    log("恢复时间锚 his=%s tick=%s proactive=%s" % (
        _fmt_clock(TIME_ANCHORS["his"]) or "-",
        _fmt_clock(TIME_ANCHORS["tick"]) or "-",
        _fmt_clock(TIME_ANCHORS["proactive"]) or "-",
    ))
    # 空闲退避的起点用真实的上一句「他」的话，而不是重启时刻；
    # 重启本身不算外部输入（否则每次重启都重新给 5 分钟活跃窗口）。
    try:
        h = TIME_ANCHORS.get("his")
        if h is not None:
            LAST_EXTERNAL[0] = min(time.time(), float(h.timestamp()))
    except Exception:
        pass


def _eligible_memory_count():
    """可参与主动路由的记忆条数：排除 her_thought（与插件召回口径一致）。"""
    try:
        arr = json.loads(LEAD_MEMORY.read_text(encoding="utf-8"))
        if not isinstance(arr, list):
            return 0
        return sum(1 for x in arr if isinstance(x, dict) and x.get("kind") != "her_thought")
    except Exception:
        return 0


def _proactive_pending_due(meta):
    """有没有超时未回应的主动开口（需要强制一拍让插件结算 ignored）。"""
    try:
        arr = meta.get("proactive_pending") or []
        if not isinstance(arr, list):
            return False
        now = time.time()
        for x in arr:
            at = str((x or {}).get("at") or "")
            if not at:
                continue
            try:
                dt = datetime.fromisoformat(at.replace("Z", "+00:00"))
                if now - dt.timestamp() >= PROACTIVE_REPLY_WINDOW_SEC:
                    return True
            except Exception:
                pass
    except Exception:
        pass
    return False


def read_tick_state():
    """读 lead.json 的 goals/P/VAD + 可召回记忆数 + 主动超时 + 策略变体参数。"""
    if _TICK_ROUTE is None:
        return None
    try:
        st = json.loads(LEAD_JSON.read_text(encoding="utf-8"))
        meta = st.get("meta") or {}
        strat = (((meta.get("strategy_lab") or {}).get("active") or {}).get("params") or {})
        return (
            st.get("goals") or {},
            st.get("p") or {},
            st.get("vad") or {},
            _eligible_memory_count(),
            _proactive_pending_due(meta),
            strat,
        )
    except Exception:
        return None


def read_tick_p():
    """读 lead.json 的 goals/P；失败/无模块返回 None（调用方退回固定节奏）。"""
    if _TICK_ROUTE is None:
        return None
    try:
        st = json.loads(LEAD_JSON.read_text(encoding="utf-8"))
        return (st.get("goals") or {}), (st.get("p") or {})
    except Exception:
        return None


def _p_rhythm_scale():
    """读当前 goals/P 算下一拍节奏倍率；失败返回 1.0。"""
    if _TICK_ROUTE is None:
        return 1.0
    fn = getattr(_TICK_ROUTE, "rhythm_scale", None)
    if not callable(fn):
        return 1.0
    gp = read_tick_p()
    if not gp:
        return 1.0
    try:
        return float(fn(gp[0], gp[1]))
    except Exception:
        return 1.0


def next_tick_delay(lo: float, hi: float, was_active: bool = False, next_active: bool = False):
    """空闲退避 + P 节奏：无外部输入时逐级退到 ~15min；用户说话重置。

    ★ 2026-12-16 17:45 修自激：原来 was_active / next_active 直接给短间隔，
      绕过了退避 ⇒ 他半小时没说话，她还能用 12~17s 一拍连续说话+沉淀
      （实测 [17:06:03] 17s / [17:06:49] 17s / [17:07:18] 12s / [17:07:48] 12s）。
      改成：短间隔只在「他还在场」（since < ACTIVE_WINDOW）时生效；
      他离开后，行动拍也要受空闲下限约束（idle_floor）。
    返回 (delay_sec, tier, p_scale, since_external_sec)。
    """
    since = max(0.0, time.time() - LAST_EXTERNAL[0])
    ACTIVE_WINDOW = 600.0     # 10 分钟内有他的输入 = 他还在场
    active = since < ACTIVE_WINDOW

    if was_active or next_active:
        base = random.uniform(lo, hi)
        tier = "行动后" if was_active else "下一拍行动"
        if not active:
            # 他不在场了：行动拍不许再自激，至少按空闲档走
            idle_floor = _idle_floor(since)
            if base < idle_floor:
                base = idle_floor
                tier += "→空闲兜底"
    elif since < 300:
        base = random.uniform(max(20.0, lo), max(40.0, hi))
        tier = "近5分钟"
    elif since < 900:
        base = random.uniform(90.0, 150.0)
        tier = "空闲1档"
    elif since < 3600:
        base = random.uniform(240.0, 360.0)
        tier = "空闲2档"
    else:
        base = random.uniform(840.0, 1020.0)
        tier = "空闲3档"
    scale = _p_rhythm_scale()
    delay = max(5.0, base * scale)
    if not was_active and not next_active:
        QUIET_STREAK[0] += 1
    return delay, tier, scale, since


def _idle_floor(since: float) -> float:
    """他离开后每拍的最短间隔（秒）：越久没说话，她越不该高频自转。"""
    if since < 900:
        return 90.0
    if since < 3600:
        return 240.0
    return 600.0


def loop_look(lo: float, hi: float):
    WAKE.wait(6)
    WAKE.clear()
    while True:
        try:
            write_heartbeat()
            if not BRAIN_RUN[0]:
                WAKE.wait(1)
                WAKE.clear()
                continue
            # ★ 2026-12-19（硬项 #4）：每拍先看 recall 是否在降级；变了才报一次
            _embed_degrade_check()
            LOOK_COUNT[0] += 1
            # ★ 2026-12-15 21:35：不再用随机概率决定主动/沉淀；
            #   由上一拍沉淀最后写的「决定：说话 / 继续沉淀 / 娱乐」直接决定下一拍。
            ts = read_tick_state() if _TICK_ROUTE is not None else None
            mem_n = int(ts[3]) if ts else 0
            pending_due = bool(ts[4]) if ts else False
            act = NEXT_ACT[0]
            # ★ 2026-12-23：说话仍归 --look，娱乐归 --entertain（两者互不打开）。
            if act == "speak" and not LOOK_ON[0]:
                act = "reflect"
            if act == "entertain" and not ENTERTAIN_ON[0]:
                act = "reflect"
            if pending_due:
                act = "reflect"
                log("主动待结算超时，先沉淀一拍")
            log("tick决策 next=%s（由上一拍沉淀决定） mem=%d" % (act, mem_n))
            was_active = False
            if act == "speak":
                was_active = True
                do_look()
                NEXT_ACT[0] = "reflect"  # 说完（或她选择沉默）后回到沉淀
            elif act == "entertain":
                _ok_e, _why_e = _ent_allowed(_now_local())
                if _ok_e and TALK_WAIT[0] == 0:
                    was_active = True
                    do_entertain(NEXT_WANT[0])
                else:
                    log("娱乐拍取消", _why_e or "他在说话")
                NEXT_ACT[0] = "reflect"
                NEXT_WANT[0] = ""
            else:
                do_reflect()
            # ★ 2026-12-17（Fix2-A3）：不再因 NEXT_ACT=speak 就给 8~20s 短延迟（撤掉强制 look + 短延迟）
            pending_active = bool(LOOK_ON[0] and NEXT_ACT[0] == "entertain")
            delay, tier, scale, since = next_tick_delay(lo, hi, was_active, pending_active)
            log("下一拍等待 %.0fs（%s，P节奏×%.2f，距外部输入 %.0fs，连续空闲%d拍）" % (
                delay, tier, scale, since, QUIET_STREAK[0]))
            write_heartbeat()
            if WAKE.is_set():
                WAKE.clear()
                log("等待前已有外部输入，立即进入下一拍")
                continue
            woke = WAKE.wait(delay)
            if woke:
                WAKE.clear()
                log("空闲等待被外部输入打断，立即进入下一拍")
        except Exception as e:
            log("look 异常", type(e).__name__, str(e)[:120])
            WAKE.wait(5)
            WAKE.clear()


# ───────────────────────── HTTP ─────────────────────────

_REC = {"streams": [], "model": None, "recording": False}


def rec_open():
    """常驻打开所有麦克风输入流。
    关键：按键时才新开的流，头 1~2 秒经常是静音（麦克风/APO 还没醒），
    实测常驻流能收到 rms 0.04 的说话声，而按需新开的流只有 1e-5。
    """
    global _REC
    if _REC.get("streams"):
        return True
    try:
        import sounddevice as sd
        cands = []
        try:
            for i, d in enumerate(sd.query_devices()):
                if d.get("max_input_channels", 0) < 1:
                    continue
                api = d.get("hostapi")
                nm = str(d.get("name") or "")
                if api == 0:
                    if "声音映射器" in nm or "主声音" in nm or "Sound Mapper" in nm:
                        continue
                    cands.append((i, nm, 16000, "int16", "MME"))
                elif api == 2:
                    sr = int(round(float(d.get("default_samplerate") or 48000)))
                    if sr <= 0:
                        sr = 48000
                    cands.append((i, nm, sr, "float32", "WASAPI"))
        except Exception:
            pass
        if not cands:
            cands = [(None, "default", 16000, "int16", "default")]
        streams = []
        for dev, nm, sr, dt, api in cands[:6]:
            state = {"dev": dev, "name": nm, "api": api, "sr": sr, "dtype": dt,
                     "stream": None, "chunks": []}
            try:
                st = sd.InputStream(samplerate=sr, channels=1, dtype=dt,
                                    blocksize=1600 if sr == 16000 else 4800, device=dev,
                                    callback=lambda indata, frames, t, status, s=state:
                                        s["chunks"].append(indata.copy()) if _REC.get("recording") else None)
                st.start()
                state["stream"] = st
                streams.append(state)
            except Exception as e:
                log("打开麦克风失败", nm, api, type(e).__name__, str(e)[:80])
        if not streams:
            log("麦克风初始化失败", "没有可用麦克风")
            return False
        _REC["streams"] = streams
        log("麦克风已就绪", "设备=" + ",".join("%s[%s]" % (s["name"], s["api"]) for s in streams))
        return True
    except Exception as e:
        log("麦克风初始化失败", type(e).__name__, str(e)[:120])
        return False


def rec_start():
    """开始录音（按住说话）：流是常驻的，这里只需清空缓存并开始收集。"""
    global _REC
    if _REC.get("recording"):
        return False
    if not _REC.get("streams") and not rec_open():
        return False
    for s in _REC["streams"]:
        s["chunks"] = []
    _REC["recording"] = True
    log("录音开始", "设备=" + ",".join("%s[%s]" % (s["name"], s["api"]) for s in _REC["streams"]))
    live_push({"type": "rec", "on": True, "t": datetime.now().isoformat(timespec="seconds")})
    return True


def rec_stop() -> str:
    """停止录音并转写（云端识图模型优先，失败退回本地 whisper；麦克风流保持常驻不关）。"""
    global _REC
    if not _REC.get("recording"):
        return ""
    _REC["recording"] = False
    streams = _REC.get("streams") or []
    if not streams:
        return ""
    snapshot = []
    for s in streams:
        ch = s.get("chunks") or []
        snapshot.append({"name": s.get("name"), "api": s.get("api"),
                         "sr": s.get("sr"), "dtype": s.get("dtype"),
                         "chunks": list(ch)})
        s["chunks"] = []
    def _rec_event(**kw):
        d = {"type": "rec", "on": False, "t": datetime.now().isoformat(timespec="seconds")}
        d.update(kw)
        live_push(d)
    try:
        import numpy as np, wave
        best = None
        levels = []
        for s in snapshot:
            ch = s.get("chunks") or []
            if not ch:
                continue
            a = np.concatenate(ch, axis=0).reshape(-1)
            if s.get("dtype") == "int16":
                f = a.astype(np.float32) / 32768.0
            else:
                f = a.astype(np.float32)
            sr = int(s.get("sr") or 16000)
            rms = float(np.sqrt((f * f).mean()))
            levels.append("%s[%s]=%.6f" % (s.get("name") or "?", s.get("api") or "?", rms))
            # 选电平最高的一路，保留它自己的采样率（云端 ASR 直接吃原生 48k/16k，不做有损下采样）
            if best is None or rms > best[0]:
                best = (rms, rms, "%s[%s]" % (s.get("name") or "?", s.get("api") or "?"), f, sr)
        log("录音电平", "; ".join(levels))
        if best is None:
            _rec_event(empty=True)
            return ""
        _score, rms, name, audio_raw, sr = best
        dur = len(audio_raw) / float(sr)
        peak = float(np.abs(audio_raw).max())
        log("录音设备", name, "sr=%d" % sr, "rms=%.6f" % rms, "peak=%.5f" % peak, "%.1fs" % dur)
        if dur < 0.4:
            log("录音太短 %.2fs" % dur)
            _rec_event(empty=True)
            return ""
        _rec_event(busy=True)
        wav_raw = STATE / "_rec_raw.wav"
        raw = np.clip(audio_raw, -1.0, 1.0).astype(np.float32)
        with wave.open(str(wav_raw), "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(sr)
            w.writeframes((raw * 32767.0).astype(np.int16).tobytes())
        # 麦克风电平可能极低：云端先归一化到 rms 0.05 再识别
        norm_f = audio_raw
        if rms > 1e-7:
            gain = min(0.05 / rms, 3000.0)
            norm_f = np.clip(audio_raw * gain, -1.0, 1.0).astype(np.float32)
        wav = STATE / "_rec.wav"
        with wave.open(str(wav), "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(sr)
            w.writeframes((norm_f * 32767.0).astype(np.int16).tobytes())
        text = ""
        try:
            text = asr_voxtral(wav)
            log("云端转写(voxtral %.1fs)" % dur, text[:60])
        except Exception as e:
            log("voxtral 识别失败", type(e).__name__, str(e)[:120], "→ 识图模型")
            try:
                text = asr_cloud(wav)
                log("识图模型转写(%.1fs)" % dur, text[:60])
            except Exception as e2:
                log("识图模型识别失败", type(e2).__name__, str(e2)[:120], "→ 本地 whisper")
                if _REC["model"] is None:
                    from faster_whisper import WhisperModel
                    _REC["model"] = WhisperModel("large-v3", device="cpu", compute_type="int8")
                # 本地 whisper 只吃 16k：均值滤波 + 抽取（仅兜底路径用）
                norm16 = norm_f
                if sr != 16000 and len(norm16) > 1:
                    k = max(1, int(round(sr / 16000.0)))
                    if k > 1:
                        ker = np.ones(k, dtype=np.float32) / float(k)
                        norm16 = np.convolve(norm16, ker, mode="same")[::k].astype(np.float32)
                segs, _info = _REC["model"].transcribe(norm16, language="zh", vad_filter=True)
                text = "".join(s.text for s in segs).strip()
                log("本地转写(%.1fs)" % dur, text[:60])
        if not text:
            _rec_event(empty=True)
        return text
    except Exception as e:
        log("转写失败", type(e).__name__, str(e)[:160])
        _rec_event(empty=True)
        return ""


def loop_hotkey():
    """全局「、」键按住说话：桌宠窗没焦点 / 游戏全屏时也能用（只读键状态，不抢按键）。"""
    try:
        import ctypes
        u = ctypes.windll.user32
    except Exception as e:
        log("热键不可用", type(e).__name__, str(e)[:80])
        return
    VK_HOTKEY = 0xDC  # VK_OEM_5：主键盘上打「、」的那个键（\ 键）
    was = False
    while True:
        try:
            now = bool(u.GetAsyncKeyState(VK_HOTKEY) & 0x8000)
            if now and not was:
                # ★ 2026-12-23（用户要求）：「她的运行」只控主动思考/主动开口，
                #   不影响他跟她说话。热键说话归 talk 通道，这里不再看 BRAIN_RUN。
                rec_start()
            elif was and not now:
                if _REC.get("recording"):
                    def _finish():
                        txt = rec_stop()
                        if txt:
                            do_talk(txt)
                    threading.Thread(target=_finish, daemon=True).start()
            was = now
        except Exception:
            pass
        time.sleep(0.03)


class H(BaseHTTPRequestHandler):
    def _json(self, code: int, obj):
        b = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(b)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8", "replace"))
        except Exception:
            return {}

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "POST, GET, OPTIONS")
        self.end_headers()

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/live":
            since = int((parse_qs(u.query).get("since") or ["0"])[0] or 0)
            items = live_since(since)
            return self._json(200, {"items": items, "last": (items[-1]["id"] if items else since),
                                    "pet_on": PET_SHOW[0], "pet_show": PET_SHOW[0],
                                    "brain_run": BRAIN_RUN[0], "vision": VISION_ON[0],
                                    "entertain": ENTERTAIN_ON[0], "entertain_say": ENTERTAIN_SAY[0]})
        if u.path == "/state":
            try:
                _embed_degrade_check()
            except Exception:
                pass
            return self._json(200, {"ok": True, "tts": _tts_ok, "said": len(SAID),
                                    "hist": sum(1 for t in CONV if t.get("her")) * 2,
                                    "conv_turns": len(CONV), "proactive": len(PROACTIVE),
                                    "desc": (_last_desc[:120] if VISION_ON[0] else ""),
                                    "embed_ok": EMBED_NOW["ok"],
                                    "embed_reason": EMBED_NOW["reason"],
                                    "embed_since": EMBED_NOW["since"],
                                    "embed_degrade_count": EMBED_NOW["count"],
                                    "pet_on": PET_SHOW[0], "pet_show": PET_SHOW[0],
                                    "brain_run": BRAIN_RUN[0], "vision": VISION_ON[0],
                                    "entertain": ENTERTAIN_ON[0], "entertain_say": ENTERTAIN_SAY[0]})
        if u.path.startswith("/audio/"):
            name = u.path[len("/audio/"):]
            f = TTSD / name
            if not f.exists() or f.suffix != ".wav":
                return self._json(404, {"ok": False})
            data = f.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(data)
            return
        return self._json(404, {"ok": False, "path": u.path})

    def do_POST(self):
        u = urlparse(self.path)
        b = self._body()
        if u.path == "/talk":
            text = str(b.get("text") or "")
            if not text.strip():
                return self._json(400, {"ok": False, "error": "empty"})
            threading.Thread(target=do_talk,args=(text,_register()),daemon=True).start()
            return self._json(200, {"ok": True, "accepted": True})
        if u.path == "/rec/start":
            return self._json(200, {"ok": rec_start()})
        if u.path == "/rec/stop":
            text = rec_stop()
            if text:
                threading.Thread(target=do_talk,args=(text,_register()),daemon=True).start()
            return self._json(200, {"ok": bool(text), "text": text})
        if u.path == "/look":
            threading.Thread(target=do_look, args=(bool(b.get("force")),), daemon=True).start()
            return self._json(200, {"ok": True})
        if u.path == "/pet":
            # 2026-12-16 12:40：桌宠开关只管「窗口显不显示」，不再停她的 tick/沉淀/娱乐。
            PET_SHOW[0] = bool(b.get("on", True))
            save_ui_flags()
            log("桌宠显示", "开" if PET_SHOW[0] else "关", "（大脑照常运行）")
            return self._json(200, {"ok": True, "pet_on": PET_SHOW[0],
                                    "pet_show": PET_SHOW[0], "brain_run": BRAIN_RUN[0]})
        if u.path == "/brain-run":
            BRAIN_RUN[0] = bool(b.get("on", True))
            save_ui_flags()
            WAKE.set()
            log("大脑运行", "开" if BRAIN_RUN[0] else "暂停")
            return self._json(200, {"ok": True, "brain_run": BRAIN_RUN[0]})
        if u.path == "/entertain":
            # 2026-12-23：娱乐开关（自主看B站）与「观后感外发」开关；默认都关。
            if "on" in b:
                ENTERTAIN_ON[0] = bool(b.get("on"))
            if "say" in b:
                ENTERTAIN_SAY[0] = bool(b.get("say"))
            save_ui_flags()
            log("娱乐", "开" if ENTERTAIN_ON[0] else "关",
                "；观后感外发", "开" if ENTERTAIN_SAY[0] else "关")
            return self._json(200, {"ok": True, "entertain": ENTERTAIN_ON[0],
                                    "entertain_say": ENTERTAIN_SAY[0]})
        if u.path == "/vision":
            # 2026-12-16 13:00：识图开关——决定她能不能截屏看他的屏幕。
            # 15:50 修：走 set_vision()，关掉时真正清掉模块级 _last_desc。
            set_vision(bool(b.get("on", False)))
            log("识图", "开（她能看到他屏幕）" if VISION_ON[0] else "关（她看不到屏幕）")
            return self._json(200, {"ok": True, "vision": VISION_ON[0]})
        if u.path == "/regen":
            try:
                seq = int(b.get("seq") or 0)
            except Exception:
                seq = 0
            if seq <= 0:
                return self._json(400, {"ok": False, "error": "seq 必填"})
            return self._json(200, do_regen(seq))
        if u.path == "/swipe":
            try:
                seq = int(b.get("seq") or 0)
            except Exception:
                seq = 0
            if seq <= 0:
                return self._json(400, {"ok": False, "error": "seq 必填"})
            return self._json(200, do_swipe(seq, b.get("dir"), b.get("index")))
        if u.path == "/rollback":
            try:
                seq = int(b.get("seq") or 0)
            except Exception:
                seq = 0
            if seq <= 0:
                return self._json(400, {"ok": False, "error": "seq 必填"})
            return self._json(200, do_rollback(seq))
        return self._json(404, {"ok": False})

    def log_message(self, *a):
        pass


ENABLE_TTS = True


def main():
    global ENABLE_TTS, TTS_MODE, SAPI_VOICE, SAPI_RATE, REFLECT_EVERY
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8813)
    ap.add_argument("--interval-min", type=float, default=8.0)
    ap.add_argument("--interval-max", type=float, default=20.0)
    ap.add_argument("--no-tts", action="store_true")
    ap.add_argument("--tts", choices=["sapi", "cloud", "breeze"], default="breeze")
    ap.add_argument("--voice", default="Microsoft Huihui Desktop")
    ap.add_argument("--rate", type=int, default=0)
    ap.add_argument("--reflect-every", type=int, default=2)
    ap.add_argument("--no-look", action="store_true")
    ap.add_argument("--look", action="store_true",
                    help="enable state-gated proactive speech opportunity (default off)")
    ap.add_argument("--vision", action="store_true",
                    help="enable screen capture + 7899 vision inside proactive look (default off)")
    ap.add_argument("--entertain", action="store_true",
                    help="allow the autonomous Bilibili entertainment beat when he is away (default off)")
    ap.add_argument("--entertain-say", action="store_true",
                    help="send the after-watch note to him proactively (default off: memory+console only)")
    ap.add_argument("--no-tools", action="store_true",
                    help="disable action/tool channel (default enabled for talk/look; state-gated)")
    a = ap.parse_args()
    LOOK_ON[0] = bool(a.look and not a.no_look)
    VISION_ON[0] = bool(a.vision and not a.no_look)
    ENTERTAIN_ON[0] = bool(a.entertain)
    ENTERTAIN_SAY[0] = bool(a.entertain_say)
    TOOLS_ON[0] = not a.no_tools
    ENABLE_TTS = not a.no_tts
    TTS_MODE = a.tts
    SAPI_VOICE = a.voice
    SAPI_RATE = a.rate
    REFLECT_EVERY = a.reflect_every
    load_ui_flags()
    init_heartbeat()
    restore_context()
    log("恢复看过的视频", restore_watched(), "条")
    log("恢复上下文 对话%d轮 主动%d条 说过%d句 念头%d条" % (
        len(CONV), len(PROACTIVE), len(SAID), len(THOUGHTS)))
    try:
        rec_open()
    except Exception:
        pass
    threading.Thread(target=loop_hotkey, daemon=True).start()
    if not a.no_look:
        threading.Thread(target=loop_look, args=(a.interval_min, a.interval_max), daemon=True).start()
    log("brain up :%d  tts=%s  look=[%.0f,%.0f]s  proactive=%s vision=%s entertain=%s(say=%s)" % (a.port, ENABLE_TTS, a.interval_min, a.interval_max, "on" if LOOK_ON[0] else "off", "on" if VISION_ON[0] else "off", "on" if ENTERTAIN_ON[0] else "off", "on" if ENTERTAIN_SAY[0] else "off"))
    ThreadingHTTPServer(("127.0.0.1", a.port), H).serve_forever()


if __name__ == "__main__":
    main()
