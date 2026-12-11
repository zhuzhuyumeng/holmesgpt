from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import signal
import socket
import sqlite3
import subprocess
import sys
from threading import Event, Thread
from time import monotonic, sleep, time

import pytest
import requests

from examples.llm_gateway import alerts, budget, control, demo, diagnosis, rollout, store, watchdog


NOW = 1_800_000_000


def test_daily_metrics_charge_only_the_current_utc_day_and_scope_by_project(tmp_path: Path) -> None:
    database = tmp_path / "operations.sqlite"
    start = NOW - NOW % budget.SECONDS_PER_DAY
    store.initialize(database)
    demo.seed(database, start - 10, multi_project=True)
    store.scan(database, start - 10)

    first = store.claim(database, start - 1, lease_seconds=120)
    assert first is not None and first["project_id"] == "project-a"
    token = first["claim_token"]
    budget.set_limits(database, "project-a", budget.Limits(daily_tokens=100))
    budget.reserve(database, token, "yesterday", "fixture", 30, 10, start - 1)
    budget.reserve(database, token, "today-settled", "fixture", 30, 10, start)
    budget.settle(database, token, "today-settled", 35)
    budget.reserve(database, token, "today-reserved", "fixture", 45, 10, start + 1)

    second = store.claim(database, start, lease_seconds=120)
    assert second is not None and second["project_id"] == "project-b"
    budget.reserve(database, second["claim_token"], "b", "fixture", 10, 5, start)
    metrics = watchdog.operations_metrics(database, now=start + 11)
    assert 'gateway_ops_daily_model_tokens{project_id="project-a",state="used"} 35\n' in metrics
    assert 'gateway_ops_daily_model_tokens{project_id="project-a",state="reserved"} 55\n' in metrics
    assert 'gateway_ops_daily_model_tokens{project_id="project-b",state="reserved"} 15\n' in metrics
    assert 'gateway_ops_daily_model_limit_tokens{project_id="project-a"} 100\n' in metrics
    assert 'gateway_ops_daily_model_limit_tokens{project_id="project-b"} 150000\n' in metrics
    assert 'gateway_ops_oldest_pending_seconds{project_id="project-a",stage="diagnosis"} 21\n' in metrics
    assert 'gateway_ops_pending_items{project_id="project-b",stage="oncall"} 1\n' in metrics


def test_backlog_uses_original_webhook_receipt_time(tmp_path: Path) -> None:
    database = tmp_path / "operations.sqlite"
    store.initialize(database)
    project = 'team"a\\b\n'
    webhook = alerts.AlertmanagerWebhook.model_validate({"alerts": [{
        "status": "firing",
        "labels": {"alertname": "GatewayRateLimit", "project_id": project, "route_id": "route"},
        "fingerprint": "test-fingerprint",
        "startsAt": datetime.fromtimestamp(NOW - 3_600, timezone.utc).isoformat(),
    }]})
    assert alerts.ingest(database, webhook, NOW) == [1]
    assert alerts.ingest(database, webhook, NOW + 200) == []
    metrics = watchdog.operations_metrics(database, now=NOW + 201)
    assert r'gateway_ops_oldest_pending_seconds{project_id="team\"a\\b\n",stage="diagnosis"} 201' in metrics


def test_watchdog_detects_expired_canary_reconciliation(tmp_path: Path) -> None:
    database = tmp_path / "operations.sqlite"
    control_db = tmp_path / "gateway.sqlite"
    store.initialize(database)
    control.initialize(control_db)
    demo.seed(database, NOW, multi_project=True)
    store.scan(database, NOW)
    record = store.claim(database, NOW, lease_seconds=120)
    assert record is not None
    assert store.finish(database, record, diagnosis.rules_report(database, record, "Test"), now=NOW)
    control.set_up_route(control_db, "project-a", "shared-route")
    assert rollout.run_once(database, control_db, NOW)[0]["status"] == "observing"

    deadline = NOW + control.CANARY_SECONDS
    assert 'gateway_ops_expired_canaries{' not in watchdog.operations_metrics(database, now=deadline - 1)
    assert 'gateway_ops_expired_canaries{project_id="project-a"} 1\n' in watchdog.operations_metrics(
        database, now=deadline
    )
    rollout.run_once(database, control_db, deadline)
    rollout.run_once(database, control_db, deadline + 1)
    assert 'gateway_ops_expired_canaries{' not in watchdog.operations_metrics(database, now=deadline + 1)


def test_watchdog_detects_missing_and_locked_store_without_creating_files(tmp_path: Path) -> None:
    database = tmp_path / "operations #1.sqlite"
    assert "gateway_ops_store_up 0\n" in watchdog.operations_metrics(database)
    assert not database.exists()
    store.initialize(database)
    assert "gateway_ops_store_up 1\n" in watchdog.operations_metrics(database)
    with store.connect(database) as writer:
        writer.execute("BEGIN EXCLUSIVE")
        assert "gateway_ops_store_up 0\n" in watchdog.operations_metrics(database)
    with store.connect(database, read_only=True) as connection:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            connection.execute("DELETE FROM gateway_incidents")
    assert "gateway_ops_store_up 1\n" in watchdog.operations_metrics(database)


