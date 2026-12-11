from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest
import responses

from examples.llm_gateway import budget, demo, diagnosis, oncall, store
from holmes.core.model_budget import INCIDENT_TOKEN_HEADER


END = 1_800_000_000


@pytest.fixture
def multi_db(tmp_path: Path) -> Path:
    database = tmp_path / "gateway.sqlite"
    store.initialize(database)
    demo.seed(database, END, multi_project=True)
    assert store.scan(database, END) == [1, 2]
    return database


def test_same_route_and_request_ids_are_isolated(multi_db: Path, monkeypatch) -> None:
    monkeypatch.setattr(demo, "time", SimpleNamespace(time=lambda: END))
    assert store.scan(multi_db, END + 30) == []
    first = store.claim(multi_db, END, lease_seconds=120)
    second = store.claim(multi_db, END, lease_seconds=120)
    assert first is not None and second is not None
    assert [(row["project_id"], row["route_id"]) for row in store.incidents(multi_db)] == [
        ("project-a", "shared-route"),
        ("project-b", "shared-route"),
    ]

    with TestClient(demo.create_app(multi_db)) as client:
        query = {"request_id": "shared-route-000"}
        for incident, upstream_statuses in ((first, [429, 200]), (second, [])):
            token = {INCIDENT_TOKEN_HEADER: incident["claim_token"]}
            response = client.get("/ops/request-trace", params=query, headers=token)
            assert response.status_code == 200, response.text
            assert response.json()["project_id"] == incident["project_id"]
            assert [attempt["status"] for attempt in response.json()["attempts"]] == upstream_statuses
        metrics = {"route_id": "shared-route", "window_start": END - 300, "window_end": END}
        token_a = {INCIDENT_TOKEN_HEADER: first["claim_token"]}
        assert client.get("/ops/route-metrics", params=metrics, headers=token_a).json()["upstream_attempts"] == 130
        assert client.get("/ops/request-trace", params=query).status_code == 404
        assert client.get(
            "/ops/request-trace", params={**query, "project_id": "project-b"}, headers=token_a
        ).status_code == 403
        assert client.get(
            "/ops/route-metrics", params={**metrics, "window_start": END - 301}, headers=token_a
        ).status_code == 403


@responses.activate
def test_oncall_delivery_runs_without_a_holmes_worker(multi_db: Path, monkeypatch) -> None:
    monkeypatch.setattr(oncall, "time", SimpleNamespace(time=lambda: END))
    url = "http://oncall.test/events"
    responses.post(url, json={}, status=503)
    responses.post(url, json={}, status=200)

    first = oncall.notify_pending(multi_db, url)
    assert len(first["notifications_delivered"]) == len(first["notification_errors"]) == 1
    assert [json.loads(call.request.body)["project_id"] for call in responses.calls] == [
        "project-a", "project-b",
    ]
    first_key = responses.calls[0].request.headers["Idempotency-Key"]
    assert oncall.notify_pending(multi_db, url) == {
        "notifications_delivered": [], "notification_errors": []
    }
    assert budget.usage(multi_db) == []
    assert all(row["report"] is None for row in store.incidents(multi_db))

    monkeypatch.setattr(oncall, "time", SimpleNamespace(time=lambda: END + 30))
    responses.post(url, json={}, status=200)
    assert oncall.notify_pending(multi_db, url)["notifications_delivered"] == [first_key]
    assert responses.calls[-1].request.headers["Idempotency-Key"] == first_key
    assert oncall.notify_pending(multi_db, url)["notifications_delivered"] == []


