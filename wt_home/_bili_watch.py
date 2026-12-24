# -*- coding: utf-8 -*-
"""B 站“看视频”执行器：搜索 -> 下载 -> ASR 转写 + 抽帧视觉描述。

只做数据和执行；怎么选、看完想什么由 _brain.py 里那两次 DSH 调用决定。
所有失败都如实返回/抛错，不伪造内容。
"""
import base64
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
VISION_URL = "http://127.0.0.1:7899/v1/chat/completions"
VISION_MODEL = "deepseek-v4-1-flash-1017"
ASR_URL = "http://127.0.0.1:7899/v1/audio/transcriptions"
ASR_MODEL = "voxtral-mini-transcribe-3"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")


def _clean(s):
    t = str(s or "")
    t = re.sub(r"<[^>]+>", "", t)
    t = html.unescape(t)
    t = re.sub(r"\s+", " ", t).strip()
    return t


def parse_duration(value):
    if isinstance(value, (int, float)):
        return int(value)
    s = str(value or "").strip()
    if not s:
        return 0
    if re.fullmatch(r"\d+(?:\.\d+)?", s):
        return int(float(s))
    parts = s.split(":")
    try:
        nums = [int(x) for x in parts]
    except Exception:
        return 0
    total = 0
    for n in nums:
        total = total * 60 + n
    return total


def fmt_duration(sec):
    sec = int(sec or 0)
    return "%d:%02d" % (sec // 60, sec % 60) if sec < 3600 else "%d:%02d:%02d" % (
        sec // 3600, (sec % 3600) // 60, sec % 60)


def _new_session():
    import requests
    s = requests.Session()
    s.trust_env = False
    s.headers.update({"User-Agent": UA, "Referer": "https://www.bilibili.com/"})
    try:
        s.get("https://www.bilibili.com/", timeout=10)
    except Exception:
        pass
    return s


def search(keyword, limit=5, max_duration=720, timeout=15):
    """搜 B 站视频，返回候选；失败抛 RuntimeError（不返回编造结果）。"""
    kw = str(keyword or "").strip()
    if not kw:
        raise RuntimeError("搜索词为空")
    params = {"search_type": "video", "keyword": kw, "page": 1}
    data = None
    last_err = ""
    for attempt in range(2):
        try:
            s = _new_session()
            r = s.get("https://api.bilibili.com/x/web-interface/search/type",
                      params=params, timeout=timeout)
            d = r.json()
            if d.get("code") == 0:
                data = d
                break
            last_err = "code=%s %s" % (d.get("code"), d.get("message"))
        except Exception as e:
            last_err = "%s: %s" % (type(e).__name__, str(e)[:120])
        time.sleep(1.0)
    if data is None:
        raise RuntimeError("B站搜索失败: " + last_err)
    raw = ((data.get("data") or {}).get("result") or [])
    out = []
    overflow = []
    for x in raw:
        bvid = str(x.get("bvid") or "").strip()
        if not bvid:
            continue
        dur = parse_duration(x.get("duration"))
        item = {
            "bvid": bvid,
            "title": _clean(x.get("title")),
            "author": _clean(x.get("author")),
            "duration": dur,
            "duration_text": fmt_duration(dur),
            "play": x.get("play") if isinstance(x.get("play"), int) else None,
            "description": _clean(x.get("description"))[:500],
            "tag": _clean(x.get("tag"))[:200],
            "url": "https://www.bilibili.com/video/%s" % bvid,
        }
        if dur and dur > max_duration:
            overflow.append(item)
        else:
            out.append(item)
        if len(out) >= limit and len(overflow) >= limit:
            break
    if not out:
        out = overflow
    return out[:limit]


def _ffmpeg_cmd():
    w = shutil.which("ffmpeg")
    if w:
        return w
    for p in [r"C:\Users\nockq\AppData\Local\Microsoft\WinGet\Links\ffmpeg.EXE",
              r"C:\ffmpeg\bin\ffmpeg.exe"]:
        if os.path.exists(p):
            return p
    return "ffmpeg"


def _ffprobe_cmd():
    w = shutil.which("ffprobe")
    if w:
        return w
    for p in [r"C:\Users\nockq\AppData\Local\Microsoft\WinGet\Links\ffprobe.EXE",
              r"C:\ffmpeg\bin\ffprobe.exe"]:
        if os.path.exists(p):
            return p
    return "ffprobe"


def _ytdlp_cmd():
    # 用当前 Python 的模块方式，最稳：不依赖 PATH 里有没有 yt-dlp.exe（Electron 起的进程尤其）
    return [sys.executable, "-m", "yt_dlp"]


def _video_duration(path):
    try:
        r = subprocess.run([_ffprobe_cmd(), "-v", "error", "-show_entries",
                            "format=duration", "-of", "default=nw=1:nk=1", str(path)],
                           capture_output=True, text=True, timeout=30)
        return float((r.stdout or "").strip() or 0)
    except Exception:
        return 0.0


def _clip_text(text, limit=8000):
    t = str(text or "").strip()
    if len(t) <= limit:
        return t
    head = limit // 2
    tail = limit - head - 20
    return t[:head] + "\n……（中间部分略）……\n" + t[-tail:]


def _asr(wav_path, timeout=240):
    import requests
    s = requests.Session()
    s.trust_env = False
    with open(wav_path, "rb") as f:
        r = s.post(ASR_URL,
                   files={"file": (wav_path.name, f, "audio/wav")},
                   data={"model": ASR_MODEL, "language": "zh"},
                   timeout=timeout)
    r.raise_for_status()
    return str(r.json().get("text") or "").strip()


def _vision_frame(jpg_path, timeout=60):
    try:
        b64 = base64.b64encode(Path(jpg_path).read_bytes()).decode()
        body = {
            "model": VISION_MODEL,
            "max_tokens": 90,
            "temperature": 0.2,
            "messages": [
                {"role": "system", "content": "用一句中文客观描述画面里有什么，只讲事实，不评价、不扮演。"},
                {"role": "user", "content": [
                    {"type": "text", "text": "这一帧画面里是什么？"},
                    {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + b64}},
                ]},
            ],
        }
        req = urllib.request.Request(VISION_URL, data=json.dumps(body).encode("utf-8"),
                                     headers={"Content-Type": "application/json"}, method="POST")
        with OPENER.open(req, timeout=timeout) as f:
            d = json.loads(f.read().decode("utf-8", "replace"))
        return str(d["choices"][0]["message"].get("content") or "").strip()
    except Exception:
        return ""


