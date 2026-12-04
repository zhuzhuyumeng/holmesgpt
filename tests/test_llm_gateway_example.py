import json
from pathlib import Path

from fastapi.testclient import TestClient
import pytest
import responses

from examples.llm_gateway import demo, diagnosis, replay, store


END = 1_800_000_000


@pytest.fixture
def database(tmp_path: Path) -> Path:
    database = tmp_path / "gateway.sqlite"
    store.initialize(database)
    demo.seed(database, END)
    return database


def test_monitor_detects_both_rate_limits_and_deduplicates(database: Path) -> None:
    assert store.scan(database, END) == [1, 2]
    assert store.scan(database, END + 30) == []
    assert [item["route_id"] for item in store.incidents(database)] == ["route-a", "route-b"]

    upstream = store.route_metrics(database, "route-a", END - 300, END)
    assert (
        upstream["requests"],
        upstream["client_successes"],
        upstream["upstream_attempts"],
        upstream["upstream_429"],
        upstream["gateway_429"],
    ) == (100, 100, 130, 30, 0)

    local = store.route_metrics(database, "route-b", END - 300, END)
    assert (local["requests"], local["upstream_attempts"], local["upstream_429"], local["gateway_429"]) == (
        100,
        70,
        0,
        30,
    )


def test_gateway_http_tools_return_request_level_evidence(database: Path) -> None:
    with TestClient(demo.create_app(database)) as client:
        for route in ("route-a", "route-b"):
            metrics = client.get(
                "/ops/route-metrics",
                params={"route_id": route, "window_start": END - 300, "window_end": END},
            )
            assert metrics.status_code == 200
            request_id = metrics.json()["sample_request_ids"][0]
            response = client.get("/ops/request-trace", params={"request_id": request_id})
            assert response.status_code == 200
            trace = response.json()
            if route == "route-a":
                assert trace["client_status"] == 200
                assert [(item["provider"], item["status"]) for item in trace["attempts"]] == [
                    ("provider-a", 429),
                    ("provider-b", 200),
                ]
            else:
                assert trace["client_status"] == 429
                assert trace["gateway_rate_limited"] == 1
                assert trace["attempts"] == []

        assert client.get("/ops/request-trace", params={"request_id": "missing"}).status_code == 404
        invalid_window = client.get(
            "/ops/route-metrics",
            params={"route_id": "route-a", "window_start": END, "window_end": END},
        )
        assert invalid_window.status_code == 422


@responses.activate
def test_monitor_dispatches_and_stores_structured_holmes_reports(database: Path) -> None:
    assert store.scan(database, END) == [1, 2]
    cases = {
        "route-a": ("upstream_rate_limit", "route-a-000"),
        "route-b": ("gateway_rate_limit", "route-b-000"),
    }
    requests_seen = []

    def chat(request):
        payload = json.loads(request.body)
        assert payload["stream"] is False
        assert payload["response_format"]["type"] == "json_schema"
        route = next(route for route in cases if f'"route_id": "{route}"' in payload["ask"])
        requests_seen.append(route)
        cause, evidence = cases[route]
        result = {
            "cause": cause,
            "evidence_request_ids": [evidence],
            "summary": "Identified the source using the trace.",
            "next_step": "Check the limiting quota.",
        }
        return 200, {"Content-Type": "application/json"}, json.dumps({"analysis": json.dumps(result)})

    responses.add_callback(responses.POST, "http://holmes.test/api/chat", callback=chat)
    assert diagnosis.investigate_pending(database, "http://holmes.test", prefer_rules=False, now=END) == {
        "investigations_completed": [1, 2],
        "investigation_errors": [],
    }
    assert diagnosis.investigate_pending(database, "http://holmes.test", prefer_rules=False, now=END)[
        "investigations_completed"
    ] == []
    assert requests_seen == ["route-a", "route-b"]
    assert [item["report"]["cause"] for item in store.incidents(database)] == [
        "upstream_rate_limit",
        "gateway_rate_limit",
    ]


@responses.activate
def test_holmes_error_is_saved_for_retry(database: Path) -> None:
    store.scan(database, END)
    responses.post(
        "http://holmes.test/api/chat", status=500, json={"detail": "Model unavailable"}
    )

    result = diagnosis.investigate_pending(database, "http://holmes.test", prefer_rules=False, now=END)
    assert result["investigations_completed"] == []
    assert len(result["investigation_errors"]) == 2
    assert "Model unavailable" in store.incidents(database)[0]["last_error"]
    assert store.claim(database, END + 29, lease_seconds=120) is None
    assert store.claim(database, END + 30, lease_seconds=120) is not None


