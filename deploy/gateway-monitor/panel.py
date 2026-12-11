#!/usr/bin/env python3
"""Loopback-only notification panel, authenticated by the existing gateway."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import json
import os
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request

import monitor
import policy

BASE = "/holmes/"
PUBLIC_ORIGIN = os.environ.get("PANEL_PUBLIC_ORIGIN", "https://39.96.30.100")
GATEWAY = os.environ.get("PANEL_GATEWAY_URL", "http://127.0.0.1:3000")
ASSETS = Path(__file__).with_name("panel-static")


def authorize(headers):
    uid = headers.get("X-Gateway-User", "")
    if not uid.isdigit() or not headers.get("Cookie"):
        return False
    forwarded = {name: headers[name] for name in ("Cookie", "Authorization", "X-Gateway-User", "X-Real-IP", "X-Forwarded-For") if headers.get(name)}
    forwarded.update({"Host": urllib.parse.urlsplit(PUBLIC_ORIGIN).netloc, "X-Forwarded-Proto": "https"})
    # This read-only route requires both AdminAuth and ChannelAdminAccessRequired.
    # Validate every request; do not cache a revoked session or trust client roles.
    request = urllib.request.Request(GATEWAY + "/api/channel/models", headers=forwarded)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            result = json.load(response)
        return isinstance(result, dict) and result.get("success") is True
    except (urllib.error.URLError, ValueError, TimeoutError):
        return False


def snapshot(db):
    now = time.time()
    types = [dict(row) for row in db.execute("""
        SELECT t.*, COALESCE(s.total,0) AS total, COALESCE(s.recent,0) AS recent,
            COALESCE(s.pending,0) AS pending
        FROM notification_types t JOIN (
            SELECT type_key,
              SUM(CASE WHEN event_key LIKE 'usage-group:%' AND event_key NOT LIKE '%:0' THEN 0 ELSE count END) AS total,
              SUM(CASE WHEN created>=? AND (event_key NOT LIKE 'usage-group:%' OR event_key LIKE '%:0' OR event_key IS NULL) THEN count ELSE 0 END) AS recent,
              SUM(CASE WHEN delivered IS NULL AND suppressed IS NULL THEN 1 ELSE 0 END) AS pending
            FROM alerts WHERE category='usage_error' GROUP BY type_key
        ) s ON s.type_key=t.key ORDER BY t.last_seen DESC
    """, (now - 86400,))]
    for item in types:
        item["enabled"] = bool(item["enabled"])
        item["title"] = monitor.websearch_display_text(monitor.redact(item["title"]))
    meta = dict(db.execute("SELECT key,value FROM meta WHERE key IN ('last_collect','last_delivery','last_delivery_error','usage_source_status','notification_revision')"))
    recent = [dict(r) for r in db.execute("SELECT id,created,actor FROM notification_audit ORDER BY id DESC LIMIT 5")]
    return {"types": types, "settings": policy.settings(db), "revision": int(meta.get("notification_revision", 0)),
            "status": meta, "now": now, "audit": recent, "retention_days": 14,
            "feishu_configured": bool(os.environ.get("FEISHU_WEBHOOK")),
            "analysis_enabled": os.environ.get("ANALYSIS_ENABLED", "false").lower() == "true"}


class Handler(BaseHTTPRequestHandler):
    server_version = "HolmesPanel"

    def log_message(self, *_args):
        pass

    def respond(self, status, data, content_type="application/json; charset=utf-8"):
        if not isinstance(data, bytes):
            data = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path
        assets = {BASE: ("index.html", "text/html; charset=utf-8"), BASE + "app.js": ("app.js", "text/javascript; charset=utf-8"), BASE + "style.css": ("style.css", "text/css; charset=utf-8")}
        if path in assets:
            filename, content_type = assets[path]
            return self.respond(200, (ASSETS / filename).read_bytes(), content_type)
        if path not in (BASE + "api/state", BASE + "api/incidents"):
            return self.respond(404, {"error": "页面不存在"})
        if not authorize(self.headers):
            return self.respond(403, {"error": "请先登录网关管理员账号，并完成资源管理入口验证，再返回此页刷新。"})
        db = monitor.connect()
        try:
            if path.endswith("/state"):
                return self.respond(200, snapshot(db))
            key = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("key", [""])[0]
            rows = [dict(r) for r in db.execute("""SELECT id,message,created,last_seen,count,delivered,suppressed,attempts,next_attempt,analysis
                FROM alerts WHERE type_key=? AND category='usage_error' ORDER BY id DESC LIMIT 30""", (key,))]
            for row in rows:
                row["message"] = monitor.websearch_display_text(monitor.redact(row["message"]))
                row["analysis"] = monitor.websearch_display_text(monitor.redact(row["analysis"] or ""))
            return self.respond(200, {"incidents": rows})
        finally:
            db.close()

    def do_POST(self):
        if self.path != BASE + "api/settings":
            return self.respond(404, {"error": "页面不存在"})
        if self.headers.get("Origin") != PUBLIC_ORIGIN or self.headers.get("X-Holmes-Request") != "1" or self.headers.get("Content-Type", "").split(";")[0] != "application/json":
            return self.respond(403, {"error": "请求来源验证失败，请重新打开面板"})
        if not authorize(self.headers):
            return self.respond(403, {"error": "管理员身份或资源管理验证已过期，请重新登录验证"})
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 1024 * 1024:
                raise ValueError("配置内容过大或为空")
            payload = json.loads(self.rfile.read(size))
            with policy.delivery_lock(monitor.STATE, blocking=False):
                db = monitor.connect()
                try:
                    revision = policy.save(db, payload, self.headers["X-Gateway-User"])
                finally:
                    db.close()
            return self.respond(200, {"success": True, "revision": revision})
        except (BlockingIOError, sqlite3.OperationalError):
            return self.respond(409, {"error": "有推送或采集任务正在处理，请稍后再次保存"})
        except policy.Conflict as exc:
            return self.respond(409, {"error": str(exc)})
        except (ValueError, TypeError) as exc:
            return self.respond(400, {"error": str(exc)})


if __name__ == "__main__":
    monitor.connect().close()
    server = ThreadingHTTPServer(("127.0.0.1", int(os.environ.get("PANEL_PORT", "5071"))), Handler)
    server.daemon_threads = True
    server.serve_forever()
