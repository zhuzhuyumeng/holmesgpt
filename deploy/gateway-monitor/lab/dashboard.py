import html
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import monitor
import policy

snapshot = {}


class Dashboard(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        data = snapshot
        if not data:
            self.send_error(503)
            return
        self.send_response(200)
        if self.path == "/status":
            self.send_header("Content-Type", "application/json")
            body = json.dumps(data)
        else:
            self.send_header("Content-Type", "text/html; charset=utf-8")
            body = """<!doctype html><meta charset=utf-8><meta http-equiv=refresh content=3>
            <title>集群故障演练</title><style>body{max-width:850px;margin:5vh auto;
            font:16px system-ui;background:#101928;color:#edf4ff;padding:20px}
            article,pre{padding:16px;background:#1b293d;border-radius:10px;white-space:pre-wrap}
            article{margin:10px 0;border-left:5px solid #52dfb1}.error{border-color:#ff786e}
            small{color:#adc1dc}</style><h1>集群故障演练</h1>
            <p>Gateway → Orders → PostgreSQL　·　Gateway → Inventory → Redis</p>"""
            body += f"<small>最后采集 {data['utc']} UTC · 每 3 秒刷新</small>"
            for name, row in data["nodes"].items():
                body += (f"<article class='{row['last_status']}'><b>{name}</b>　"
                         f"{row['last_status']}　{html.escape(row['last_detail'])}</article>")
            body += "<h2>最近告警 · 含历史记录</h2>"
            for alert in data["alerts"]:
                body += f"<pre>{alert['stamp']} UTC × {alert['count']}\n{html.escape(alert['message'])}</pre>"
        self.end_headers()
        self.wfile.write(body.encode())


if __name__ == "__main__":
    monitor.STATE = Path("/state")
    db = monitor.connect()
    for name in ("gateway", "orders", "inventory"):
        if not db.execute("SELECT 1 FROM monitor_targets WHERE name=?", (name,)).fetchone():
            policy.save_target(db, dict(name=name, host_label=name, target_type="http_probe",
                                        config={"url": f"http://{name}:8080/", "timeout_seconds": 8},
                                        auto_notify=False), "lab")
    server = ThreadingHTTPServer(("", 8080), Dashboard)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    while True:
        with db:
            monitor.collect_remote_targets(db)
        snapshot = {
            "utc": time.strftime("%F %T", time.gmtime()),
            "nodes": {r["name"]: dict(r) for r in db.execute(
                "SELECT name,last_status,last_detail FROM monitor_targets ORDER BY id")},
            "alerts": [dict(r) for r in db.execute(
                "SELECT datetime(last_seen,'unixepoch') stamp,count,message FROM alerts ORDER BY last_seen DESC LIMIT 8")],
        }
        time.sleep(3)
