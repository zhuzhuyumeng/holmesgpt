import json
import os
from pathlib import Path
import signal
import subprocess
import sys

import pytest

from examples.llm_gateway import control, demo, diagnosis, rollout, store


NOW = 1_800_000_000
PROJECT = "project-a"
ROUTE = "shared-route"
Databases = tuple[Path, Path]


@pytest.fixture
def databases(tmp_path: Path) -> Databases:
    database = tmp_path / "operations.sqlite"
    control_db = tmp_path / "gateway.sqlite"
    store.initialize(database)
    control.initialize(control_db)
    demo.seed(database, NOW, multi_project=True)
    assert store.scan(database, NOW) == [1, 2]
    for _ in range(2):
        incident = store.claim(database, NOW, lease_seconds=120)
        assert incident is not None
        report = diagnosis.rules_report(database, incident, "Test diagnosis")
        assert store.finish(database, incident, report, now=NOW)
    return database, control_db


@pytest.mark.parametrize(
    ("scenario", "status", "weight"),
    [("healthy", "promoted", 40), ("regression", "rolled_back", 80), ("timeout", "rolled_back", 80)],
)
def test_cli_rehearses_complete_rollout(scenario: str, status: str, weight: int) -> None:
    process = subprocess.run(
        [sys.executable, "-m", "examples.llm_gateway", "rollout", "demo", "--scenario", scenario],
        capture_output=True, text=True, check=True, timeout=20,
    )
    result = json.loads(process.stdout)
    assert result["states"][:2] == ["pending", "observing"]
    assert result["states"][-1] == status
    assert result["canary"] == {"percent": 10, "version": 2}
    assert result["final_route"]["version"] == 3
    assert result["final_route"]["weight_a"] == weight
    assert result["final_route"]["canary_id"] is None


def test_projects_share_route_name_but_only_upstream_fault_rolls_out(databases: Databases) -> None:
    database, control_db = databases
    control.set_up_route(control_db, PROJECT, ROUTE)
    control.set_up_route(control_db, "project-b", ROUTE)
    changes = rollout.run_once(database, control_db, NOW)
    assert [(row["project_id"], row["incident_id"], row["status"]) for row in changes] == [
        (PROJECT, 1, "observing"),
    ]
    assert rollout.plan(database, control_db, 1, now=NOW)["id"] == changes[0]["id"]
    with pytest.raises(rollout.IneligibleIncident, match="upstream-only"):
        rollout.plan(database, control_db, 2, now=NOW)
    active = control.route(control_db, PROJECT, ROUTE)
    other = control.route(control_db, "project-b", ROUTE)
    weights = [active.weight_for_request(f"request-{index}", NOW + 1) for index in range(10_000)]
    assert 850 <= weights.count(40) <= 1_150
    assert other.version == 1 and other.weight_for_request("request-0", NOW + 1) == 80
    canary = weights.index(40)
    assert active.weight_for_request(f"request-{canary}", NOW + control.CANARY_SECONDS) == 80


def test_replay_cost_gate_blocks_before_configuration_mutation(databases: Databases) -> None:
    database, control_db = databases
    control.set_up_route(control_db, PROJECT, ROUTE, cost_budget=155)
    change = rollout.run_once(database, control_db, NOW)[0]
    assert change["status"] == "blocked"
    assert "within_cost_budget" in change["reason"]
    assert control.route(control_db, PROJECT, ROUTE).version == 1
    assert control.receipt(control_db, change["id"], "start") is None


def test_day_old_evidence_cannot_start_canary(databases: Databases) -> None:
    database, control_db = databases
    control.set_up_route(control_db, PROJECT, ROUTE)
    tomorrow = NOW + 86_400
    assert store.scan(database, tomorrow) == []
    with pytest.raises(rollout.IneligibleIncident, match="Recent traffic"):
        rollout.plan(database, control_db, 1, now=tomorrow)
    assert rollout.run_once(database, control_db, tomorrow) == []
    assert control.route(control_db, PROJECT, ROUTE).version == 1


def test_pending_rollout_rechecks_evidence_before_first_write(databases: Databases) -> None:
    database, control_db = databases
    control.set_up_route(control_db, PROJECT, ROUTE)
    pending = rollout.plan(database, control_db, 1, now=NOW)
    change = rollout.run_once(database, control_db, NOW + rollout.MAX_EVIDENCE_AGE)[0]
    assert change["id"] == pending["id"] and change["status"] == "blocked"
    assert control.receipt(control_db, pending["id"], "start") is None
    assert control.route(control_db, PROJECT, ROUTE).version == 1