def test_restart_cannot_replace_a_missing_database(tmp_path: Path) -> None:
    database = tmp_path / "operations.sqlite"
    control_db = tmp_path / "gateway.sqlite"
    store.initialize(database)
    control.initialize(control_db)
    demo.seed(database, NOW, multi_project=True)
    assert store.scan(database, NOW) == [1, 2]
    backup = database.rename(tmp_path / "operations.offline")

    base = [sys.executable, "-m", "examples.llm_gateway", "--db", str(database), "--existing-db"]
    result = subprocess.run([*base, "monitor", "--once"], capture_output=True, text=True, timeout=10)
    assert result.returncode != 0 and not database.exists()
    with pytest.raises(sqlite3.OperationalError, match="unable to open"):
        store.scan(database, NOW)
    assert not database.exists()
    assert "gateway_ops_store_up 0\n" in watchdog.operations_metrics(database)

    backup.rename(database)
    control_db.unlink()
    result = subprocess.run(
        [*base, "rollout", "--control-db", str(control_db), "run", "--once"],
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode != 0 and not control_db.exists()
    assert [item["id"] for item in store.incidents(database)] == [1, 2]


def _port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


@contextmanager
def _process(database: Path, *arguments: str) -> Iterator[subprocess.Popen[bytes]]:
    command = [sys.executable, "-m", "examples.llm_gateway", "--db", str(database), *arguments]
    with subprocess.Popen(command, stdout=subprocess.DEVNULL) as process:
        try:
            yield process
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)


def _wait_for(predicate: Callable[[], bool], message: str) -> None:
    limit = monotonic() + 10
    while monotonic() < limit:
        try:
            if predicate():
                return
        except requests.RequestException:
            pass
        sleep(0.05)
    pytest.fail(message)


def _get_metrics(port: int) -> str:
    response = requests.get(f"http://127.0.0.1:{port}/metrics", timeout=2)
    response.raise_for_status()
    return response.text


@pytest.mark.skipif(os.name != "posix", reason="This drill sends SIGKILL to a worker process")
def test_watchdog_stays_live_during_worker_loss_and_replacement(tmp_path: Path) -> None:
    database = tmp_path / "operations.sqlite"
    now = int(time())
    store.initialize(database)
    demo.seed(database, now, multi_project=True)
    store.scan(database, now)
    first_request = Event()
    release_request = Event()

    class HolmesHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers["Content-Length"])
            question = json.loads(self.rfile.read(length))["ask"]
            incident, _ = json.JSONDecoder().raw_decode(question.split("Incident: ", 1)[1])
            if not first_request.is_set():
                first_request.set()
                release_request.wait(timeout=15)
                return
            cause = "upstream_rate_limit" if incident["project_id"] == "project-a" else "gateway_rate_limit"
            body = json.dumps({"analysis": {
                "cause": cause, "evidence_request_ids": ["shared-route-000"],
                "summary": "Fixture diagnosis", "next_step": "Review quota",
            }}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), HolmesHandler) as holmes:
        server = Thread(target=holmes.serve_forever, daemon=True)
        server.start()
        try:
            holmes_url = f"http://127.0.0.1:{holmes.server_port}"
            watchdog_port = _port()
            worker = ("worker", "--interval", "1", "--holmes-first", "--holmes-url", holmes_url)
            with _process(database, "watchdog", "--port", str(watchdog_port)):
                _wait_for(lambda: "gateway_ops_store_up 1\n" in _get_metrics(watchdog_port), "watchdog did not start")
                worker_port = _port()
                with _process(database, *worker, "--metrics-port", str(worker_port)) as failed:
                    assert first_request.wait(timeout=10)
                    assert "gateway_agent_progress_age_seconds" in _get_metrics(worker_port)
                    failed.send_signal(signal.SIGKILL)
                    assert failed.wait(timeout=5) == -signal.SIGKILL
                with pytest.raises(requests.ConnectionError):
                    _get_metrics(worker_port)
                metrics = _get_metrics(watchdog_port)
                assert 'gateway_ops_pending_items{project_id="project-a",stage="diagnosis"} 1\n' in metrics
                assert "gateway_ops_store_up 1\n" in metrics

                with _process(database, *worker, "--metrics-port", str(worker_port)):
                    def report_exists(project_id: str) -> bool:
                        return any(row["project_id"] == project_id and row["report"] for row in store.incidents(database))

                    _wait_for(lambda: report_exists("project-b"), "replacement did not handle the other project")
                    assert not report_exists("project-a")
                    with store.connect(database) as connection:
                        connection.execute(
                            "UPDATE gateway_incidents SET lease_until = ? WHERE project_id = 'project-a'",
                            (int(time()) - 1,),
                        )
                    _wait_for(lambda: report_exists("project-a"), "the expired lease was not recovered")
                    assert 'stage="diagnosis"' not in _get_metrics(watchdog_port)
                    assert "gateway_agent_progress_age_seconds" in _get_metrics(worker_port)
        finally:
            release_request.set()
            holmes.shutdown()
            server.join()