def watch(bvid, timeout_download=180, max_duration=900):
    """下载一个 B 站视频并提取内容（ASR 转写 + 3 帧视觉描述）。

    返回 {ok, bvid, url, title, uploader, duration, description, tags,
          transcript, frames, error}；失败时 ok=False 且 error 写明原因。
    """
    bvid = str(bvid or "").strip()
    if not bvid:
        return {"ok": False, "error": "bvid 为空"}
    url = "https://www.bilibili.com/video/%s" % bvid
    tmp = Path(tempfile.mkdtemp(prefix="bili_watch_"))
    result = {"ok": False, "bvid": bvid, "url": url, "title": "", "uploader": "",
              "duration": 0, "description": "", "tags": [], "transcript": "",
              "frames": [], "error": ""}
    try:
        yt = _ytdlp_cmd()
        info_path = tmp / "info.json"
        try:
            r = subprocess.run(yt + ["--dump-single-json", "--skip-download", "--no-warnings",
                                     "--no-playlist", "--socket-timeout", "20", url],
                               capture_output=True, text=True, timeout=45,
                               encoding="utf-8", errors="replace")
            if r.returncode == 0 and (r.stdout or "").strip().startswith("{"):
                info = json.loads(r.stdout)
                result["title"] = str(info.get("title") or "").strip()
                result["uploader"] = str(info.get("uploader") or "").strip()
                result["duration"] = int(float(info.get("duration") or 0))
                result["description"] = str(info.get("description") or "").strip()
                result["tags"] = [str(x) for x in (info.get("tags") or [])][:12]
        except Exception:
            pass

        selectors = [
            "bv*[vcodec^=avc1][height<=900]+ba[ext=m4a]/b[height<=900]/b",
            "bv*[height<=900]+ba/b[height<=900]/b",
            "b",
        ]
        dl_ok = False
        dl_err = ""
        for sel in selectors:
            try:
                r = subprocess.run(
                    yt + ["-f", sel, "--merge-output-format", "mp4", "--no-playlist",
                          "--no-warnings", "--socket-timeout", "20", "--retries", "2",
                          "-o", str(tmp / "v.%(ext)s"), url],
                    capture_output=True, text=True, timeout=timeout_download,
                    encoding="utf-8", errors="replace")
                if r.returncode == 0 and list(tmp.glob("v.*")):
                    dl_ok = True
                    break
                dl_err = (r.stderr or r.stdout or "")[-200:]
            except Exception as e:
                dl_err = "%s: %s" % (type(e).__name__, str(e)[:120])
        if not dl_ok:
            result["error"] = "下载失败: " + dl_err
            return result
        video = max((p for p in tmp.glob("v.*") if p.is_file()), key=lambda p: p.stat().st_size)
        dur = _video_duration(video)
        if dur:
            result["duration"] = int(round(dur))
        if not result["title"]:
            result["title"] = bvid

        # 1) 音频 -> ASR
        wav = tmp / "audio.wav"
        try:
            subprocess.run([_ffmpeg_cmd(), "-y", "-loglevel", "error", "-i", str(video),
                            "-vn", "-ar", "16000", "-ac", "1", "-t", "1200", str(wav)],
                           capture_output=True, timeout=120)
            if wav.exists() and wav.stat().st_size > 1000:
                try:
                    result["transcript"] = _clip_text(_asr(wav), 8000)
                except Exception as e:
                    result["asr_error"] = "%s: %s" % (type(e).__name__, str(e)[:120])
        except Exception as e:
            result["asr_error"] = "%s: %s" % (type(e).__name__, str(e)[:120])

        # 2) 抽 3 帧 -> 视觉描述
        if dur > 0:
            for i, frac in enumerate((0.2, 0.5, 0.8), 1):
                at = round(dur * frac, 2)
                jpg = tmp / ("frame%d.jpg" % i)
                try:
                    subprocess.run([_ffmpeg_cmd(), "-y", "-loglevel", "error",
                                    "-ss", str(at), "-i", str(video), "-frames:v", "1",
                                    "-vf", "scale=512:-1", str(jpg)],
                                   capture_output=True, timeout=45)
                    if jpg.exists() and jpg.stat().st_size > 1000:
                        desc = _vision_frame(jpg)
                        if desc:
                            result["frames"].append({"at": at, "desc": desc})
                except Exception:
                    pass

        result["ok"] = True
        return result
    except Exception as e:
        result["error"] = "%s: %s" % (type(e).__name__, str(e)[:160])
        return result
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ══════════════════════════════════════════════════════════════════════
# 2026-12-16：按分钟「认真看完」——他主动发来的视频走这条。
# 与 watch() 的差别：不是抽 3 帧看个大概，而是每 CHUNK 秒切一段音频逐段转写 +
# 每段抽 1 帧，拼成带时间轴的章节；她能引用「第 3 分钟那句」。
# ══════════════════════════════════════════════════════════════════════
CHUNK_SEC = 60
CHAPTERS_DIR = Path(r"D:\xunlian\wt_home\state\watch")