@responses.activate
def test_known_causes_skip_holmes_but_mixed_evidence_uses_it(database: Path) -> None:
    with store.connect(database) as connection:
        connection.executemany(
            """
            INSERT INTO gateway_requests (request_id, route_id, finished_at, client_status, gateway_rate_limited)
            VALUES (?, 'route-a', ?, 429, 1)
            """,
            ((f"local-{number}", END - 1) for number in range(20)),
        )
    assert store.scan(database, END) == [1, 2]
    responses.post("http://holmes.test/api/chat", json={"analysis": {
        "cause": "mixed_rate_limits", "evidence_request_ids": ["route-a-000", "local-0"],
        "summary": "Both rate limits are present", "next_step": "Check both quotas",
    }})

    result = diagnosis.investigate_pending(database, "http://holmes.test", now=END)
    assert result == {"investigations_completed": [1], "investigations_rule_based": [2], "investigation_errors": []}
    assert len(responses.calls) == 1
    reports = [row["report"] for row in store.incidents(database)]
    assert [item["cause"] for item in reports] == ["mixed_rate_limits", "gateway_rate_limit"]
    assert reports[1]["evidence_request_ids"]


@responses.activate
def test_both_clear_429_alerts_complete_without_contacting_holmes(database: Path) -> None:
    assert store.scan(database, END) == [1, 2]
    result = diagnosis.investigate_pending(database, "http://holmes.test", now=END)
    assert result == {"investigations_completed": [], "investigations_rule_based": [1, 2], "investigation_errors": []}
    assert len(responses.calls) == 0
    for incident in store.incidents(database):
        report = incident["report"]
        assert report["diagnosis_mode"] == "rules" and report["evidence_request_ids"]


@pytest.mark.parametrize(
    ("cause", "request_id", "message"),
    [
        ("gateway_rate_limit", "route-a-000", "Trace evidence does not support"),
        ("upstream_rate_limit", "route-b-000", "outside the incident evidence"),
        ("upstream_rate_limit", "missing", "outside the incident evidence"),
    ],
)
def test_rejects_unsupported_cause_and_evidence(
    database: Path, cause: str, request_id: str, message: str
) -> None:
    store.scan(database, END)
    incident = store.claim(database, END, lease_seconds=120)
    assert incident is not None
    report = diagnosis.Diagnosis.model_validate(
        dict(cause=cause, evidence_request_ids=[request_id], summary="Cause", next_step="Check quotas")
    )
    with pytest.raises(ValueError, match=message):
        diagnosis.validate_evidence(database, incident, report)


def test_reclaim_after_lease_expiry_fences_old_worker(database: Path) -> None:
    store.scan(database, END)
    first = store.claim(database, END, lease_seconds=120)
    second = store.claim(database, END, lease_seconds=120)
    assert first is not None and second is not None
    assert store.claim(database, END + 119, lease_seconds=120) is None
    assert not store.finish(database, first, {"cause": "stale"}, now=END + 120)
    assert not store.release(database, first, END + 150, "stale retry", now=END + 120)
    assert store.incidents(database)[0]["report"] is None

    reclaimed = store.claim(database, END + 120, lease_seconds=120)
    assert reclaimed is not None and reclaimed["id"] == first["id"]
    assert reclaimed["claim_token"] != first["claim_token"]
    assert store.finish(database, first, {"cause": "stale"}, now=END + 120) is False
    assert store.finish(database, reclaimed, {"cause": "upstream_rate_limit"}, now=END + 120) is True
    assert store.incidents(database)[0]["report"] == {"cause": "upstream_rate_limit"}


def test_replay_compares_capacity_cost_and_client_results() -> None:
    balanced = replay.compare(weight_a=40, cost_budget=165)
    for name, expected in (
        ("baseline", (100, 130, 30, 210, 150)),
        ("candidate", (100, 100, 0, 160, 160)),
    ):
        result = balanced[name]
        assert tuple(result[field] for field in (
            "successful_requests", "upstream_attempts", "upstream_429", "p95_success_ms", "cost_units"
        )) == expected
    assert balanced["eligible_for_review"] is True

    all_to_b = replay.compare(weight_a=0, cost_budget=200)
    assert all_to_b["candidate"]["successful_requests"] == 100
    assert all_to_b["gates"]["capacity_headroom"] is False
    assert all_to_b["eligible_for_review"] is False

    tighter_budget = replay.compare(weight_a=40, cost_budget=155)
    assert tighter_budget["gates"]["within_cost_budget"] is False
    assert tighter_budget["eligible_for_review"] is False
