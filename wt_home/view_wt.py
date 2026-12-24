# -*- coding: utf-8 -*-
"""看她陪玩战雷时说了什么 —— http://127.0.0.1:8812"""
import io, json, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

SAY = Path(r"D:\xunlian\wt_home\state\wt_say.jsonl")
PORT = 8812


def recent(n=40):
    try:
        lines = SAY.read_text(encoding="utf-8", errors="replace").splitlines()[-n:]
    except Exception:
        return []
    out = []
    for ln in lines:
        try:
            out.append(json.loads(ln))
        except Exception:
            pass
    return out


def render():
    recs = list(reversed(recent(40)))
    rows = []
    for r in recs:
        seen = (r.get("seen") or "").strip()
        say = (r.get("say") or "").strip() or "（这一轮她没说话）"
        rows.append(
            '<div class="card"><div class="t">%s <span class="dt">%.1fs</span></div>'
            '<div class="seen">%s</div><div class="say">%s</div></div>'
            % (r.get("t", ""), float(r.get("dt") or 0), seen, say)
        )
    body = "".join(rows) or '<div class="card">还没有记录。</div>'
    return """<!doctype html><html><head><meta charset="utf-8">
<meta http-equiv="refresh" content="5">
<title>她陪着打战雷</title>
<style>
body{background:#12151c;color:#e6e6e6;font-family:system-ui,"Microsoft YaHei",sans-serif;margin:0;padding:18px}
h2{font-size:18px;font-weight:600;margin:0 0 14px;color:#9fd0ff}
.card{background:#1b2029;border-radius:8px;padding:12px 14px;margin-bottom:10px}
.t{font-size:12px;color:#7d8794;margin-bottom:6px}
.dt{color:#566}
.seen{font-size:12px;color:#8a97a6;margin-bottom:8px;line-height:1.5}
.say{font-size:17px;line-height:1.6;color:#fff}
</style></head><body><h2>她陪着打战雷 · 最近 %d 条</h2>%s</body></html>""" % (len(recs), body)


class H(BaseHTTPRequestHandler):
    def do_GET(self):
        html = render().encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(html)))
        self.end_headers()
        self.wfile.write(html)

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    print("viewer: http://127.0.0.1:%d" % PORT, flush=True)
    HTTPServer(("127.0.0.1", PORT), H).serve_forever()
