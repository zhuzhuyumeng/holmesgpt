import sys
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import psycopg
import redis


def check(role: str) -> str:
    if role == "orders":
        with psycopg.connect(host="db", user="postgres", connect_timeout=2) as conn:
            return f"PostgreSQL SELECT 1 = {conn.execute('SELECT 1').fetchone()[0]}"
    if role == "inventory":
        with redis.Redis(host="cache", socket_connect_timeout=1, socket_timeout=1,
                         retry=redis.retry.Retry(redis.backoff.NoBackoff(), 0)) as client:
            if not client.ping():
                raise RuntimeError("Redis PING failed")
        return "Redis PONG"
    failures = []
    for service in ("orders", "inventory"):
        try:
            with urllib.request.urlopen(f"http://{service}:8080/", timeout=3):
                pass
        except OSError:
            failures.append(service)
    if failures:
        raise RuntimeError(", ".join(failures))
    return "upstreams healthy"


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        role = sys.argv[1]
        try:
            detail = check(role)
            status = 200
        except Exception as exc:
            dependency = {"orders": "PostgreSQL", "inventory": "Redis"}.get(role)
            detail = f"{dependency} {type(exc).__name__}" if dependency else str(exc)
            status = 502 if role == "gateway" else 503
        self.send_response(status)
        self.end_headers()
        self.wfile.write(f"{role}: {detail}".encode())


if __name__ == "__main__":
    ThreadingHTTPServer(("", 8080), Handler).serve_forever()
