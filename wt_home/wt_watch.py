# -*- coding: utf-8 -*-
"""陪他玩战雷 —— 她只看画面，自己决定说什么。

设计（2026-12-15）：
  · 不读游戏任何数据（不看 8111、不读遥测、不碰 BattlEye）
  · 只有一样输入：他屏幕的截图（他玩战雷，所以画面就是战雷）
  · 她用自己的口吻随口说一句（有 DSH 层 + 她的状态 + 记忆）
  · 记忆和状态复用 DSH_HOME=D:\\xunlian\\dsh_home（跟 MC 那套同一份）
  · 输出写 state\\wt_say.jsonl，并可选 TTS

用法：
  python -I wt_watch.py                 # 一直看，默认 25 秒一帧
  python -I wt_watch.py --interval 15   # 更密
  python -I wt_watch.py --one           # 只跑一帧（测）
  python -I wt_watch.py --no-vision     # 不发图（只当纯文本闲聊，测链路）
  python -I wt_watch.py --model deepseek-v4-1-flash-1017
"""
import argparse, base64, io, json, os, subprocess, sys, time, urllib.request
from datetime import datetime
from pathlib import Path

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

HOME = Path(r"D:\xunlian\wt_home")
STATE = HOME / "state"
STATE.mkdir(parents=True, exist_ok=True)
SAY = STATE / "wt_say.jsonl"
SHOT = STATE / "_last_shot.jpg"
DSH_HOME = Path(r"D:\xunlian\dsh_home")
VISION_URL = "http://127.0.0.1:7899/v1/chat/completions"
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

SYSTEM = "你是一个 AI 陪伴助手。说中文。"
USER_HINT = "（他在打游戏，你就坐在旁边看着他的屏幕。不用分析画面，随口说一句你此刻想说的，一两句话）"


def grab_screen(path: Path = SHOT, quality: int = 60, max_w: int = 1280) -> bool:
    """截他当前屏幕，缩到 max_w 宽存成 jpg（压小才发得快）。用 PIL，不经 PowerShell。"""
    try:
        from PIL import ImageGrab
        img = ImageGrab.grab(all_screens=True)
        if img.width > max_w:
            h = int(img.height * max_w / img.width)
            img = img.resize((max_w, h))
        img.convert("RGB").save(path, "JPEG", quality=quality)
        return path.exists() and path.stat().st_size > 5000
    except Exception as e:
        print("grab err", type(e).__name__, str(e)[:160], flush=True)
        return False


def dsh_ask(prompt: str, timeout: float = 300) -> str:
    """走 DSH（跟 MC 同一套状态/记忆/口吻），拿到她这一句。"""
    args = ["node", r"C:\Users\nockq\AppData\Roaming\npm\node_modules\@deepseek-ai\dsh\lib\bin.js",
            "--profile", "headless"]
    for p in ["patches/01-q4abl-no-goal.yml", "patches/02-system-prompt.yml",
              "patches/03-no-imposed-identity.yml"]:
        args += ["--patch", str(DSH_HOME / p)]
    args += ["--json", prompt]
    env = {"DSH_HOME": str(DSH_HOME), "Q4ABL_API_KEY": "local",
           "PATH": r"C:\Program Files\nodejs;C:\Windows\System32;C:\Windows",
           "SystemRoot": r"C:\Windows", "PYTHONIOENCODING": "utf-8",
           "COMPANION_NO_TOOLS": "1"}
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                           encoding="utf-8", errors="replace", env=env,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        return ""
    txt = ""
    for line in (r.stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            d = json.loads(line)
        except Exception:
            continue
        if d.get("type") == "text":
            txt += d.get("text", "")
    return txt.strip()


def vision_describe(img: Path, model: str, timeout: float = 180) -> str:
    """让视觉模型看图，只给一句客观的“屏幕上是什么”，再交给她。"""
    b64 = base64.b64encode(img.read_bytes()).decode()
    body = {"model": model, "max_tokens": 160, "temperature": 0.2,
            "messages": [
                {"role": "system", "content": "你是一个看画面的人。用一句中文客观描述屏幕上发生了什么，只描述事实，不要评价，不要扮演任何角色。"},
                {"role": "user", "content": [
                    {"type": "text", "text": "这个屏幕画面上现在是什么情况？"},
                    {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + b64}}]}]}
    req = urllib.request.Request(VISION_URL, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with OPENER.open(req, timeout=timeout) as f:
            d = json.loads(f.read().decode())
        return str(d["choices"][0]["message"].get("content") or "").strip()
    except Exception as e:
        print("vision err", type(e).__name__, str(e)[:160], flush=True)
        return ""


def log(rec: dict):
    with open(SAY, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def one_round(model: str, no_vision: bool, show: bool = True):
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    seen = ""
    if not no_vision:
        if not grab_screen():
            print("截图失败，跳过这一轮", flush=True)
            return
        seen = vision_describe(SHOT, model)
        if show:
            print("  [画面] " + (seen or "（没看到）")[:200], flush=True)
    prompt = "（你在旁边看他打游戏，现在是 %s。）" % now
    if seen:
        prompt += "\n他屏幕上：%s" % seen
    prompt += "\n" + USER_HINT
    t0 = time.time()
    ans = dsh_ask(prompt)
    dt = round(time.time() - t0, 1)
    rec = {"t": datetime.now().isoformat(timespec="seconds"), "seen": seen,
           "say": ans, "dt": dt, "model": model}
    log(rec)
    if show:
        print("=== %s (%.1fs) ===" % (rec["t"], dt), flush=True)
        print(ans or "（这一轮她没说话）", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--interval", type=float, default=25.0)
    ap.add_argument("--one", action="store_true")
    ap.add_argument("--no-vision", action="store_true")
    ap.add_argument("--model", default="deepseek-v4-1-flash-1017")
    a = ap.parse_args()
    if a.one:
        one_round(a.model, a.no_vision)
        return
    print("陪玩中：每 %.0fs 看一眼他的屏幕（Ctrl+C 停）" % a.interval, flush=True)
    while True:
        try:
            one_round(a.model, a.no_vision)
        except KeyboardInterrupt:
            print("停了", flush=True)
            return
        except Exception as e:
            print("round err", type(e).__name__, str(e)[:200], flush=True)
        time.sleep(max(5.0, a.interval))


if __name__ == "__main__":
    main()
