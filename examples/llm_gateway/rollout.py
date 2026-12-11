from dataclasses import asdict
import json
from pathlib import Path
import sqlite3
from time import time
from typing import Any
from uuid import uuid4

from examples.llm_gateway import control, diagnosis, replay, store


MIN_SAMPLES = 50
EVIDENCE_WINDOW = 300
MAX_EVIDENCE_AGE = 60


class IneligibleIncident(ValueError):
    pass


def _public(row: sqlite3.Row) -> dict[str, Any]:
    result = dict(row)
    result.pop("lease_token", None)
    result.pop("lease_until", None)
    result["replay"] = json.loads(result["replay"])
    if result["observation"] is not None:
        result["observation"] = json.loads(result["observation"])
    return result


def list_changes(database: Path) -> list[dict[str, Any]]:
    with store.connect(database) as connection:
        rows = connection.execute("SELECT * FROM gateway_rollouts ORDER BY rowid").fetchall()
    return [_public(row) for row in rows]


def route_changes(
    database: Path, project_id: str, route_id: str, *, limit: int, offset: int
) -> list[dict[str, Any]]:
    with store.connect(database) as connection:
        rows = connection.execute(
            """
            SELECT * FROM gateway_rollouts WHERE project_id = ? AND route_id = ?
            ORDER BY rowid DESC LIMIT ? OFFSET ?
            """,
            (project_id, route_id, limit, offset),
        ).fetchall()
    return [_public(row) for row in rows]


def _evidence_deadline(database: Path, project_id: str, route_id: str, now: int) -> int | None:
    current = store.route_metrics(database, route_id, now - EVIDENCE_WINDOW, now, project_id=project_id)
    if not store.has_upstream_limit(current) or current["gateway_429"]:
        return None
    signals = store.fault_signals(current)
    if signals.get("upstream_5xx") or signals.get("upstream_timeout"):
        return None
    deadline = current["last_upstream_429_at"] + MAX_EVIDENCE_AGE + 1
    return deadline if deadline > now else None


def plan(
    database: Path, control_db: Path, incident_id: int, *, now: int | None = None
) -> dict[str, Any]:
    with store.connect(database) as connection:
        connection.execute("BEGIN IMMEDIATE")
        prior = connection.execute(
            "SELECT * FROM gateway_rollouts WHERE incident_id = ?", (incident_id,)
        ).fetchone()
        if prior is not None:
            return _public(prior)

        row = connection.execute(
            "SELECT * FROM gateway_incidents WHERE id = ? AND resolved_at IS NULL AND kind = 'rate_limit'",
            (incident_id,),
        ).fetchone()
        if row is None or not row["report"]:
            raise IneligibleIncident("The rollout requires an active incident with a diagnosis")
        incident = dict(row)
        report = json.loads(incident["report"])
        if report["cause"] != "upstream_rate_limit" or diagnosis.evidence_sources(
            database, incident, report["evidence_request_ids"]
        ) != {"upstream_rate_limit"}:
            raise IneligibleIncident("The route change requires evidence of upstream-only rate limiting")
        metrics = store.route_metrics(
            database, incident["route_id"], incident["window_start"], incident["window_end"],
            project_id=incident["project_id"],
        )
        if not metrics.get("upstream_429") or metrics["gateway_429"]:
            raise IneligibleIncident("The incident window must show upstream-only rate limiting")
        checked_at = int(time()) if now is None else now
        if _evidence_deadline(database, incident["project_id"], incident["route_id"], checked_at) is None:
            raise IneligibleIncident("Recent traffic does not confirm upstream-only rate limiting")
        active = connection.execute(
            """
            SELECT 1 FROM gateway_rollouts WHERE project_id = ? AND route_id = ?
              AND status IN ('pending', 'observing', 'promoting', 'rolling_back')
            """,
            (incident["project_id"], incident["route_id"]),
        ).fetchone()
        if active is not None:
            raise IneligibleIncident("This route already has a pending rollout")

        current = control.route(control_db, incident["project_id"], incident["route_id"])
        if current.canary_id is not None:
            raise IneligibleIncident("This route already has an active canary")
        result = replay.compare(
            current.authorized_weight_a, current.cost_budget, baseline_weight_a=current.weight_a
        )
        result["gates"]["reduces_upstream_attempts"] = (
            result["candidate"]["upstream_attempts"] < result["baseline"]["upstream_attempts"]
        )
        failed = [name for name, passed in result["gates"].items() if not passed]
        result["eligible_for_review"] = not failed
        change = connection.execute(
            """
            INSERT INTO gateway_rollouts (
                id, incident_id, project_id, route_id, expected_version, weight_a, replay, status, reason
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING *
            """,
            (
                uuid4().hex, incident_id, current.project_id, current.route_id,
                current.version, current.authorized_weight_a, json.dumps(result),
                "blocked" if failed else "pending",
                f"Replay checks failed: {', '.join(failed)}" if failed else None,
            ),
        ).fetchone()
    return _public(change)