def test_idle_worker_does_not_deserialize_completed_history(databases: Databases) -> None:
    database, control_db = databases
    control.set_up_route(control_db, PROJECT, ROUTE, cost_budget=155)
    terminal = rollout.run_once(database, control_db, NOW)[0]
    assert terminal["status"] == "blocked"
    with store.connect(database) as connection:
        connection.execute("UPDATE gateway_rollouts SET replay = 'old payload' WHERE id = ?", (terminal["id"],))
    assert rollout.run_once(database, control_db, NOW + 5) == []


def test_missing_or_small_observation_never_promotes(databases: Databases) -> None:
    database, control_db = databases
    control.set_up_route(control_db, PROJECT, ROUTE)
    change = rollout.run_once(database, control_db, NOW)[0]
    control.capture_probe(control_db, PROJECT, ROUTE, NOW + 1, samples=49)
    rollout.step(database, control_db, change["id"], NOW + 1)
    assert rollout.list_changes(database)[0]["status"] == "observing"
    rollout.step(database, control_db, change["id"], NOW + control.CANARY_SECONDS)
    rollout.step(database, control_db, change["id"], NOW + control.CANARY_SECONDS + 1)
    final = rollout.list_changes(database)[0]
    assert final["status"] == "rolled_back" and "deadline" in final["reason"]
    assert control.receipt(control_db, change["id"], "promote") is None


def test_new_regression_invalidates_a_previous_promotion_decision(databases: Databases) -> None:
    database, control_db = databases
    control.set_up_route(control_db, PROJECT, ROUTE)
    change = rollout.run_once(database, control_db, NOW)[0]
    control.capture_probe(control_db, PROJECT, ROUTE, NOW + 1)
    rollout.step(database, control_db, change["id"], NOW + 1)
    assert rollout.list_changes(database)[0]["status"] == "promoting"

    control.capture_probe(control_db, PROJECT, ROUTE, NOW + 2, regression=True)
    rollout.step(database, control_db, change["id"], NOW + 2)
    assert rollout.list_changes(database)[0]["status"] == "observing"
    rollout.step(database, control_db, change["id"], NOW + 2)
    assert rollout.list_changes(database)[0]["status"] == "rolling_back"
    rollout.step(database, control_db, change["id"], NOW + 3)
    assert rollout.list_changes(database)[0]["status"] == "rolled_back"
    assert control.receipt(control_db, change["id"], "promote") is None


def test_gateway_clock_rejects_promotion_after_the_deadline(
    databases: Databases, monkeypatch: pytest.MonkeyPatch
) -> None:
    database, control_db = databases
    control.set_up_route(control_db, PROJECT, ROUTE)
    change = rollout.run_once(database, control_db, NOW)[0]
    control.capture_probe(control_db, PROJECT, ROUTE, NOW + 119)
    rollout.step(database, control_db, change["id"], NOW + 119)
    assert rollout.list_changes(database)[0]["status"] == "promoting"
    monkeypatch.setattr(rollout, "time", lambda: NOW + 119)
    monkeypatch.setattr(control, "time", lambda: NOW + 120)
    rollout.step(database, control_db, change["id"])
    assert rollout.list_changes(database)[0]["status"] == "rolling_back"
    rollout.step(database, control_db, change["id"], NOW + 121)
    assert control.route(control_db, PROJECT, ROUTE).weight_a == 80
    assert rollout.list_changes(database)[0]["status"] == "rolled_back"


@pytest.mark.parametrize("phase", ["pending", "observing", "promoting"])
def test_resolved_incident_stops_an_uncommitted_rollout(databases: Databases, phase: str) -> None:
    database, control_db = databases
    control.set_up_route(control_db, PROJECT, ROUTE)
    change = rollout.plan(database, control_db, 1, now=NOW)
    if phase != "pending":
        rollout.step(database, control_db, change["id"], NOW)
    if phase == "promoting":
        control.capture_probe(control_db, PROJECT, ROUTE, NOW + 1)
        rollout.step(database, control_db, change["id"], NOW + 1)
    assert rollout.list_changes(database)[0]["status"] == phase

    with store.connect(database) as connection:
        connection.execute("UPDATE gateway_incidents SET resolved_at = ? WHERE id = 1", (NOW + 2,))
    rollout.step(database, control_db, change["id"], NOW + 2)
    rollout.step(database, control_db, change["id"], NOW + 3)
    final = rollout.list_changes(database)[0]
    assert final["status"] == ("blocked" if phase == "pending" else "rolled_back")
    assert "incident resolved" in final["reason"]
    current = control.route(control_db, PROJECT, ROUTE)
    assert current.version == (1 if phase == "pending" else 3)
    assert current.weight_a == 80 and current.canary_id is None


