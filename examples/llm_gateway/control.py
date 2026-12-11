from dataclasses import asdict, dataclass, replace
from hashlib import sha256
import json
from pathlib import Path
from time import time
from typing import Literal

from examples.llm_gateway import replay, store


CANARY_PERCENT = 10
CANARY_SECONDS = 120
MAX_OBSERVATION_AGE = 30
Operation = Literal["start", "promote", "rollback"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS route_configurations (
    project_id TEXT NOT NULL,
    route_id TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    weight_a INTEGER NOT NULL,
    authorized_weight_a INTEGER NOT NULL,
    cost_budget INTEGER NOT NULL,
    canary_id TEXT,
    canary_weight_a INTEGER,
    canary_expires_at INTEGER,
    PRIMARY KEY (project_id, route_id)
);
CREATE TABLE IF NOT EXISTS route_operation_receipts (
    operation_id TEXT PRIMARY KEY,
    command TEXT NOT NULL,
    version INTEGER NOT NULL,
    applied_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS route_observations (
    change_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    observed_at INTEGER NOT NULL,
    baseline TEXT NOT NULL,
    candidate TEXT NOT NULL,
    PRIMARY KEY (change_id, version, observed_at)
);
"""


class ConfigurationConflict(ValueError):
    pass


class ExpiredCanary(ConfigurationConflict):
    pass


class ObservationChanged(ConfigurationConflict):
    pass


class ExpiredLease(RuntimeError):
    pass


@dataclass(frozen=True)
class Route:
    project_id: str
    route_id: str
    version: int
    weight_a: int
    authorized_weight_a: int
    cost_budget: int
    canary_id: str | None
    canary_weight_a: int | None
    canary_expires_at: int | None

    def is_canary_request(self, request_id: str, now: int) -> bool:
        if self.canary_expires_at is None or now >= self.canary_expires_at:
            return False
        key = json.dumps([self.project_id, self.route_id, request_id]).encode()
        bucket = int.from_bytes(sha256(key).digest()[:4], "big") % 100
        return bucket < CANARY_PERCENT

    def weight_for_request(self, request_id: str, now: int) -> int:
        if self.canary_weight_a is not None and self.is_canary_request(request_id, now):
            return self.canary_weight_a
        return self.weight_a


@dataclass(frozen=True)
class Receipt:
    version: int
    applied_at: int


@dataclass(frozen=True)
class Metrics:
    requests: int
    successful_requests: int
    upstream_429: int
    p95_success_ms: int
    cost_units: int

    @classmethod
    def from_replay(cls, weight_a: int, samples: int) -> "Metrics":
        result = replay.simulate(weight_a)
        total = result["requests"]
        return cls(
            requests=samples,
            successful_requests=result["successful_requests"] * samples // total,
            upstream_429=result["upstream_429"] * samples // total,
            p95_success_ms=result["p95_success_ms"],
            cost_units=result["cost_units"] * samples // total,
        )


@dataclass(frozen=True)
class Observation:
    observed_at: int
    baseline: Metrics
    candidate: Metrics


def initialize(database: Path, *, create: bool = True) -> None:
    with store.connect(database, create=create) as connection:
        connection.executescript(SCHEMA)


def set_up_route(
    database: Path,
    project_id: str,
    route_id: str,
    *,
    weight_a: int = 80,
    authorized_weight_a: int = 40,
    cost_budget: int = 165,
) -> None:
    if not 0 <= weight_a <= 100 or not 0 <= authorized_weight_a <= 100 or cost_budget < 0:
        raise ValueError("Use weights of 0–100 and a non-negative replay budget")
    with store.connect(database) as connection:
        connection.execute(
            """
            INSERT INTO route_configurations (project_id, route_id, weight_a, authorized_weight_a, cost_budget)
            VALUES (?, ?, ?, ?, ?) ON CONFLICT (project_id, route_id) DO NOTHING
            """,
            (project_id, route_id, weight_a, authorized_weight_a, cost_budget),
        )


def route(database: Path, project_id: str, route_id: str) -> Route:
    with store.connect(database) as connection:
        row = connection.execute(
            "SELECT * FROM route_configurations WHERE project_id = ? AND route_id = ?",
            (project_id, route_id),
        ).fetchone()
    if row is None:
        raise ConfigurationConflict("This route has no automatic rollout policy in the test gateway")
    return Route(**dict(row))


def receipt(database: Path, change_id: str, operation: Operation) -> Receipt | None:
    with store.connect(database) as connection:
        row = connection.execute(
            "SELECT version, applied_at FROM route_operation_receipts WHERE operation_id = ?",
            (f"{change_id}:{operation}",),
        ).fetchone()
    return Receipt(**dict(row)) if row is not None else None


def apply(
    database: Path,
    *,
    change_id: str,
    operation: Operation,
    project_id: str,
    route_id: str,
    expected_version: int,
    weight_a: int,
    lease_until: int,
    now: int | None = None,
    validated_at: int | None = None,
) -> Receipt:
    """Commit the config change and its idempotency receipt in one transaction."""
    operation_id = f"{change_id}:{operation}"
    command = json.dumps([project_id, route_id, expected_version, weight_a, validated_at])
    with store.connect(database) as connection:
        connection.execute("BEGIN IMMEDIATE")
        prior = connection.execute(
            "SELECT command, version, applied_at FROM route_operation_receipts WHERE operation_id = ?",
            (operation_id,),
        ).fetchone()
        if prior is not None:
            if prior["command"] != command:
                raise ConfigurationConflict("An operation ID was reused with different parameters")
            return Receipt(prior["version"], prior["applied_at"])

        row = connection.execute(
            "SELECT * FROM route_configurations WHERE project_id = ? AND route_id = ?",
            (project_id, route_id),
        ).fetchone()
        if row is None or row["version"] != expected_version:
            raise ConfigurationConflict("The route version changed before this operation")
        if now is None:
            now = int(time())
        if now >= lease_until:
            raise ExpiredLease("The worker lease elapsed before the configuration write")
        current = Route(**dict(row))
        canary_id = None
        canary_weight = None
        expires_at = None
        primary_weight = current.weight_a
        if operation == "start":
            if current.canary_id is not None or current.authorized_weight_a != weight_a:
                raise ConfigurationConflict("The candidate is outside the route's policy or a canary is active")
            canary_id, canary_weight, expires_at = change_id, weight_a, now + CANARY_SECONDS
        else:
            if current.canary_id != change_id or current.canary_weight_a != weight_a:
                raise ConfigurationConflict("This change no longer owns the active canary")
            if operation == "promote":
                if current.canary_expires_at is None or now >= current.canary_expires_at:
                    raise ExpiredCanary("The canary deadline elapsed before promotion")
                latest = connection.execute(
                    """
                    SELECT MAX(observed_at) FROM route_observations
                    WHERE change_id = ? AND version = ? AND observed_at <= ?
                    """,
                    (change_id, current.version, now),
                ).fetchone()[0]
                if validated_at is None or latest != validated_at or now - validated_at > MAX_OBSERVATION_AGE:
                    raise ObservationChanged("The canary requires a fresh validation before promotion")
                primary_weight = weight_a

        version = expected_version + 1
        connection.execute(
            """
            UPDATE route_configurations SET version = ?, weight_a = ?, canary_id = ?,
                 canary_weight_a = ?, canary_expires_at = ? WHERE project_id = ? AND route_id = ?
            """,
            (version, primary_weight, canary_id, canary_weight, expires_at, project_id, route_id),
        )
        connection.execute(
            "INSERT INTO route_operation_receipts VALUES (?, ?, ?, ?)",
            (operation_id, command, version, now),
        )
    return Receipt(version, now)


def capture_probe(
    database: Path,
    project_id: str,
    route_id: str,
    now: int,
    *,
    regression: bool = False,
    samples: int = 100,
) -> Observation:
    current = route(database, project_id, route_id)
    if current.canary_id is None or current.canary_weight_a is None:
        raise ConfigurationConflict("A probe requires an active canary")
    started = receipt(database, current.canary_id, "start")
    if (
        started is None or started.version != current.version
        or not started.applied_at <= now < started.applied_at + CANARY_SECONDS
    ):
        raise ConfigurationConflict("The sample time is outside the active canary window")
    if not 1 <= samples <= 100:
        raise ValueError("Use 1–100 simulated samples in each cohort")

    baseline = Metrics.from_replay(current.weight_a, samples)
    candidate = Metrics.from_replay(current.canary_weight_a, samples)
    if regression:
        candidate = replace(
            candidate,
            successful_requests=samples * 80 // 100,
            p95_success_ms=baseline.p95_success_ms * 2,
        )
    encoded = (json.dumps(asdict(baseline)), json.dumps(asdict(candidate)))
    with store.connect(database) as connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            """
            INSERT INTO route_observations VALUES (?, ?, ?, ?, ?)
            ON CONFLICT (change_id, version, observed_at) DO NOTHING
            """,
            (current.canary_id, current.version, now, *encoded),
        )
        row = connection.execute(
            """
            SELECT baseline, candidate FROM route_observations
            WHERE change_id = ? AND version = ? AND observed_at = ?
            """,
            (current.canary_id, current.version, now),
        ).fetchone()
        if tuple(row) != encoded:
            raise ConfigurationConflict("This canary already has a different observation at that time")
    return Observation(now, baseline, candidate)


def latest_observation(
    database: Path, change_id: str, version: int, from_time: int, through_time: int
) -> Observation | None:
    with store.connect(database) as connection:
        row = connection.execute(
            """
            SELECT observed_at, baseline, candidate FROM route_observations
            WHERE change_id = ? AND version = ? AND observed_at BETWEEN ? AND ?
            ORDER BY observed_at DESC LIMIT 1
            """,
            (change_id, version, from_time, through_time),
        ).fetchone()
    if row is None:
        return None
    return Observation(
        row["observed_at"], Metrics(**json.loads(row["baseline"])), Metrics(**json.loads(row["candidate"]))
    )
