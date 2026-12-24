# -*- coding: utf-8 -*-
import json, os, re, shutil, subprocess, time
from datetime import datetime
from pathlib import Path
import psutil

DSH = Path(r"D:\xunlian\dsh_home\state")
WT = Path(r"D:\xunlian\wt_home\state")
TTS = WT / "tts"
BACKUPS = Path(r"D:\xunlian")
ts = datetime.now().strftime("%Y%m%d-%H%M%S")
bak = BACKUPS / ("_backup_before_factory_reset_" + ts)
bak.mkdir(parents=True)

# 1) stop brain by port 8813 (never by command-line match)
out = subprocess.run(["netstat", "-ano"], capture_output=True, text=True, errors="replace").stdout
pids = sorted({int(m.group(1)) for line in out.splitlines()
               if ":8813" in line and "LISTENING" in line
               for m in [re.search(r"\s(\d+)\s*$", line)] if m})
for pid in pids:
    try:
        p = psutil.Process(pid)
        for ch in p.children(recursive=True):
            try: ch.kill()
            except Exception: pass
        p.kill()
    except Exception as e:
        print("kill_err", pid, e)
for _ in range(40):
    time.sleep(0.2)
    out = subprocess.run(["netstat", "-ano"], capture_output=True, text=True, errors="replace").stdout
    if not any(":8813" in line and "LISTENING" in line for line in out.splitlines()):
        break
print("stopped_brain", pids)

# 2) move files to backup
moved = []
dsh_files = ["lead.json", "lead-memory.json", "lead-reasoning.jsonl", "_reflect_debug.jsonl",
             "_leak_events.jsonl", "_strategy_debug.jsonl", "_prestep_debug.jsonl",
             "_leakguard_debug.jsonl", "_appraise_error.jsonl"]
(dsh_home := DSH).mkdir(exist_ok=True)
(dsh_state_bak := bak / "dsh_state").mkdir(exist_ok=True)
for name in dsh_files:
    src = DSH / name
    if src.exists():
        shutil.move(str(src), str(dsh_state_bak / name))
        moved.append("dsh: " + name)
(wt_state_bak := bak / "wt_state").mkdir(exist_ok=True)
for name in ["wt_live.jsonl", "_brain.log"]:
    src = WT / name
    if src.exists():
        shutil.move(str(src), str(wt_state_bak / name))
        moved.append("wt: " + name)
(tts_bak := bak / "wt_tts").mkdir(exist_ok=True)
n_tts = 0
if TTS.exists():
    for f in sorted(TTS.iterdir()):
        if f.is_file():
            shutil.move(str(f), str(tts_bak / f.name))
            n_tts += 1
if n_tts:
    moved.append("wt_tts: %d files" % n_tts)

# 3) write factory default state
default_state = {
    "goals": {"his_attention": 0.6, "self_respect": 0.5, "comfort": 0.4, "history": []},
    "p": {
        "silent":  {"his_attention": -0.2, "self_respect": 0.0,  "comfort": 0.6},
        "think":   {"his_attention": 0.1,  "self_respect": 0.7,  "comfort": 0.2},
        "send":    {"his_attention": 1.0,  "self_respect": 0.3,  "comfort": -0.2},
        "retreat": {"his_attention": -0.4, "self_respect": -0.1, "comfort": 0.5},
        "history": [],
    },
    "vad": {"v": 0.0, "a": 0.0},
    "meta": {},
}
(DSH / "lead.json").write_text(json.dumps(default_state, ensure_ascii=False, indent=2), encoding="utf-8")
(DSH / "lead-memory.json").write_text("[]", encoding="utf-8")
(bak / "README.txt").write_text(
    "factory reset backup %s\nmoved items: %d\n%s\n" % (ts, len(moved), "\n".join(moved)),
    encoding="utf-8")

# 4) restart brain with current flags (state-gated look + vision, no TTS)
log = open(WT / "_brain.log", "ab")
NO_WIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
NEW_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
p = subprocess.Popen([r"D:\PYTHON\python.exe", "-I", "-X", "utf8", r"D:\xunlian\wt_home\_brain.py",
                      "--interval-min", "8", "--interval-max", "20", "--reflect-every", "2",
                      "--look", "--no-tts"],
                     cwd=r"D:\xunlian\wt_home", stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                     creationflags=NO_WIN | NEW_GROUP)
for _ in range(40):
    time.sleep(0.25)
    out = subprocess.run(["netstat", "-ano"], capture_output=True, text=True, errors="replace").stdout
    if any(":8813" in line and "LISTENING" in line for line in out.splitlines()):
        break
print(json.dumps({"backup": str(bak), "moved": moved, "new_brain_pid": p.pid}, ensure_ascii=False, indent=2))