def plan_ready(database: Path, control_db: Path, now: int | None) -> list[dict[str, Any]]:
    with store.connect(database) as connection:
        ready = connection.execute(
            """
            SELECT i.id FROM gateway_incidents AS i
            WHERE i.resolved_at IS NULL AND i.report IS NOT NULL AND i.kind = 'rate_limit'
              AND json_extract(CASE WHEN json_valid(i.report) THEN i.report END, '$.cause') = 'upstream_rate_limit'
              AND NOT EXISTS (SELECT 1 FROM gateway_rollouts AS r WHERE r.incident_id = i.id)
            ORDER BY i.id
            """
        ).fetchall()
    planned = []
    for incident in ready:
        try:
            planned.append(plan(database, control_db, incident["id"], now=now))
        except (IneligibleIncident, control.ConfigurationConflict):
            continue
    return planned


def _claim(database: Path, change_id: str, now: int, lease_seconds: int) -> dict[str, Any] | None:
    with store.connect(database) as connection:
        row = connection.execute(
            """
            UPDATE gateway_rollouts SET lease_token = ?, lease_until = ?
            WHERE id = ? AND lease_until <= ?
              AND status IN ('pending', 'observing', 'promoting', 'rolling_back')
            RETURNING *
            """,
            (uuid4().hex, now + lease_seconds, change_id, now),
        ).fetchone()
    if row is None:
        return None
    return {**_public(row), "lease_token": row["lease_token"], "lease_until": row["lease_until"]}


def _record(
    database: Path,
    change: dict[str, Any],
    status: str,
    *,
    reason: str | None = None,
    started: control.Receipt | None = None,
    finished: control.Receipt | None = None,
    observation: control.Observation | None = None,
) -> dict[str, Any] | None:
    with store.connect(database) as connection:
        row = connection.execute(
            """
            UPDATE gateway_rollouts SET status = ?, reason = COALESCE(?, reason),
                canary_version = COALESCE(?, canary_version),
                canary_started_at = COALESCE(?, canary_started_at),
                deadline = COALESCE(?, deadline), final_version = COALESCE(?, final_version),
                observation = COALESCE(?, observation)
            WHERE id = ? AND lease_token = ?
            RETURNING *
            """,
            (
                status, reason, started.version if started else None,
                started.applied_at if started else None,
                started.applied_at + control.CANARY_SECONDS if started else None,
                finished.version if finished else None,
                json.dumps(asdict(observation)) if observation else None,
                change["id"], change["lease_token"],
            ),
        ).fetchone()
    return _public(row) if row is not None else None


def _apply(
    control_db: Path, change: dict[str, Any], operation: control.Operation, now: int | None
) -> control.Receipt:
    return control.apply(
        control_db,
        change_id=change["id"],
        operation=operation,
        project_id=change["project_id"],
        route_id=change["route_id"],
        expected_version=(change["expected_version"] if operation == "start" else change["canary_version"]),
        weight_a=change["weight_a"],
        lease_until=change["lease_until"],
        now=now,
        validated_at=change["observation"]["observed_at"] if operation == "promote" else None,
    )


def _incident_resolved(database: Path, incident_id: int) -> bool:
    with store.connect(database) as connection:
        return connection.execute(
            "SELECT resolved_at IS NOT NULL FROM gateway_incidents WHERE id = ?", (incident_id,)
        ).fetchone()[0]


