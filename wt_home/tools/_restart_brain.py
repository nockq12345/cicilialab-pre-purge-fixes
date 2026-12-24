# -*- coding: utf-8 -*-
import os, re, subprocess, time, psutil

HOME = r"D:\xunlian\wt_home"
PY = r"D:\PYTHON\python.exe"

def listeners_8813():
    out = subprocess.run(["netstat", "-ano"], capture_output=True, text=True, errors="replace").stdout
    pids = []
    for line in out.splitlines():
        if ":8813" in line and "LISTENING" in line:
            m = re.search(r"\s(\d+)\s*$", line)
            if m:
                pids.append(int(m.group(1)))
    return sorted(set(pids))

old = listeners_8813()
print("old_pids", old)
for pid in old:
    try:
        p = psutil.Process(pid)
        for ch in p.children(recursive=True):
            try: ch.kill()
            except Exception: pass
        p.kill()
    except Exception as e:
        print("kill_err", pid, e)
for _ in range(30):
    time.sleep(0.2)
    if not listeners_8813():
        break
log = open(os.path.join(HOME, "state", "_brain.log"), "ab")
NO_WIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
NEW_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
args = [PY, "-I", "-X", "utf8", os.path.join(HOME, "_brain.py"),
        "--interval-min", "8", "--interval-max", "20", "--reflect-every", "2",
        "--look", "--no-tts"]
p = subprocess.Popen(args, cwd=HOME, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                     creationflags=NO_WIN | NEW_GROUP)
print("new_pid", p.pid)
for _ in range(40):
    time.sleep(0.25)
    if listeners_8813():
        print("listening_8813", listeners_8813())
        break
else:
    print("not_listening")
