from collections.abc import Iterator
from contextlib import closing, contextmanager
import json
from pathlib import Path
import sqlite3
from typing import Any, Literal
from uuid import uuid4


DEFAULT_PROJECT = "default"
PROJECT_INVESTIGATION_CONCURRENCY = 2
MIN_WINDOW_REQUESTS = 100
SLOW_TTFT_MS = 2000
IncidentKind = Literal["rate_limit", "upstream_5xx", "upstream_timeout", "high_ttft", "retry_amplification"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS gateway_requests (
    project_id TEXT NOT NULL DEFAULT 'default',
    request_id TEXT NOT NULL,
    route_id TEXT NOT NULL,
    finished_at INTEGER NOT NULL,
    client_status INTEGER NOT NULL,
    gateway_rate_limited INTEGER NOT NULL DEFAULT 0 CHECK (gateway_rate_limited IN (0, 1)),
    ttft_ms INTEGER CHECK (ttft_ms >= 0),
    CHECK (gateway_rate_limited = 0 OR client_status = 429),
    PRIMARY KEY (project_id, request_id)
);
CREATE INDEX IF NOT EXISTS gateway_requests_by_time ON gateway_requests (finished_at);
CREATE INDEX IF NOT EXISTS gateway_requests_by_route_time
    ON gateway_requests (project_id, route_id, finished_at);
CREATE TABLE IF NOT EXISTS upstream_attempts (
    project_id TEXT NOT NULL DEFAULT 'default',
    request_id TEXT NOT NULL,
    attempt_number INTEGER NOT NULL,
    provider TEXT NOT NULL,
    status INTEGER,
    error_type TEXT,
    PRIMARY KEY (project_id, request_id, attempt_number),
    FOREIGN KEY (project_id, request_id) REFERENCES gateway_requests (project_id, request_id)
);
CREATE TABLE IF NOT EXISTS gateway_incidents (
    id INTEGER PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'default',
    route_id TEXT NOT NULL,
    source_key TEXT NOT NULL DEFAULT 'sql',
    kind TEXT NOT NULL DEFAULT 'rate_limit',
    window_start INTEGER NOT NULL,
    window_end INTEGER NOT NULL,
    last_seen_at INTEGER NOT NULL,
    queued_at INTEGER,
    resolved_at INTEGER,
    claim_token TEXT,
    lease_until INTEGER NOT NULL DEFAULT 0,
    retry_at INTEGER NOT NULL DEFAULT 0,
    diagnosis_failures INTEGER NOT NULL DEFAULT 0,
    report TEXT,
    last_error TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_gateway_incident
    ON gateway_incidents (project_id, route_id, source_key, kind) WHERE resolved_at IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS gateway_alert_occurrence
    ON gateway_incidents (project_id, route_id, source_key) WHERE source_key <> 'sql';
CREATE UNIQUE INDEX IF NOT EXISTS active_gateway_claim
    ON gateway_incidents (claim_token) WHERE claim_token IS NOT NULL;
CREATE INDEX IF NOT EXISTS pending_gateway_investigations_by_project
    ON gateway_incidents (project_id, lease_until, retry_at) WHERE resolved_at IS NULL AND report IS NULL;
CREATE INDEX IF NOT EXISTS diagnosed_active_gateway_incidents
    ON gateway_incidents (id) WHERE resolved_at IS NULL AND report IS NOT NULL;
CREATE TABLE IF NOT EXISTS gateway_investigation_dispatch (
    project_id TEXT PRIMARY KEY,
    last_claim INTEGER NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS gateway_notifications (
    id TEXT PRIMARY KEY,
    incident_id INTEGER NOT NULL UNIQUE REFERENCES gateway_incidents (id),
    claim_token TEXT,
    lease_until INTEGER NOT NULL DEFAULT 0,
    retry_at INTEGER NOT NULL DEFAULT 0,
    delivered_at INTEGER,
    last_error TEXT
);
CREATE TABLE IF NOT EXISTS gateway_budget_limits (
    project_id TEXT PRIMARY KEY,
    incident_tokens INTEGER NOT NULL CHECK (incident_tokens > 0),
    incident_calls INTEGER NOT NULL CHECK (incident_calls > 0),
    daily_tokens INTEGER NOT NULL CHECK (daily_tokens > 0)
);
CREATE TABLE IF NOT EXISTS gateway_model_usage (
    attempt_id TEXT PRIMARY KEY,
    incident_id INTEGER NOT NULL REFERENCES gateway_incidents (id),
    project_id TEXT NOT NULL,
    claim_token TEXT NOT NULL,
    model TEXT NOT NULL,
    reserved_at INTEGER NOT NULL,
    reserved_tokens INTEGER NOT NULL,
    max_output_tokens INTEGER NOT NULL,
    actual_tokens INTEGER
);
CREATE INDEX IF NOT EXISTS model_usage_by_incident ON gateway_model_usage (incident_id);
CREATE INDEX IF NOT EXISTS model_usage_by_project_time
    ON gateway_model_usage (project_id, reserved_at);
CREATE TABLE IF NOT EXISTS gateway_rollouts (
    id TEXT PRIMARY KEY,
    incident_id INTEGER NOT NULL UNIQUE REFERENCES gateway_incidents (id),
    project_id TEXT NOT NULL,
    route_id TEXT NOT NULL,
    expected_version INTEGER NOT NULL,
    weight_a INTEGER NOT NULL,
    replay TEXT NOT NULL,
    status TEXT NOT NULL,
    canary_version INTEGER,
    canary_started_at INTEGER,
    deadline INTEGER,
    final_version INTEGER,
    reason TEXT,
    observation TEXT,
    lease_token TEXT,
    lease_until INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS active_gateway_rollout_by_route
    ON gateway_rollouts (project_id, route_id)
    WHERE status IN ('pending', 'observing', 'promoting', 'rolling_back');
CREATE INDEX IF NOT EXISTS gateway_rollouts_by_route ON gateway_rollouts (project_id, route_id);
"""

ROUTE_REQUESTS = """
WITH per_request AS (
    SELECT r.project_id, r.route_id, r.request_id, r.finished_at, r.client_status, r.gateway_rate_limited,
           r.ttft_ms,
           COUNT(a.attempt_number) AS attempts,
           SUM(CASE WHEN a.status = 429 THEN 1 ELSE 0 END) AS upstream_429,
           SUM(CASE WHEN a.status BETWEEN 500 AND 599 THEN 1 ELSE 0 END) AS upstream_5xx,
           SUM(CASE WHEN a.error_type = 'timeout' THEN 1 ELSE 0 END) AS upstream_timeouts
    FROM gateway_requests AS r
    LEFT JOIN upstream_attempts AS a
        ON a.project_id = r.project_id AND a.request_id = r.request_id
    WHERE r.finished_at >= :window_start AND r.finished_at < :window_end
      AND (:project_id IS NULL OR r.project_id = :project_id)
      AND (:route_id IS NULL OR r.route_id = :route_id)
    GROUP BY r.project_id, r.request_id
)
"""

ROUTE_TOTALS = ROUTE_REQUESTS + """
SELECT project_id, route_id, COUNT(*) AS requests,
       SUM(CASE WHEN client_status BETWEEN 200 AND 299 THEN 1 ELSE 0 END) AS client_successes,
       SUM(CASE WHEN attempts > 0 THEN 1 ELSE 0 END) AS requests_to_upstream,
       SUM(attempts) AS upstream_attempts,
       SUM(upstream_429) AS upstream_429,
       SUM(gateway_rate_limited) AS gateway_429,
       MAX(CASE WHEN upstream_429 > 0 THEN finished_at END) AS last_upstream_429_at,
       SUM(upstream_5xx > 0) AS requests_with_upstream_5xx,
       SUM(upstream_timeouts > 0) AS requests_with_upstream_timeout,
       SUM(attempts > 1) AS retried_requests,
       COUNT(ttft_ms) AS ttft_samples,
       SUM(CASE WHEN ttft_ms >= :slow_ttft_ms THEN 1 ELSE 0 END) AS slow_ttft_requests
FROM per_request
GROUP BY project_id, route_id
ORDER BY project_id, route_id
"""

ROUTE_SAMPLES = ROUTE_REQUESTS + """
, ranked AS (
    SELECT request_id, ROW_NUMBER() OVER (
        PARTITION BY gateway_rate_limited ORDER BY finished_at DESC, request_id
    ) AS sample_rank
    FROM per_request
    WHERE (:kind = 'rate_limit' AND (gateway_rate_limited = 1 OR upstream_429 > 0))
       OR (:kind = 'upstream_5xx' AND upstream_5xx > 0)
       OR (:kind = 'upstream_timeout' AND upstream_timeouts > 0)
       OR (:kind = 'high_ttft' AND ttft_ms >= :slow_ttft_ms)
       OR (:kind = 'retry_amplification' AND attempts > 1)
)
SELECT request_id FROM ranked WHERE sample_rank <= 3 ORDER BY sample_rank, request_id
"""


@contextmanager
def connect(database: Path, *, read_only: bool = False, create: bool = False) -> Iterator[sqlite3.Connection]:
    mode = "ro" if read_only else ("rwc" if create else "rw")
    location = f"{database.absolute().as_uri()}?mode={mode}"
    timeout = 1.0 if read_only else 5.0
    with closing(sqlite3.connect(location, uri=True, timeout=timeout)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        with connection:
            yield connection


def initialize(database: Path, *, create: bool = True) -> None:
    with connect(database, create=create) as connection:
        connection.execute("BEGIN IMMEDIATE")
        requests_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(gateway_requests)")
        }
        attempt_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(upstream_attempts)")
        }
        incident_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(gateway_incidents)")
        }
        migrate_requests = bool(requests_columns) and "project_id" not in requests_columns
        migrate_incidents = bool(incident_columns) and "project_id" not in incident_columns
        if migrate_requests:
            connection.execute("DROP INDEX IF EXISTS gateway_requests_by_time")
            connection.execute("DROP INDEX IF EXISTS gateway_requests_by_route_time")
            connection.execute("ALTER TABLE gateway_requests RENAME TO legacy_gateway_requests")
            connection.execute("ALTER TABLE upstream_attempts RENAME TO legacy_upstream_attempts")
        if migrate_incidents:
            connection.execute("DROP INDEX IF EXISTS one_active_gateway_incident")
            connection.execute(
                "ALTER TABLE gateway_incidents ADD COLUMN project_id TEXT NOT NULL DEFAULT 'default'"
            )
        if incident_columns and "diagnosis_failures" not in incident_columns:
            connection.execute(
                "ALTER TABLE gateway_incidents ADD COLUMN diagnosis_failures INTEGER NOT NULL DEFAULT 0"
            )
        if incident_columns and "source_key" not in incident_columns:
            connection.execute("DROP INDEX IF EXISTS one_active_gateway_incident")
            connection.execute(
                "ALTER TABLE gateway_incidents ADD COLUMN source_key TEXT NOT NULL DEFAULT 'sql'"
            )
        if incident_columns and "queued_at" not in incident_columns:
            connection.execute("ALTER TABLE gateway_incidents ADD COLUMN queued_at INTEGER")
        if incident_columns and "kind" not in incident_columns:
            connection.execute("DROP INDEX IF EXISTS one_active_gateway_incident")
            connection.execute("ALTER TABLE gateway_incidents ADD COLUMN kind TEXT NOT NULL DEFAULT 'rate_limit'")
        if not migrate_requests and requests_columns and "ttft_ms" not in requests_columns:
            connection.execute("ALTER TABLE gateway_requests ADD COLUMN ttft_ms INTEGER CHECK (ttft_ms >= 0)")
        if not migrate_requests and attempt_columns and "error_type" not in attempt_columns:
            connection.execute("ALTER TABLE upstream_attempts ADD COLUMN error_type TEXT")

        for statement in SCHEMA.split(";"):
            if statement.strip():
                connection.execute(statement)

        if migrate_requests:
            connection.execute(
                """
                INSERT INTO gateway_requests
                    (request_id, route_id, finished_at, client_status, gateway_rate_limited)
                SELECT request_id, route_id, finished_at, client_status, gateway_rate_limited
                FROM legacy_gateway_requests
                """
            )
            connection.execute(
                """
                INSERT INTO upstream_attempts (request_id, attempt_number, provider, status)
                SELECT request_id, attempt_number, provider, status FROM legacy_upstream_attempts
                """
            )
            connection.execute("DROP TABLE legacy_upstream_attempts")
            connection.execute("DROP TABLE legacy_gateway_requests")
        if migrate_incidents:
            connection.execute(
                """
                INSERT INTO gateway_notifications (id, incident_id)
                SELECT lower(hex(randomblob(16))), id FROM gateway_incidents
                WHERE resolved_at IS NULL
                """
            )


def route_metrics(
    database: Path,
    route_id: str,
    window_start: int,
    window_end: int,
    *,
    project_id: str = DEFAULT_PROJECT,
    kind: IncidentKind = "rate_limit",
) -> dict[str, Any]:
    parameters = dict(
        project_id=project_id, route_id=route_id, window_start=window_start, window_end=window_end
    )
    query = {**parameters, "kind": kind, "slow_ttft_ms": SLOW_TTFT_MS}
    with connect(database) as connection:
        connection.execute("BEGIN")
        totals = connection.execute(ROUTE_TOTALS, query).fetchone()
        samples = connection.execute(ROUTE_SAMPLES, query).fetchall() if totals is not None else []
    if totals is None:
        return {**parameters, "requests": 0, "sample_request_ids": []}
    return {
        **parameters,
        **dict(totals),
        "sample_request_ids": [sample["request_id"] for sample in samples],
    }


def request_trace(
    database: Path, request_id: str, *, project_id: str = DEFAULT_PROJECT
) -> dict[str, Any] | None:
    with connect(database) as connection:
        request = connection.execute(
            "SELECT * FROM gateway_requests WHERE project_id = ? AND request_id = ?",
            (project_id, request_id),
        ).fetchone()
        if request is None:
            return None
        attempts = connection.execute(
            """
            SELECT attempt_number, provider, status, error_type FROM upstream_attempts
            WHERE project_id = ? AND request_id = ? ORDER BY attempt_number LIMIT 21
            """,
            (project_id, request_id),
        ).fetchall()
    return {
        **dict(request),
        "attempts": [dict(attempt) for attempt in attempts[:20]],
        "attempts_truncated": len(attempts) > 20,
    }


def has_upstream_limit(metrics: dict[str, Any] | sqlite3.Row) -> bool:
    return (
        metrics["requests"] >= MIN_WINDOW_REQUESTS
        and metrics["requests_to_upstream"] >= MIN_WINDOW_REQUESTS
        and metrics["upstream_429"] > 0
        and 5 * metrics["upstream_attempts"] >= 6 * metrics["requests_to_upstream"]
    )


def fault_signals(route: dict[str, Any] | sqlite3.Row) -> dict[str, bool]:
    signals = {"rate_limit": has_upstream_limit(route) or 10 * route["gateway_429"] >= route["requests"]}
    upstream = route["requests_to_upstream"]
    if upstream >= MIN_WINDOW_REQUESTS:
        signals["upstream_5xx"] = 10 * route["requests_with_upstream_5xx"] >= upstream
        signals["upstream_timeout"] = 10 * route["requests_with_upstream_timeout"] >= upstream
        signals["retry_amplification"] = not any(signals.values()) and 5 * route["upstream_attempts"] >= 6 * upstream
    if route["ttft_samples"] >= MIN_WINDOW_REQUESTS:
        signals["high_ttft"] = 10 * route["slow_ttft_requests"] >= route["ttft_samples"]
    return signals


def scan(database: Path, window_end: int, window_seconds: int = 300) -> list[int]:
    window_start = window_end - window_seconds
    new_ids = []
    with connect(database) as connection:
        connection.execute("BEGIN IMMEDIATE")
        rows = connection.execute(
            ROUTE_TOTALS,
            dict(project_id=None, route_id=None, window_start=window_start, window_end=window_end, slow_ttft_ms=SLOW_TTFT_MS),
        ).fetchall()
        for route in rows:
            if route["requests"] < MIN_WINDOW_REQUESTS:
                continue
            for kind, triggered in fault_signals(route).items():
                new_id = _scan_signal(
                    connection, route["project_id"], route["route_id"], kind, triggered, window_start, window_end,
                )
                if new_id is not None:
                    new_ids.append(new_id)
    return new_ids


def _scan_signal(
    connection: sqlite3.Connection, project_id: str, route_id: str, kind: str,
    triggered: bool, window_start: int, window_end: int,
) -> int | None:
    if not triggered:
        connection.execute(
            """
            UPDATE gateway_incidents SET resolved_at = ?
            WHERE project_id = ? AND route_id = ? AND source_key = 'sql' AND kind = ?
              AND resolved_at IS NULL AND last_seen_at < ?
            """,
            (window_end, project_id, route_id, kind, window_end),
        )
        return None
    incident = connection.execute(
        """
        INSERT INTO gateway_incidents
            (project_id, route_id, kind, window_start, window_end, last_seen_at, queued_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (project_id, route_id, source_key, kind) WHERE resolved_at IS NULL DO NOTHING
        RETURNING id
        """,
        (project_id, route_id, kind, window_start, window_end, window_end, window_end),
    ).fetchone()
    if incident is None:
        connection.execute(
            """
            UPDATE gateway_incidents SET last_seen_at = MAX(last_seen_at, ?)
            WHERE project_id = ? AND route_id = ? AND source_key = 'sql' AND kind = ? AND resolved_at IS NULL
            """,
            (window_end, project_id, route_id, kind),
        )
        return None
    connection.execute(
        "INSERT INTO gateway_notifications (id, incident_id) VALUES (?, ?)",
        (uuid4().hex, incident["id"]),
    )
    return incident["id"]


def claim(database: Path, now: int, lease_seconds: int) -> dict[str, Any] | None:
    with connect(database) as connection:
        connection.execute("BEGIN IMMEDIATE")
        incident = connection.execute(
            """
            WITH project_queue AS (
                SELECT project_id,
                       MIN(CASE WHEN retry_at <= :now AND lease_until <= :now THEN id END) AS next_id,
                       SUM(CASE WHEN lease_until > :now THEN 1 ELSE 0 END) AS in_flight
                FROM gateway_incidents WHERE report IS NULL AND resolved_at IS NULL
                GROUP BY project_id
            )
            UPDATE gateway_incidents SET claim_token = :token, lease_until = :lease_until
            WHERE id = (
                SELECT p.next_id FROM project_queue AS p
                LEFT JOIN gateway_investigation_dispatch AS d ON d.project_id = p.project_id
                WHERE p.next_id IS NOT NULL AND p.in_flight < :limit
                ORDER BY COALESCE(d.last_claim, 0), p.next_id LIMIT 1
            )
            RETURNING id, project_id, route_id, kind, window_start, window_end, claim_token,
                      diagnosis_failures
            """,
            {"token": uuid4().hex, "lease_until": now + lease_seconds, "now": now,
             "limit": PROJECT_INVESTIGATION_CONCURRENCY},
        ).fetchone()
        if incident is not None:
            connection.execute(
                """
                INSERT INTO gateway_investigation_dispatch (project_id, last_claim)
                VALUES (?, (SELECT COALESCE(MAX(last_claim), 0) + 1 FROM gateway_investigation_dispatch))
                ON CONFLICT (project_id) DO UPDATE SET last_claim = excluded.last_claim
                """,
                (incident["project_id"],),
            )
    return dict(incident) if incident is not None else None


def active_claim(connection: sqlite3.Connection, token: str, now: int) -> sqlite3.Row | None:
    return connection.execute(
        """
        SELECT id, project_id, route_id, kind, window_start, window_end, lease_until
        FROM gateway_incidents
        WHERE claim_token = ? AND lease_until > ? AND report IS NULL AND resolved_at IS NULL
        """,
        (token, now),
    ).fetchone()


def finish(
    database: Path, incident: dict[str, Any], report: dict[str, Any], *, now: int | None = None
) -> bool:
    with connect(database) as connection:
        updated = connection.execute(
            """
            UPDATE gateway_incidents SET report = ?, last_error = NULL, claim_token = NULL,
                                         lease_until = 0
            WHERE id = ? AND claim_token = ?
              AND lease_until > COALESCE(?, CAST(strftime('%s', 'now') AS INTEGER))
              AND report IS NULL AND resolved_at IS NULL
            """,
            (json.dumps(report), incident["id"], incident["claim_token"], now),
        ).rowcount
    return updated == 1


def release(
    database: Path, incident: dict[str, Any], retry_at: int, error: str, *, now: int | None = None
) -> bool:
    with connect(database) as connection:
        updated = connection.execute(
            """
            UPDATE gateway_incidents SET retry_at = ?, last_error = ?, claim_token = NULL,
                                         lease_until = 0, diagnosis_failures = diagnosis_failures + 1
            WHERE id = ? AND claim_token = ?
              AND lease_until > COALESCE(?, CAST(strftime('%s', 'now') AS INTEGER))
              AND report IS NULL AND resolved_at IS NULL
            """,
            (retry_at, error, incident["id"], incident["claim_token"], now),
        ).rowcount
    return updated == 1


def incidents(database: Path) -> list[dict[str, Any]]:
    with connect(database) as connection:
        rows = connection.execute(
            """
            SELECT id, project_id, route_id, source_key, kind, window_start, window_end, last_seen_at, resolved_at,
                   report, last_error FROM gateway_incidents ORDER BY id
            """
        ).fetchall()
    return [
        {**dict(row), "report": json.loads(row["report"]) if row["report"] else None}
        for row in rows
    ]