def _asr_verbose(wav_path, timeout=300):
    """带时间码的转写；拿不到 segments 就退回纯文本。"""
    import requests
    s = requests.Session()
    s.trust_env = False
    with open(wav_path, "rb") as f:
        r = s.post(ASR_URL,
                   files={"file": (wav_path.name, f, "audio/wav")},
                   data={"model": ASR_MODEL, "language": "zh", "response_format": "verbose_json"},
                   timeout=timeout)
    r.raise_for_status()
    d = r.json()
    return str(d.get("text") or "").strip(), list(d.get("segments") or [])


def _fetch_info(url):
    """标题/UP主/时长/简介/分P 章节（有 chapters 就用它切段更准）。"""
    info = {}
    try:
        r = subprocess.run(_ytdlp_cmd() + ["--dump-single-json", "--skip-download", "--no-warnings",
                                          "--no-playlist", "--socket-timeout", "20", url],
                           capture_output=True, text=True, timeout=60,
                           encoding="utf-8", errors="replace")
        if r.returncode == 0 and (r.stdout or "").strip().startswith("{"):
            info = json.loads(r.stdout)
    except Exception:
        info = {}
    return info


def _download(url, tmp, timeout=600):
    selectors = [
        "bv*[vcodec^=avc1][height<=720]+ba[ext=m4a]/b[height<=720]/b",
        "bv*[height<=900]+ba/b[height<=900]/b",
        "b",
    ]
    err = ""
    for sel in selectors:
        try:
            r = subprocess.run(
                _ytdlp_cmd() + ["-f", sel, "--merge-output-format", "mp4", "--no-playlist",
                                "--no-warnings", "--socket-timeout", "20", "--retries", "2",
                                "-o", str(tmp / "v.%(ext)s"), url],
                capture_output=True, text=True, timeout=timeout,
                encoding="utf-8", errors="replace")
            files = [p for p in tmp.glob("v.*") if p.is_file()]
            if r.returncode == 0 and files:
                return max(files, key=lambda p: p.stat().st_size), ""
            err = (r.stderr or r.stdout or "")[-200:]
        except Exception as e:
            err = "%s: %s" % (type(e).__name__, str(e)[:120])
    return None, err


