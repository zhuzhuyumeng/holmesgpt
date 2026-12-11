from pathlib import Path

from fastapi.testclient import TestClient
import pytest
import responses

from examples.llm_gateway import control, demo, diagnosis, oncall, rollout, store


END = 1_800_000_000
TELEMETRY_URL = "/ops/telemetry/requests"
AUTH = {"Authorization": "Bearer fixture-telemetry"}


def _samples(kind: str, end: int, *, n: int = 100) -> list[dict]:
    requests = []
    for index in range(n):
        sample = {
            "project_id": "project-a", "route_id": "chat", "request_id": f"{end}-{index}",
            "finished_at": end - 1 - index, "client_status": 200,
            "attempts": [{"provider": "upstream-a", "status": 200}],
        }
        if kind == "upstream_5xx":
            sample["client_status"] = 503
            sample["attempts"] = [{"provider": "upstream-a", "status": 503}]
        elif kind == "upstream_timeout":
            sample["client_status"] = 504
            sample["attempts"] = [{"provider": "upstream-a", "error_type": "timeout"}]
        elif kind == "high_ttft":
            sample["ttft_ms"] = 2400
        elif kind == "retry_amplification":
            sample["attempts"].insert(0, {"provider": "upstream-b", "error_type": "connection_error"})
        elif kind == "healthy":
            sample["ttft_ms"] = 100
        requests.append(sample)
    return requests


@pytest.mark.parametrize("kind", ["upstream_5xx", "upstream_timeout", "high_ttft", "retry_amplification"])
@responses.activate
def test_ingested_fault_can_be_diagnosed_notified_and_resolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    monkeypatch.setenv("GATEWAY_TELEMETRY_TOKEN", "fixture-telemetry")
    database = tmp_path / "gateway.sqlite"
    control_db = tmp_path / "control.sqlite"
    store.initialize(database)
    control.initialize(control_db)
    control.set_up_route(control_db, "project-a", "chat")

    with TestClient(demo.create_app(database)) as client:
        batch = {"requests": _samples(kind, END)}
        assert client.post(TELEMETRY_URL, json=batch, headers=AUTH).json() == {"requests_added": 100}
        assert client.post(TELEMETRY_URL, json=batch, headers=AUTH).json() == {"requests_added": 0}
        assert store.scan(database, END) == [1]
        assert store.scan(database, END + 1) == []
        notice = oncall.claim(database, END)
        assert notice is not None and notice["kind"] == kind

        result = diagnosis.investigate_pending(database, "http://holmes.test", now=END)
        assert result["investigations_rule_based"] == [1]
        assert not responses.calls
        incident = store.incidents(database)[0]
        report = incident["report"]
        assert report["cause"] == kind and report["evidence_request_ids"]
        assert diagnosis.evidence_sources(database, incident, report["evidence_request_ids"]) == {kind}
        assert rollout.run_once(database, control_db, END) == []
        assert control.route(control_db, "project-a", "chat").version == 1

        if kind == "high_ttft":
            batch = {"requests": _samples("no-timing", END + 300)}
            assert client.post(TELEMETRY_URL, json=batch, headers=AUTH).is_success
            assert store.scan(database, END + 300) == []
            assert store.incidents(database)[0]["resolved_at"] is None
        recovery = END + 600
        assert client.post(TELEMETRY_URL, json={"requests": _samples("healthy", recovery)}, headers=AUTH).is_success
        assert store.scan(database, recovery) == []
        assert store.incidents(database)[0]["resolved_at"] == recovery


def test_two_signals_can_have_separate_incidents_on_the_same_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GATEWAY_TELEMETRY_TOKEN", "fixture-telemetry")
    database = tmp_path / "gateway.sqlite"
    store.initialize(database)
    with TestClient(demo.create_app(database)) as client:
        batch = _samples("upstream_5xx", END, n=50) + _samples("upstream_timeout", END - 50, n=50)
        assert client.post(TELEMETRY_URL, json={"requests": batch}, headers=AUTH).is_success
    assert store.scan(database, END) == [1, 2]
    assert [row["kind"] for row in store.incidents(database)] == ["upstream_5xx", "upstream_timeout"]


def test_telemetry_is_authenticated_idempotent_and_atomic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GATEWAY_TELEMETRY_TOKEN", "fixture-telemetry")
    database = tmp_path / "gateway.sqlite"
    store.initialize(database)
    sample = _samples("healthy", END, n=1)[0]
    with TestClient(demo.create_app(database)) as client:
        batch = {"requests": [sample]}
        assert client.post(TELEMETRY_URL, json=batch).status_code == 401
        assert client.post(TELEMETRY_URL, json=batch, headers=AUTH).json() == {"requests_added": 1}
        assert client.post(TELEMETRY_URL, json=batch, headers=AUTH).json() == {"requests_added": 0}
        replacement = {**sample, "attempts": [{"provider": "other", "status": 200}]}
        new = {**sample, "request_id": "new"}
        assert client.post(TELEMETRY_URL, json={"requests": [new, replacement]}, headers=AUTH).status_code == 409
        second_project = {**sample, "project_id": "project-b"}
        assert client.post(TELEMETRY_URL, json={"requests": [second_project]}, headers=AUTH).json() == {"requests_added": 1}
    assert store.request_trace(database, "new", project_id="project-a") is None
    for project in ("project-a", "project-b"):
        trace = store.request_trace(database, sample["request_id"], project_id=project)
        assert trace is not None and trace["attempts"][0]["provider"] == "upstream-a"