def _observe(
    database: Path, control_db: Path, change: dict[str, Any], now: int
) -> dict[str, Any] | None:
    current = control.route(control_db, change["project_id"], change["route_id"])
    if current.version != change["canary_version"] or current.canary_id != change["id"]:
        raise control.ConfigurationConflict("The canary no longer owns this route revision")
    if _incident_resolved(database, change["incident_id"]):
        return _record(database, change, "rolling_back", reason="The incident resolved during the canary")
    if now >= change["deadline"]:
        return _record(database, change, "rolling_back", reason="Canary deadline elapsed without validation")
    observation = control.latest_observation(
        control_db, change["id"], change["canary_version"],
        max(change["canary_started_at"], now - control.MAX_OBSERVATION_AGE), now,
    )
    if observation is None:
        return None
    before, after = observation.baseline, observation.candidate
    if min(before.requests, after.requests) < MIN_SAMPLES:
        return None
    failed_before = before.requests - before.successful_requests
    failed_after = after.requests - after.successful_requests
    checks = {
        "client_error_rate": (
            100 * failed_after <= 5 * after.requests
            and 100 * failed_after * before.requests
            <= (100 * failed_before + before.requests) * after.requests
        ),
        "p95_latency": 10 * after.p95_success_ms <= 11 * before.p95_success_ms,
        "cost_budget": 100 * after.cost_units <= change["replay"]["cost_budget"] * after.requests,
        "upstream_rate_limits": after.upstream_429 * before.requests < before.upstream_429 * after.requests,
    }
    failures = [name for name, passed in checks.items() if not passed]
    return _record(
        database, change, "rolling_back" if failures else "promoting",
        reason=f"Canary checks failed: {', '.join(failures)}" if failures else "Canary checks passed",
        observation=observation,
    )


def step(
    database: Path, control_db: Path, change_id: str, now: int | None = None, *, lease_seconds: int = 15
) -> dict[str, Any] | None:
    claimed_at = int(time()) if now is None else now
    change = _claim(database, change_id, claimed_at, lease_seconds)
    if change is None:
        return None
    try:
        status = change["status"]
        if status == "pending":
            started = control.receipt(control_db, change["id"], "start")
            if started is not None:
                return _record(database, change, "observing", started=started)
            if _incident_resolved(database, change["incident_id"]):
                return _record(database, change, "blocked", reason="The incident resolved before rollout")
            checked_at = int(time()) if now is None else now
            evidence_until = _evidence_deadline(database, change["project_id"], change["route_id"], checked_at)
            if evidence_until is None:
                return _record(database, change, "blocked", reason="Recent traffic does not confirm the incident")
            change["lease_until"] = min(change["lease_until"], evidence_until)
            started = _apply(control_db, change, "start", now)
            return _record(database, change, "observing", started=started)
        if status == "observing":
            return _observe(database, control_db, change, int(time()) if now is None else now)
        promoting = status == "promoting"
        if promoting and _incident_resolved(database, change["incident_id"]) and control.receipt(
            control_db, change["id"], "promote"
        ) is None:
            return _record(database, change, "rolling_back", reason="The incident resolved before promotion")
        finished = _apply(control_db, change, "promote" if promoting else "rollback", now)
        return _record(database, change, "promoted" if promoting else "rolled_back", finished=finished)
    except control.ExpiredLease:
        return None
    except control.ObservationChanged as error:
        return _record(database, change, "observing", reason=str(error))
    except control.ExpiredCanary as error:
        return _record(database, change, "rolling_back", reason=str(error))
    except control.ConfigurationConflict as error:
        return _record(database, change, "blocked", reason=str(error))
    finally:
        with store.connect(database) as connection:
            connection.execute(
                "UPDATE gateway_rollouts SET lease_token = NULL, lease_until = 0 WHERE id = ? AND lease_token = ?",
                (change["id"], change["lease_token"]),
            )


def run_once(database: Path, control_db: Path, now: int | None = None) -> list[dict[str, Any]]:
    changes = {change["id"]: change for change in plan_ready(database, control_db, now)}
    with store.connect(database) as connection:
        active = connection.execute(
            """
            SELECT id FROM gateway_rollouts
            WHERE status IN ('pending', 'observing', 'promoting', 'rolling_back')
            ORDER BY project_id, route_id
            """,
        ).fetchall()
    for row in active:
        updated = step(database, control_db, row["id"], now)
        if updated is not None:
            changes[updated["id"]] = updated
    return list(changes.values())