def _chunk_plan(duration, limit_sec, chunk=CHUNK_SEC):
    """-> [(idx, start, end)]，按 chunk 秒切；limit_sec 之后的不要。"""
    plan = []
    started = 0
    idx = 0
    while started < min(duration, limit_sec):
        end = min(started + chunk, duration, limit_sec)
        if end - started < 3:
            break
        idx += 1
        plan.append((idx, started, end))
        started = end
    return plan


def _mmss(sec):
    s = int(max(0, sec))
    return "%d:%02d" % (s // 60, s % 60)


def watch_full(bvid, limit_min=30, max_duration_sec=1800, progress=None):
    """按分钟看完一个视频，产出带时间轴的章节。

    返回 {ok, bvid, url, title, uploader, duration, watched_sec, truncated,
          chapters:[{idx,start,end,start_text,transcript,frame,desc}],
          transcript_full, description, tags, error}
    truncated=True 表示只看了 watched_sec（原片更长）。
    """
    bvid = str(bvid or "").strip()
    if not bvid:
        return {"ok": False, "error": "bvid 为空"}
    url = "https://www.bilibili.com/video/%s" % bvid
    limit_sec = max(60, int(limit_min) * 60)
    result = {"ok": False, "bvid": bvid, "url": url, "title": "", "uploader": "",
              "duration": 0, "watched_sec": 0, "truncated": False, "chapters": [],
              "transcript_full": "", "description": "", "tags": [], "error": ""}
    tmp = Path(tempfile.mkdtemp(prefix="bili_full_"))
    try:
        info = _fetch_info(url)
        if info:
            result["title"] = str(info.get("title") or "").strip()
            result["uploader"] = str(info.get("uploader") or "").strip()
            result["duration"] = int(float(info.get("duration") or 0))
            result["description"] = str(info.get("description") or "").strip()
            result["tags"] = [str(x) for x in (info.get("tags") or [])][:12]

        video, err = _download(url, tmp)
        if video is None:
            result["error"] = "下载失败: " + err
            return result
        dur = _video_duration(video)
        if dur:
            result["duration"] = int(round(dur))
        dur_i = int(result["duration"] or 0)
        if not dur_i:
            result["error"] = "拿不到时长"
            return result
        if not result["title"]:
            result["title"] = bvid

        plan = _chunk_plan(dur_i, limit_sec)
        result["truncated"] = dur_i > int(plan[-1][2]) if plan else False
        parts = []
        for idx, start, end in plan:
            seg_wav = tmp / ("seg%02d.wav" % idx)
            try:
                subprocess.run([_ffmpeg_cmd(), "-y", "-loglevel", "error",
                                "-ss", str(start), "-t", str(end - start), "-i", str(video),
                                "-vn", "-ar", "16000", "-ac", "1", str(seg_wav)],
                               capture_output=True, timeout=120)
            except Exception:
                continue
            text = ""
            if seg_wav.exists() and seg_wav.stat().st_size > 1500:
                try:
                    text, _segs = _asr_verbose(seg_wav)
                except Exception as e:
                    text = ""
                    result.setdefault("asr_errors", []).append("第%d段 %s" % (idx, type(e).__name__))
            desc = ""
            jpg = tmp / ("f%02d.jpg" % idx)
            try:
                at = start + (end - start) / 2.0
                subprocess.run([_ffmpeg_cmd(), "-y", "-loglevel", "error",
                                "-ss", str(at), "-i", str(video), "-frames:v", "1",
                                "-vf", "scale=512:-1", str(jpg)],
                               capture_output=True, timeout=45)
                if jpg.exists() and jpg.stat().st_size > 1000:
                    desc = _vision_frame(jpg)
            except Exception:
                desc = ""
            chapter = {"idx": idx, "start": start, "end": end,
                       "start_text": _mmss(start), "transcript": text.strip(), "desc": desc}
            result["chapters"].append(chapter)
            parts.append(text.strip())
            if progress:
                try:
                    progress(idx, len(plan), chapter)
                except Exception:
                    pass
        result["watched_sec"] = int(plan[-1][2]) if plan else 0
        result["transcript_full"] = "\n".join(p for p in parts if p)
        result["ok"] = bool(result["chapters"])
        if not result["ok"]:
            result["error"] = result.get("error") or "没拿到任何章节"
        return result
    except Exception as e:
        result["error"] = "%s: %s" % (type(e).__name__, str(e)[:160])
        return result
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def save_chapters(result):
    """把看完的结果落盘，返回路径（她事后可以回查）。"""
    try:
        CHAPTERS_DIR.mkdir(parents=True, exist_ok=True)
        p = CHAPTERS_DIR / ("%s.json" % result.get("bvid", "unknown"))
        out = dict(result)
        # 2026-12-16：记下「什么时候看的」，重启后能从盘上恢复「我确实看过」。
        out["saved_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        p.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
        return str(p)
    except Exception:
        return ""


def render_chapters(result, max_chars=9000):
    """把章节渲染成她读的文本：带时间码，超出预算按段截断不丢结构。"""
    lines = []
    head = "《%s》 UP主：%s 时长：%s" % (
        str(result.get("title") or "")[:80],
        str(result.get("uploader") or "")[:40],
        _mmss(int(result.get("duration") or 0)))
    if result.get("truncated"):
        head += "（只看到第 %s，原片更长）" % _mmss(int(result.get("watched_sec") or 0))
    lines.append(head)
    if result.get("description"):
        lines.append("简介：%s" % str(result["description"])[:300])
    total = len(head)
    for ch in result.get("chapters") or []:
        block = "\n[%s-%s] %s" % (ch.get("start_text"), _mmss(ch.get("end", 0)),
                                  (ch.get("transcript") or "（这段没有人声）"))
        if ch.get("desc"):
            block += "\n    画面：%s" % ch["desc"]
        if total + len(block) > max_chars:
            lines.append("\n……（后面的段落因为长度限制没放进来）")
            break
        lines.append(block)
        total += len(block)
    return "\n".join(lines)


if __name__ == "__main__":
    # 命令行测试入口
    if len(sys.argv) < 3:
        print("usage: _bili_watch.py search <kw> | watch <bvid>", file=sys.stderr)
        sys.exit(2)
    cmd, arg = sys.argv[1], sys.argv[2]
    if cmd == "search":
        print(json.dumps(search(arg), ensure_ascii=False, indent=2))
    elif cmd == "watch":
        print(json.dumps(watch(arg), ensure_ascii=False, indent=2))
    else:
        print("unknown cmd", file=sys.stderr)
        sys.exit(2)
