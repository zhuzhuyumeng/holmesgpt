import argparse
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sqlite3
from threading import Thread
from time import monotonic, time

from examples.llm_gateway import budget, store


PENDING_ITEMS = """
WITH pending AS (
    SELECT project_id, 'diagnosis' AS stage, COALESCE(queued_at, window_end) AS queued_at
    FROM gateway_incidents WHERE resolved_at IS NULL AND report IS NULL
    UNION ALL
    SELECT i.project_id, 'oncall', COALESCE(i.queued_at, i.window_end)
    FROM gateway_notifications AS n JOIN gateway_incidents AS i ON i.id = n.incident_id
    WHERE n.delivered_at IS NULL
)
SELECT project_id, stage, COUNT(*) AS items, MIN(queued_at) AS oldest
FROM pending GROUP BY project_id, stage ORDER BY project_id, stage
"""

EXPIRED_CANARIES = """
SELECT project_id, COUNT(*) AS items FROM gateway_rollouts
WHERE status IN ('observing', 'promoting', 'rolling_back') AND deadline <= ?
GROUP BY project_id ORDER BY project_id
"""

DAILY_MODEL_USAGE = """
WITH usage AS (
    SELECT project_id, COALESCE(SUM(actual_tokens), 0) AS used,
           SUM(CASE WHEN actual_tokens IS NULL THEN reserved_tokens ELSE 0 END) AS reserved
    FROM gateway_model_usage WHERE reserved_at >= ? AND reserved_at <= ?
    GROUP BY project_id
), projects AS (
    SELECT project_id FROM usage UNION SELECT project_id FROM gateway_budget_limits
)
SELECT p.project_id, COALESCE(used, 0) AS used, COALESCE(reserved, 0) AS reserved,
       COALESCE(daily_tokens, ?) AS daily_limit
FROM projects AS p LEFT JOIN usage AS u ON u.project_id = p.project_id
LEFT JOIN gateway_budget_limits AS b ON b.project_id = p.project_id
ORDER BY p.project_id
"""


def _escape_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _gauge(name: str, samples: Iterable[tuple[int, dict[str, str]]]) -> Iterator[str]:
    yield f"# TYPE {name} gauge\n"
    for value, labels in samples:
        pairs = ",".join(f'{key}="{_escape_label(label)}"' for key, label in labels.items())
        selector = f"{{{pairs}}}" if pairs else ""
        yield f"{name}{selector} {value}\n"


def operations_metrics(database: Path, *, now: int | None = None) -> str:
    now = int(time()) if now is None else now
    day_start = now - now % budget.SECONDS_PER_DAY
    try:
        with store.connect(database, read_only=True) as connection:
            connection.execute("BEGIN")
            pending = connection.execute(PENDING_ITEMS).fetchall()
            canaries = connection.execute(EXPIRED_CANARIES, (now,)).fetchall()
            usage = connection.execute(
                DAILY_MODEL_USAGE, (day_start, now, budget.Limits.daily_tokens)
            ).fetchall()
    except (OSError, sqlite3.Error):
        return "".join(_gauge("gateway_ops_store_up", [(0, {})]))

    lines = list(_gauge("gateway_ops_store_up", [(1, {})]))
    lines.extend(_gauge("gateway_ops_pending_items", (
        (row["items"], {"project_id": row["project_id"], "stage": row["stage"]}) for row in pending
    )))
    lines.extend(_gauge("gateway_ops_oldest_pending_seconds", (
        (max(0, now - row["oldest"]), {"project_id": row["project_id"], "stage": row["stage"]})
        for row in pending
    )))
    lines.extend(_gauge("gateway_ops_expired_canaries", (
        (row["items"], {"project_id": row["project_id"]}) for row in canaries
    )))
    lines.extend(_gauge("gateway_ops_daily_model_tokens", (
        (row[state], {"project_id": row["project_id"], "state": state})
        for row in usage for state in ("used", "reserved")
    )))
    lines.extend(_gauge("gateway_ops_daily_model_limit_tokens", (
        (row["daily_limit"], {"project_id": row["project_id"]}) for row in usage
    )))
    return "".join(lines)


class _MetricsServer(ThreadingHTTPServer):
    allow_reuse_port = False


def _server(host: str, port: int, render: Callable[[], str]) -> _MetricsServer:
    class MetricsHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path.partition("?")[0] != "/metrics":
                self.send_error(404)
                return
            body = render().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _format: str, *_args: object) -> None:
            return

    return _MetricsServer((host, port), MetricsHandler)


def serve(database: Path, host: str, port: int) -> None:
    with _server(host, port, lambda: operations_metrics(database)) as server:
        server.serve_forever()


@contextmanager
def agent_metrics(host: str, port: int | None) -> Iterator[Callable[[], None]]:
    if port is None:
        yield lambda: None
        return

    last_progress = monotonic()

    def mark_progress() -> None:
        nonlocal last_progress
        last_progress = monotonic()

    def render() -> str:
        last = last_progress
        return (
            "# TYPE gateway_agent_progress_age_seconds gauge\n"
            f"gateway_agent_progress_age_seconds {monotonic() - last:.3f}\n"
        )

    with _server(host, port, render) as server:
        listener = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        listener.start()
        try:
            yield mark_progress
        finally:
            server.shutdown()
            listener.join()


def port_number(value: str) -> int:
    try:
        port = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("Use a TCP port between 1 and 65535") from None
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("Use a TCP port between 1 and 65535")
    return port


def add_agent_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--metrics-port", type=port_number, help="Expose Prometheus progress metrics")
    parser.add_argument("--metrics-host", default="127.0.0.1", help="Address for the metrics listener")