def test_worker_resuming_after_takeover_cannot_start_a_canary(
    databases: Databases, monkeypatch: pytest.MonkeyPatch
) -> None:
    database, control_db = databases
    control.set_up_route(control_db, PROJECT, ROUTE)
    change = rollout.plan(database, control_db, 1, now=NOW)
    original_apply = control.apply
    resumed_at = NOW + 16

    def delayed_apply(*args, **kwargs) -> control.Receipt:
        with store.connect(database) as connection:
            connection.execute("UPDATE gateway_incidents SET resolved_at = ? WHERE id = 1", (resumed_at,))
        rollout.step(database, control_db, change["id"], resumed_at)
        assert rollout.list_changes(database)[0]["status"] == "blocked"
        return original_apply(*args, **kwargs)

    monkeypatch.setattr(control, "apply", delayed_apply)
    monkeypatch.setattr(rollout, "time", lambda: NOW)
    monkeypatch.setattr(control, "time", lambda: resumed_at)
    rollout.step(database, control_db, change["id"])
    assert rollout.list_changes(database)[0]["status"] == "blocked"
    assert control.route(control_db, PROJECT, ROUTE).version == 1
    assert control.receipt(control_db, change["id"], "start") is None


@pytest.mark.parametrize("during_canary", [False, True])
def test_later_manual_configuration_is_never_overwritten(databases: Databases, during_canary: bool) -> None:
    database, control_db = databases
    control.set_up_route(control_db, PROJECT, ROUTE)
    change = rollout.plan(database, control_db, 1, now=NOW)
    if during_canary:
        rollout.step(database, control_db, change["id"], NOW)
        control.capture_probe(control_db, PROJECT, ROUTE, NOW + 1, regression=True)
        rollout.step(database, control_db, change["id"], NOW + 1)
        assert rollout.list_changes(database)[0]["status"] == "rolling_back"

    with store.connect(control_db) as connection:
        connection.execute(
            """
            UPDATE route_configurations SET version = version + 1, weight_a = 65,
                canary_id = NULL, canary_weight_a = NULL, canary_expires_at = NULL
            WHERE project_id = ? AND route_id = ?
            """,
            (PROJECT, ROUTE),
        )
    manual = control.route(control_db, PROJECT, ROUTE)
    rollout.step(database, control_db, change["id"], NOW + 2)
    final = rollout.list_changes(database)[0]
    assert final["status"] == "blocked" and "version" in final["reason"]
    assert control.route(control_db, PROJECT, ROUTE) == manual


WORKER_CRASH_AFTER_WRITE = """
import os
from pathlib import Path
import signal
import sys
from examples.llm_gateway import control, rollout

apply = control.apply

def apply_then_crash(*args, **kwargs):
    apply(*args, **kwargs)
    os.kill(os.getpid(), signal.SIGKILL)

control.apply = apply_then_crash
rollout.step(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3], int(sys.argv[4]))
"""


@pytest.mark.skipif(os.name != "posix", reason="This rehearsal injects SIGKILL after the write")
@pytest.mark.parametrize(
    ("operation", "original_state", "expected_state", "version", "weight_a"),
    [("start", "pending", "observing", 2, 80),
     ("promote", "promoting", "promoted", 3, 40),
     ("rollback", "rolling_back", "rolled_back", 3, 80)],
)
def test_worker_kill_after_config_commit_reuses_receipt(
    databases: Databases, operation: control.Operation, original_state: str,
    expected_state: str, version: int, weight_a: int,
) -> None:
    database, control_db = databases
    control.set_up_route(control_db, PROJECT, ROUTE)
    change = rollout.plan(database, control_db, 1, now=NOW)
    stopped_at = NOW
    if operation != "start":
        rollout.step(database, control_db, change["id"], NOW)
        control.capture_probe(control_db, PROJECT, ROUTE, NOW + 1, regression=operation == "rollback")
        rollout.step(database, control_db, change["id"], NOW + 1)
        stopped_at = NOW + 2

    crashed = subprocess.run(
        [sys.executable, "-c", WORKER_CRASH_AFTER_WRITE, str(database), str(control_db),
         change["id"], str(stopped_at)],
        capture_output=True, text=True, timeout=20,
    )
    assert crashed.returncode == -signal.SIGKILL, crashed.stderr
    receipt = control.receipt(control_db, change["id"], operation)
    assert receipt == control.Receipt(version, stopped_at)
    assert control.route(control_db, PROJECT, ROUTE).version == version
    assert rollout.list_changes(database)[0]["status"] == original_state

    rollout.step(database, control_db, change["id"], stopped_at + 1)
    assert rollout.list_changes(database)[0]["status"] == original_state
    recovered_at = NOW + control.CANARY_SECONDS + 1 if operation == "promote" else stopped_at + 15
    rollout.step(database, control_db, change["id"], recovered_at)
    assert rollout.list_changes(database)[0]["status"] == expected_state
    assert control.receipt(control_db, change["id"], operation) == receipt
    final_route = control.route(control_db, PROJECT, ROUTE)
    assert final_route.version == version and final_route.weight_a == weight_a