def test_model_budget_reservations_are_atomic_and_settle_once(multi_db: Path) -> None:
    incident = store.claim(multi_db, END, lease_seconds=120)
    other = store.claim(multi_db, END, lease_seconds=120)
    assert incident is not None and other is not None
    token = incident["claim_token"]
    starting = Barrier(2)

    def reserve(attempt):
        starting.wait()
        try:
            budget.reserve(multi_db, token, attempt, "model-a", 6000, 2000, END)
        except budget.BudgetExhausted:
            return False
        return True

    attempts = ["performance-agent", "capacity-agent"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        allowed = list(pool.map(reserve, attempts))
    assert sum(allowed) == 1
    winner = attempts[allowed.index(True)]
    pending = attempts[allowed.index(False)]
    budget.reserve(multi_db, token, winner, "model-a", 6000, 2000, END)
    assert budget.usage(multi_db)[0]["model_attempts"] == 1

    with pytest.raises(budget.InactiveClaim):
        budget.settle(multi_db, other["claim_token"], winner, 3000)
    budget.settle(multi_db, token, winner, 3000)
    budget.settle(multi_db, token, winner, 3000)
    assert budget.reserve(multi_db, token, pending, "model-a", 6000, 2000, END + 1) == 89
    assert budget.usage(multi_db) == [
        {
            "project_id": "project-a", "incident_id": incident["id"], "model_attempts": 2,
            "used_tokens": 3000, "reserved_tokens": 8000,
        }
    ]


def test_project_daily_budget_and_incident_deadline(multi_db: Path) -> None:
    budget.set_limits(multi_db, "project-a", budget.Limits(daily_tokens=9000))
    with store.connect(multi_db) as connection:
        connection.execute(
            """
            INSERT INTO gateway_incidents (project_id, route_id, window_start, window_end, last_seen_at)
            VALUES ('project-a', 'other-route', ?, ?, ?)
            """,
            (END - 300, END, END),
        )
    allocated = [store.claim(multi_db, END, lease_seconds=120) for _ in range(3)]
    assert all(item is not None for item in allocated)
    first, other_project, same_project = allocated
    budget.reserve(multi_db, first["claim_token"], "first", "model-a", 7000, 1000, END)
    with pytest.raises(budget.BudgetExhausted, match="project daily"):
        budget.reserve(multi_db, same_project["claim_token"], "second", "model-a", 1000, 500, END)
    budget.reserve(multi_db, other_project["claim_token"], "other", "model-a", 1000, 500, END)
    with pytest.raises(budget.BudgetExhausted, match="deadline"):
        budget.reserve(multi_db, other_project["claim_token"], "later", "model-a", 1000, 500, END + 90)


def test_project_round_robin_and_concurrent_claim_limit(tmp_path: Path) -> None:
    database = tmp_path / "queue.sqlite"
    store.initialize(database)
    with store.connect(database) as connection:
        connection.executemany(
            """
            INSERT INTO gateway_incidents (project_id, route_id, window_start, window_end, last_seen_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            ((project, f"route-{i}", END - 300, END, END)
             for i, project in enumerate(["project-a"] * 32 + ["project-b"])),
        )
    first = store.claim(database, END, 120)
    second = store.claim(database, END, 120)
    assert first is not None and second is not None
    assert (first["id"], second["id"]) == (1, 33)

    starting = Barrier(6)

    def take() -> dict | None:
        starting.wait()
        return store.claim(database, END, 120)

    with ThreadPoolExecutor(max_workers=6) as pool:
        concurrent = [job for job in pool.map(lambda _: take(), range(6)) if job is not None]
    assert [job["id"] for job in concurrent] == [2]
    assert store.finish(database, first, {"cause": "insufficient_evidence"}, now=END + 1)
    successor = store.claim(database, END + 1, 120)
    assert successor is not None and successor["id"] == 3


@responses.activate
def test_budget_denial_and_repeated_agent_failure_use_rules(multi_db: Path) -> None:
    now = END
    url = "http://holmes.test/api/chat"

    def chat(request):
        payload = json.loads(request.body)
        assert request.headers.get(INCIDENT_TOKEN_HEADER)
        if '"project_id": "project-a"' in payload["ask"]:
            return 429, {}, json.dumps({"detail": {"code": "model_budget_exhausted"}})
        return 503, {}, json.dumps({"detail": "Holmes unavailable"})

    responses.add_callback(responses.POST, url, callback=chat)
    assert diagnosis.investigate_pending(multi_db, "http://holmes.test", prefer_rules=False, now=now)[
        "investigations_degraded"
    ] == [1]
    now += 30
    assert len(diagnosis.investigate_pending(multi_db, "http://holmes.test", prefer_rules=False, now=now)[
        "investigation_errors"
    ]) == 1
    now += 30
    assert diagnosis.investigate_pending(multi_db, "http://holmes.test", prefer_rules=False, now=now)[
        "investigations_degraded"
    ] == [2]
    reports = [item["report"] for item in store.incidents(multi_db)]
    assert [row["diagnosis_mode"] for row in reports] == ["rules", "rules"]
    assert [row["cause"] for row in reports] == ["upstream_rate_limit", "gateway_rate_limit"]


def test_alertmanager_occurrences_deduplicate_and_do_not_reopen(multi_db: Path, monkeypatch) -> None:
    monkeypatch.setenv("GATEWAY_ALERTMANAGER_TOKEN", "fixture-secret")
    alert = {
        "status": "firing", "fingerprint": "example-fingerprint",
        "startsAt": "2027-01-15T08:00:00.125Z",
        "labels": {"alertname": "GatewayRateLimit", "route_id": "shared-route", "project_id": "project-a"},
    }
    url = "/ops/alerts/alertmanager"
    key = {"Authorization": "Bearer fixture-secret"}
    with TestClient(demo.create_app(multi_db)) as client:
        assert client.post(url, json={"alerts": [alert]}).status_code == 401
        assert client.post(url, headers=key, json={"alerts": [alert]}).json() == {"incidents_created": [3]}
        assert client.post(url, headers=key, json={"alerts": [alert]}).json() == {"incidents_created": []}
        resolved = {**alert, "status": "resolved", "endsAt": "2027-01-15T08:03:00Z"}
        assert client.post(url, headers=key, json={"alerts": [resolved]}).status_code == 200
        assert client.post(url, headers=key, json={"alerts": [alert]}).json() == {"incidents_created": []}
    rows = store.incidents(multi_db)
    assert len(rows) == 3 and rows[-1]["resolved_at"] is not None
    assert rows[0]["resolved_at"] is None


def test_migration_preserves_the_old_requests_and_incident(tmp_path: Path) -> None:
    database = tmp_path / "old.sqlite"
    with store.connect(database, create=True) as connection:
        connection.executescript(
            """
            CREATE TABLE gateway_requests (request_id TEXT PRIMARY KEY, route_id TEXT,
                finished_at INTEGER, client_status INTEGER, gateway_rate_limited INTEGER);
            CREATE INDEX gateway_requests_by_route_time ON gateway_requests (route_id, finished_at);
            CREATE TABLE upstream_attempts (request_id TEXT REFERENCES gateway_requests,
                attempt_number INTEGER, provider TEXT, status INTEGER,
                PRIMARY KEY (request_id, attempt_number));
            CREATE TABLE gateway_incidents (id INTEGER PRIMARY KEY, route_id TEXT,
                window_start INTEGER, window_end INTEGER, last_seen_at INTEGER, resolved_at INTEGER,
                claim_token TEXT, lease_until INTEGER DEFAULT 0, retry_at INTEGER DEFAULT 0,
                report TEXT, last_error TEXT);
            CREATE UNIQUE INDEX one_active_gateway_incident ON gateway_incidents (route_id)
                WHERE resolved_at IS NULL;
            INSERT INTO gateway_requests VALUES ('old-request', 'old-route', 10, 200, 0);
            INSERT INTO upstream_attempts VALUES ('old-request', 1, 'provider-a', 429);
            INSERT INTO gateway_incidents (id, route_id, window_start, window_end, last_seen_at)
                VALUES (42, 'old-route', 0, 20, 20);
            """
        )
    store.initialize(database)
    store.initialize(database)

    trace = store.request_trace(database, "old-request")
    assert trace is not None and trace["attempts"][0]["status"] == 429
    assert store.incidents(database)[0]["project_id"] == store.DEFAULT_PROJECT
    delivery = oncall.claim(database, 30)
    assert delivery is not None and delivery["incident_id"] == 42
    assert oncall.claim(database, 30) is None
