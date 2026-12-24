# -*- coding: utf-8 -*-
"""AI 陪伴 · 陪玩控制台（本地 :8814）

小前端：一键启停整套系统（大脑 + 桌宠）、桌宠开关、她说过的话、她的记忆沉淀。
自身很轻，只用标准库 + psutil；停了桌宠它还在，方便再一键拉起来。
"""
import json
import os
import subprocess
import sys
import time
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

HOME = Path(r"D:\xunlian\wt_home")
STATE = HOME / "state"
LIVE = STATE / "wt_live.jsonl"
CONV = STATE / "conv.jsonl"
MEM = Path(r"D:\xunlian\dsh_home\state\lead-memory.json")
REASON = Path(r"D:\xunlian\dsh_home\state\lead-reasoning.jsonl")
PY = r"D:\PYTHON\python.exe"
ELECTRON = r"F:\bot\cicilia-agent\frontend\node_modules\electron\dist\electron.exe"
BRAIN_PORT = 8813
PANEL_PORT = 8814
NO_WIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
NEW_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def brain_state(timeout=0.7):
    try:
        req = urllib.request.Request("http://127.0.0.1:%d/state" % BRAIN_PORT)
        with OPENER.open(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except Exception:
        return None


def brain_set_pet(on):
    req = urllib.request.Request(
        "http://127.0.0.1:%d/pet" % BRAIN_PORT,
        data=json.dumps({"on": bool(on)}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with OPENER.open(req, timeout=2.5) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def find_procs():
    """只找我们自己的大脑和桌宠进程，不碰别的 electron / python。"""
    brain, pet = [], []
    try:
        import psutil
        for p in psutil.process_iter(["pid", "name", "cmdline"]):
            try:
                name = (p.info.get("name") or "").lower()
                cmd = " ".join(p.info.get("cmdline") or [])
                if name.startswith("python") and "_brain.py" in cmd and "wt_home" in cmd:
                    brain.append(p.pid)
                elif name == "electron.exe" and ("pet_app" in cmd or "cicilia-pet" in cmd):
                    pet.append(p.pid)
            except Exception:
                pass
    except Exception:
        pass
    return brain, pet


def kill_pids(pids):
    try:
        import psutil
    except Exception:
        return
    for pid in pids:
        try:
            p = psutil.Process(pid)
            for c in p.children(recursive=True):
                try:
                    c.kill()
                except Exception:
                    pass
            p.kill()
        except Exception:
            pass


def status():
    st = brain_state()
    b, e = find_procs()
    return {
        "ok": True,
        "brain": {"running": st is not None, "port": BRAIN_PORT, "state": st},
        "pet": {"running": bool(e), "pids": e},
        "pet_on": (bool(st.get("pet_on", True)) if st is not None else None),
    }


def ensure_pet():
    """确保桌宠窗口在跑；返回 (是否这次新起, 当前 pids)。"""
    b, e = find_procs()
    if e:
        return False, e
    subprocess.Popen(
        [ELECTRON, str(HOME / "pet_app")],
        cwd=str(HOME), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=NO_WIN | NEW_GROUP,
    )
    for _ in range(12):
        time.sleep(0.3)
        _, e = find_procs()
        if e:
            break
    return True, e


def ensure_embed_shim():
    """2026-12-17: 拉起本机 bge-m3 embedding shim (:2391) —— recall 用它；不在就退化成 keyword。"""
    def _up():
        try:
            with OPENER.open("http://127.0.0.1:2391/health", timeout=2) as r:
                return getattr(r, "status", 200) == 200
        except Exception:
            return False
    if _up():
        return True
    try:
        env = dict(os.environ)
        env.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
        env.setdefault("HF_HUB_OFFLINE", "1")
        logf = open(r"F:\bot\xunlian\models\bge_m3_shim.log", "ab")
        subprocess.Popen(
            [PY, "-I", r"F:\bot\xunlian\models\bge_m3_shim.py"],
            stdin=subprocess.DEVNULL, stdout=logf, stderr=subprocess.STDOUT,
            creationflags=NO_WIN | NEW_GROUP, close_fds=True, env=env,
        )
    except Exception as e:
        print("[panel] WARN: embed shim start failed: %s" % e, flush=True)
        return False
    for _ in range(45):
        time.sleep(1.0)
        if _up():
            return True
    print("[panel] WARN: bge-m3 shim 2391 unreachable — recall will degrade to keyword", flush=True)
    return False


def start_all():
    launched = []
    ensure_embed_shim()
    if brain_state(0.5) is None:
        try:
            out = open(STATE / "_brain.log", "ab")
        except Exception:
            out = subprocess.DEVNULL
        subprocess.Popen(
            [PY, "-I", "-X", "utf8", str(HOME / "_brain.py"), "--interval-min", "8", "--interval-max", "20", "--reflect-every", "2", "--no-tts", "--look", "--entertain"],
            cwd=str(HOME), stdin=subprocess.DEVNULL, stdout=out, stderr=out,
            creationflags=NO_WIN | NEW_GROUP,
        )
        launched.append("brain")
        for _ in range(30):
            time.sleep(0.3)
            if brain_state(0.4) is not None:
                break
    b, e = find_procs()
    if not e:
        subprocess.Popen(
            [ELECTRON, str(HOME / "pet_app")],
            cwd=str(HOME), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=NO_WIN | NEW_GROUP,
        )
        launched.append("pet")
        time.sleep(2.2)
    s = status()
    s["launched"] = launched
    return s


def stop_all():
    b, e = find_procs()
    kill_pids(b + e)
    time.sleep(0.6)
    s = status()
    s["killed"] = {"brain": b, "pet": e}
    return s


def read_reasoning():
    """读插件落盘的思考（state/lead-reasoning.jsonl），返回 [(ts, reasoning, text)]。"""
    out = []
    try:
        if not REASON.exists():
            return out
        for line in REASON.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except Exception:
                continue
            ts = _parse_ts(d.get("t"))
            r = str(d.get("reasoning") or "").strip()
            if ts is None or not r:
                continue
            out.append((ts, r, str(d.get("text") or "")))
    except Exception:
        pass
    out.sort(key=lambda x: x[0])
    return out


def _norm_key(s):
    """去掉标点空白，只留中文数字英文，用于正文比对。"""
    import re as _re
    return _re.sub(r"[^\u4e00-\u9fff0-9A-Za-z]+", "", str(s or ""))


def _parse_ts(s):
    try:
        t = str(s or "").strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(t)
        if dt.tzinfo is not None:
            dt = dt.astimezone().replace(tzinfo=None)
        return dt.timestamp()
    except Exception:
        return None


def read_conv():
    """读真实对话轮（seq → turn），给控制台的 talk 卡片补版本与当前选中文本。"""
    out = {}
    try:
        if not CONV.exists():
            return out
        raw = CONV.read_text(encoding="utf-8", errors="replace").strip()
        if not raw:
            return out
        rows = json.loads(raw) if raw.startswith("[") else [
            json.loads(x) for x in raw.splitlines() if x.strip()]
        for t in rows:
            if isinstance(t, dict) and t.get("seq") is not None:
                try:
                    out[int(t["seq"])] = t
                except Exception:
                    pass
    except Exception:
        pass
    return out


def read_messages(limit=200):
    items = []
    reasons = read_reasoning()
    if LIVE.exists():
        raw = []
        for i, line in enumerate(LIVE.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if not line.strip():
                continue
            try:
                d = json.loads(line)
            except Exception:
                continue
            d["id"] = i
            raw.append(d)
        # ★ 语音补推（talk_audio / look_audio）与文字那条合并：
        #   先建 (基础类型, 时间) → 音频 的索引，再把音频挂回原条目。
        audio_map = {}
        for d in raw:
            t = str(d.get("type") or "")
            if not t.endswith("_audio"):
                continue
            base = t[: -len("_audio")]
            a = str(d.get("audio") or "").strip()
            if a:
                audio_map[(base, str(d.get("t") or ""))] = a
        for d in raw:
            t = str(d.get("type") or "")
            if t == "silent":
                continue
            if t.endswith("_audio"):
                continue
            if not str(d.get("text") or "").strip():
                continue
            if not d.get("audio"):
                d["audio"] = audio_map.get((t, str(d.get("t") or "")), "")
            items.append(d)
        # ★ 思考配对（2026-12-16 修）：两遍匹配，先全局正文配对（避免无思考的条目
        #   靠时间偷走别人的思考），剩下的才按 45 秒内最近时间补配。
        rkeys = [_norm_key(x[2]) for x in reasons]
        used_r = set()
        matched = {}
        items_info = []
        for idx, d in enumerate(items):
            ts = _parse_ts(d.get("t"))
            reply = _norm_key(d.get("text"))
            items_info.append((idx, ts, reply))
        # 第一遍：正文配对。按匹配分数 + 时间差取最优，不按理由文件顺序“先到先得”。
        for idx, ts, reply in items_info:
            if not reply:
                continue
            best = None
            for k, (rts, rtext, _rtext_reply) in enumerate(reasons):
                if k in used_r:
                    continue
                key = rkeys[k]
                if not key:
                    continue
                score = 0
                if reply == key:
                    score = 100000 + len(key)
                elif reply.startswith(key) or key.startswith(reply):
                    n = min(len(reply), len(key))
                    if n >= 6:
                        score = 50000 + n
                elif len(reply) >= 20 and reply[:20] in key:
                    score = 10000 + 20
                elif len(key) >= 20 and key[:20] in reply:
                    score = 10000 + 20
                if score <= 0:
                    continue
                gap = abs((rts or 0) - (ts or 0)) if (rts is not None and ts is not None) else 9999
                cand = (score, -gap, k)
                if best is None or cand > best:
                    best = cand
            if best is not None:
                k = best[2]
                used_r.add(k)
                matched[idx] = reasons[k][1]
        # 第二遍：正文没配上的，按时间最近一对一补（≤45 秒）。
        pairs = []
        for idx, ts, _reply in items_info:
            if idx in matched or ts is None:
                continue
            for k, (rts, _rtext, _rr) in enumerate(reasons):
                if k in used_r:
                    continue
                gap = abs(rts - ts)
                if gap <= 45:
                    pairs.append((gap, idx, k))
        pairs.sort()
        for gap, idx, k in pairs:
            if idx in matched or k in used_r:
                continue
            used_r.add(k)
            matched[idx] = reasons[k][1]
        for idx, think in matched.items():
            items[idx]["think"] = think
        # ★ 2026-12-23：talk 卡片以 conv.jsonl 为准（svipes / 当前选中版本 / 版本号）
        conv = read_conv()
        last_seq = max(conv) if conv else None
        # ★ 2026-12-23 复读修复：先按文本配对，再信 seq。
        #   wt_live 的 talk.seq 可能来自旧的进程内 TALK_SEQ（与 conv 的 USER_SEQ 不是一本账），
        #   直接按 seq 取 conv 会把卡片文本换成别的轮次 → 控制台看起来就像她在复读。
        conv_list = sorted(conv.values(), key=lambda x: int(x.get("seq") or 0))
        def _wb_texts(_t):
            _vals = [str(_t.get("her") or "").strip()]
            for _s in (_t.get("swipes") or []):
                if isinstance(_s, dict):
                    _vals.append(str(_s.get("text") or "").strip())
            return [v for v in _vals if v]
        _failed_turns = [x for x in conv_list
                         if x.get("her_kind") == "failed" and not str(x.get("her") or "").strip()]
        for d in items:
            if d.get("type") != "talk":
                continue
            live_text = str(d.get("text") or "").strip()
            turn = None
            for x in reversed(conv_list):
                if live_text and live_text in _wb_texts(x):
                    turn = x
                    break
            if turn is None and live_text == "（没接上话）" and _failed_turns:
                turn = _failed_turns[-1]
            if turn is None and d.get("seq") is not None:
                try:
                    _cand = conv.get(int(d["seq"]))
                except Exception:
                    _cand = None
                if _cand is not None:
                    _ct = str(_cand.get("her") or "").strip()
                    if not _ct or live_text in _wb_texts(_cand):
                        turn = _cand
            if turn is None:
                continue
            try:
                d["seq"] = int(turn.get("seq"))
            except Exception:
                continue
            sw = turn.get("swipes")
            if not isinstance(sw, list) or not sw:
                her = str(turn.get("her") or "").strip()
                if her:
                    sw = [{"text": her, "think": "", "at": turn.get("her_at"), "kind": "talk"}]
                else:
                    sw = []
            sw_out = []
            for item in sw:
                t = str(item.get("text") or "")
                th = str(item.get("think") or "")
                if not th and t == live_text:
                    th = str(d.get("think") or "")
                sw_out.append({"text": t, "think": th})
            try:
                sid = int(turn.get("swipe_id") or 0)
            except Exception:
                sid = 0
            if sw_out:
                sid = max(0, min(sid, len(sw_out) - 1))
                cur = sw_out[sid]
                d["text"] = cur["text"]
                if cur.get("think"):
                    d["think"] = cur["think"]
                elif cur["text"] == live_text:
                    pass
                else:
                    d["think"] = ""
            d["swipe_id"] = sid
            d["swipes"] = sw_out
            d["is_last_talk"] = (last_seq is not None and d["seq"] == last_seq)
    items.reverse()
    return {"ok": True, "total": len(items), "items": items[:limit]}


def read_memories(kind="", limit=300):
    try:
        data = json.loads(MEM.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            data = []
    except Exception:
        data = []
    counts = {}
    for x in data:
        k = x.get("kind") or "?"
        counts[k] = counts.get(k, 0) + 1
    if kind:
        ks = set(kind.split(","))
        data = [x for x in data if (x.get("kind") or "?") in ks]
    data = sorted(data, key=lambda x: str(x.get("at") or ""), reverse=True)
    return {"ok": True, "total": len(data), "counts": counts, "items": data[:limit]}


class H(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8", "replace"))
        except Exception:
            return {}

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        try:
            if u.path in ("/", "/index.html"):
                f = HOME / "panel.html"
                if not f.exists():
                    return self._json(404, {"ok": False, "error": "panel.html missing"})
                return self._send(200, f.read_bytes(), "text/html; charset=utf-8")
            if u.path == "/avatar.png":
                f = HOME / "assets" / "cicilia_640.png"
                if not f.exists():
                    return self._json(404, {"ok": False})
                return self._send(200, f.read_bytes(), "image/png")
            if u.path == "/api/status":
                return self._json(200, status())
            if u.path == "/api/messages":
                limit = int((q.get("limit") or ["200"])[0] or 200)
                return self._json(200, read_messages(max(1, min(2000, limit))))
            if u.path == "/api/memories":
                kind = (q.get("kind") or [""])[0]
                limit = int((q.get("limit") or ["300"])[0] or 300)
                return self._json(200, read_memories(kind, max(1, min(2000, limit))))
            return self._json(404, {"ok": False, "path": u.path})
        except Exception as e:
            return self._json(500, {"ok": False, "error": type(e).__name__ + ": " + str(e)[:200]})

    def do_POST(self):
        u = urlparse(self.path)
        b = self._body()
        try:
            if u.path == "/api/start-all":
                return self._json(200, start_all())
            if u.path == "/api/stop-all":
                return self._json(200, stop_all())
            if u.path == "/api/vision":
                try:
                    req = urllib.request.Request(
                        "http://127.0.0.1:%d/vision" % BRAIN_PORT,
                        data=json.dumps({"on": bool(b.get("on", False))}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with OPENER.open(req, timeout=2.5) as rr:
                        d = json.loads(rr.read().decode("utf-8", "replace"))
                except Exception:
                    return self._json(409, {"ok": False, "error": "大脑还没启动，先点「一键启动整套系统」"})
                return self._json(200, {"ok": True, "vision": d.get("vision")})
            if u.path == "/api/entertain":
                body = {}
                if "on" in b:
                    body["on"] = bool(b.get("on"))
                if "say" in b:
                    body["say"] = bool(b.get("say"))
                try:
                    req = urllib.request.Request(
                        "http://127.0.0.1:%d/entertain" % BRAIN_PORT,
                        data=json.dumps(body).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with OPENER.open(req, timeout=2.5) as rr:
                        d = json.loads(rr.read().decode("utf-8", "replace"))
                except Exception:
                    return self._json(409, {"ok": False, "error": "大脑还没启动，先点「一键启动整套系统」"})
                return self._json(200, {"ok": True, "entertain": d.get("entertain"),
                                        "entertain_say": d.get("entertain_say")})
            if u.path == "/api/brain-run":
                try:
                    req = urllib.request.Request(
                        "http://127.0.0.1:%d/brain-run" % BRAIN_PORT,
                        data=json.dumps({"on": bool(b.get("on", True))}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with OPENER.open(req, timeout=2.5) as rr:
                        d = json.loads(rr.read().decode("utf-8", "replace"))
                except Exception:
                    return self._json(409, {"ok": False, "error": "大脑还没启动，先点「一键启动整套系统」"})
                return self._json(200, {"ok": True, "brain_run": d.get("brain_run")})
            if u.path in ("/api/regen", "/api/swipe", "/api/rollback"):
                target = "http://127.0.0.1:%d%s" % (BRAIN_PORT, u.path[len("/api"):])
                try:
                    req = urllib.request.Request(
                        target,
                        data=json.dumps(b, ensure_ascii=False).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with OPENER.open(req, timeout=330) as rr:
                        d = json.loads(rr.read().decode("utf-8", "replace"))
                except Exception as e:
                    return self._json(502, {"ok": False, "error": "大脑没有响应：" + type(e).__name__})
                return self._json(200, d)
            if u.path == "/api/pet":
                try:
                    r = brain_set_pet(bool(b.get("on", True)))
                except Exception:
                    return self._json(409, {"ok": False, "error": "大脑还没启动，先点「一键启动整套系统」"})
                launched = False
                pids = []
                if bool(b.get("on", True)):
                    launched, pids = ensure_pet()
                return self._json(200, {"ok": True, "pet_on": r.get("pet_on"),
                                        "pet_running": bool(pids), "launched_pet": launched})
            return self._json(404, {"ok": False})
        except Exception as e:
            return self._json(500, {"ok": False, "error": type(e).__name__ + ": " + str(e)[:200]})

    def log_message(self, *a):
        pass


class PanelServer(ThreadingHTTPServer):
    # 2026-12-16：禁掉地址复用，避免多个 panel_server 同时绑定 8814（Windows 下会同时 LISTEN）
    allow_reuse_address = False


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    print("[panel] http://127.0.0.1:%d/" % PANEL_PORT, flush=True)
    PanelServer(("127.0.0.1", PANEL_PORT), H).serve_forever()


if __name__ == "__main__":
    main()
