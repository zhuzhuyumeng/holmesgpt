from collections import Counter
import json
from pathlib import Path
import re
import time
from urllib.parse import urlencode, urlsplit

from fastapi.testclient import TestClient
from litellm import ModelResponse, RateLimitError
import pytest
import responses
from tenacity import wait_fixed

from examples.llm_gateway import budget, demo, diagnosis, store
from holmes.config import Config
from holmes.core import llm, llm_rate_limit
from holmes.core.llm import ContextWindowUsage, DefaultLLM
from holmes.core.model_budget import INCIDENT_LEASE_REQUIRED, INCIDENT_TOKEN_HEADER
import server


END = 1_800_000_000
GATEWAY_URL = "http://127.0.0.1:8765"
HOLMES_CONFIG = Path("examples/llm_gateway/holmes.yaml")
MODEL = "openai/gpt-4o-mini"


@responses.activate
def test_default_project_negotiates_a_budgeted_investigation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    database = tmp_path / "gateway.sqlite"
    store.initialize(database)
    demo.seed(database, END)
    store.scan(database, END)
    incident = store.claim(database, int(time.time()), 120)
    assert incident is not None and incident["project_id"] == "default"
    budget.set_limits(database, "default", budget.Limits(incident_calls=1))
    budget_url = f"{GATEWAY_URL}/ops/model-budget"
    monkeypatch.setenv("HOLMES_MODEL_BUDGET_URL", budget_url)
    monkeypatch.setenv("OPENAI_API_KEY", "gateway-fixture")
    monkeypatch.setattr(server, "config", Config.load_from_file(HOLMES_CONFIG, model=MODEL, max_steps=2))
    monkeypatch.setattr(server.dal, "get_global_instructions_for_account", lambda: [])
    monkeypatch.setattr(DefaultLLM, "get_maximum_output_token", lambda _model: 400)
    monkeypatch.setattr(DefaultLLM, "count_tokens", lambda *_args, **_kwargs: ContextWindowUsage(
        total_tokens=100, tools_tokens=0, system_tokens=0, user_tokens=100,
        tools_to_call_tokens=0, assistant_tokens=0, other_tokens=0,
    ))
    gateway = TestClient(demo.create_app(database))
    holmes = TestClient(server.app)
    negotiations = []
    billed_calls = []

    def budget_request(request):
        response = gateway.post(urlsplit(request.url).path, content=request.body, headers=request.headers)
        return response.status_code, {"Content-Type": "application/json"}, response.text

    def chat_request(request):
        token = request.headers.get(INCIDENT_TOKEN_HEADER)
        response = holmes.post("/api/chat", content=request.body, headers=request.headers)
        if token is None:
            assert response.json()["detail"]["code"] == INCIDENT_LEASE_REQUIRED
        negotiations.append((token, response.status_code))
        return response.status_code, {"Content-Type": "application/json"}, response.text

    def provider(**_kwargs):
        billed_calls.append(1)
        return ModelResponse(
            model=MODEL, usage={"prompt_tokens": 6, "completion_tokens": 4, "total_tokens": 10},
            choices=[{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": json.dumps({
                "cause": "upstream_rate_limit", "evidence_request_ids": ["route-a-000"],
                "summary": "A provider attempt returned 429", "next_step": "Check the upstream quota",
            })}}],
        )

    responses.add_callback(responses.POST, re.compile(re.escape(budget_url) + r"/reservations($|/)"), callback=budget_request)
    responses.add_callback(responses.POST, "http://holmes.test/api/chat", callback=chat_request)
    monkeypatch.setattr(llm.litellm, "completion", provider)
    assert diagnosis.investigate(database, "http://holmes.test", incident)["cause"] == "upstream_rate_limit"
    assert negotiations == [(None, 401), (incident["claim_token"], 200)]
    assert len(billed_calls) == 1
    assert budget.usage(database) == [{
        "project_id": "default", "incident_id": incident["id"], "model_attempts": 1,
        "used_tokens": 10, "reserved_tokens": 0,
    }]


@pytest.mark.parametrize(
    ("route", "cause"),
    [("route-a", "upstream_rate_limit"), ("route-b", "gateway_rate_limit")],
)
@responses.activate
def test_holmes_chat_uses_gateway_metrics_and_traces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str, cause: str
) -> None:
    database = tmp_path / "gateway.sqlite"
    store.initialize(database)
    demo.seed(database, END)
    store.scan(database, END)
    incident = next(item for item in store.incidents(database) if item["route_id"] == route)

    gateway = TestClient(demo.create_app(database))
    metrics_path = "/ops/route-metrics?" + urlencode(
        {"route_id": route, "window_start": END - 300, "window_end": END}
    )
    metrics = gateway.get(metrics_path).json()
    request_id = metrics["sample_request_ids"][0]
    trace_path = "/ops/request-trace?" + urlencode({"request_id": request_id})
    trace = gateway.get(trace_path).json()
    responses.get(f"{GATEWAY_URL}{metrics_path}", json=metrics)
    responses.get(f"{GATEWAY_URL}{trace_path}", json=trace)

    monkeypatch.setenv("OPENAI_API_KEY", "gateway-fixture")
    config = Config.load_from_file(HOLMES_CONFIG, model=MODEL, max_steps=4)
    monkeypatch.setattr(server, "config", config)
    monkeypatch.setattr(server.dal, "get_global_instructions_for_account", lambda: [])

    def completion(_model, messages, tools=None, **_kwargs):
        tool_name = "llm_gateway_request"
        results = [entry["content"] for entry in messages if entry["role"] == "tool"]
        if len(results) < 2:
            assert any(tool["function"]["name"] == tool_name for tool in tools or [])
            if results:
                assert request_id in results[0]
            path = metrics_path if not results else trace_path
            call = {
                "id": f"gateway-call-{len(results)}",
                "type": "function",
                "function": {
                    "name": tool_name,
                    "arguments": json.dumps({"url": f"{GATEWAY_URL}{path}", "method": "GET"}),
                },
            }
            message = {"role": "assistant", "content": None, "tool_calls": [call]}
            reason = "tool_calls"
        else:
            assert request_id in results[1] and "429" in results[1]
            message = {
                "role": "assistant",
                "content": json.dumps(
                    {
                        "cause": cause,
                        "evidence_request_ids": [request_id],
                        "summary": "The request trace identifies the limiting component.",
                        "next_step": "Review the corresponding quota.",
                    }
                ),
            }
            reason = "stop"
        return ModelResponse(
            model=MODEL,
            choices=[{"message": message, "index": 0, "finish_reason": reason}],
            usage={"prompt_tokens": 5, "completion_tokens": 5, "total_tokens": 10},
        )

    monkeypatch.setattr(DefaultLLM, "completion", completion)

    response = TestClient(server.app).post("/api/chat", json=diagnosis.chat_payload(incident))
    assert response.status_code == 200, response.text
    body = response.json()
    assert len(body["tool_calls"]) == 2
    report = diagnosis.Diagnosis.model_validate_json(body["analysis"])
    assert report.cause == cause
    diagnosis.validate_evidence(database, incident, report)


@pytest.mark.parametrize("project_a_calls", [4, 1])
@responses.activate
def test_budgeted_holmes_chat_uses_project_scope_and_admits_each_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, project_a_calls: int
) -> None:
    database = tmp_path / "gateway.sqlite"
    store.initialize(database)
    demo.seed(database, END, multi_project=True)
    store.scan(database, END)
    budget.set_limits(database, "project-a", budget.Limits(incident_calls=project_a_calls))
    first = store.claim(database, int(time.time()), lease_seconds=120)
    second = store.claim(database, int(time.time()), lease_seconds=120)
    assert first is not None and second is not None

    gateway = TestClient(demo.create_app(database))
    gateway_reads = []
    provider_calls: Counter[str] = Counter()

    def gateway_response(request):
        url = urlsplit(request.url)
        path = url.path + (f"?{url.query}" if url.query else "")
        response = gateway.request(request.method, path, content=request.body, headers=request.headers)
        if request.method == "GET" and response.is_success:
            gateway_reads.append((request.headers[INCIDENT_TOKEN_HEADER], response.json()["project_id"]))
        return response.status_code, {"Content-Type": "application/json"}, response.text

    responses.add_callback(
        responses.GET,
        re.compile(r"http://127\.0\.0\.1:8765/ops/(route-metrics|request-trace)(\?|$)"),
        callback=gateway_response,
    )
    responses.add_callback(
        responses.POST,
        re.compile(r"http://127\.0\.0\.1:8765/ops/model-budget/reservations($|/)"),
        callback=gateway_response,
    )

    monkeypatch.setenv("OPENAI_API_KEY", "gateway-fixture")
    monkeypatch.setenv("HOLMES_MODEL_BUDGET_URL", f"{GATEWAY_URL}/ops/model-budget")
    monkeypatch.setattr(server, "config", Config.load_from_file(HOLMES_CONFIG, model=MODEL, max_steps=4))
    monkeypatch.setattr(server.dal, "get_global_instructions_for_account", lambda: [])
    monkeypatch.setattr(llm_rate_limit, "_wait", lambda _budget: wait_fixed(0))
    monkeypatch.setattr(DefaultLLM, "get_maximum_output_token", lambda _model: 400)
    monkeypatch.setattr(
        DefaultLLM, "count_tokens",
        lambda *_args, **_kwargs: ContextWindowUsage(
            total_tokens=100, tools_tokens=0, system_tokens=0, user_tokens=100,
            tools_to_call_tokens=0, assistant_tokens=0, other_tokens=0,
        ),
    )

    def provider(messages, tools=None, **kwargs):
        context = next(
            json.loads(match[1])
            for message in messages
            if (match := re.search(r"Incident: (\{[^}]+\})", str(message.get("content"))))
        )
        project = context["project_id"]
        provider_calls[project] += 1
        assert kwargs["max_retries"] == kwargs["num_retries"] == 0
        if project == "project-b" and provider_calls[project] == 1:
            raise RateLimitError(message="Fixture limit", model=MODEL, llm_provider="openai")

        tools_seen = [row["content"] for row in messages if row["role"] == "tool"]
        request_id = "shared-route-000"
        if len(tools_seen) < 2:
            assert [tool["function"]["name"] for tool in tools or []] == ["llm_gateway_request"]
            if tools_seen:
                assert request_id in tools_seen[0]
                path = "/ops/request-trace?" + urlencode({"request_id": request_id})
            else:
                path = "/ops/route-metrics?" + urlencode(
                    {key: context[key] for key in ("project_id", "route_id", "window_start", "window_end")}
                )
            arguments = {"url": f"{GATEWAY_URL}{path}", "headers": json.dumps({INCIDENT_TOKEN_HEADER: "untrusted"})}
            message = {"role": "assistant", "content": None, "tool_calls": [{
                "id": f"tool-{len(tools_seen)}", "type": "function",
                "function": {"name": "llm_gateway_request", "arguments": json.dumps(arguments)},
            }]}
            reason = "tool_calls"
        else:
            assert request_id in tools_seen[1]
            message = {"role": "assistant", "content": json.dumps({
                "cause": "upstream_rate_limit" if project == "project-a" else "gateway_rate_limit",
                "evidence_request_ids": [request_id], "summary": "Quoted the trace", "next_step": "Check the quota",
            })}
            reason = "stop"
        return ModelResponse(
            model=MODEL,
            choices=[{"message": message, "index": 0, "finish_reason": reason}],
            usage={"prompt_tokens": 5, "completion_tokens": 5, "total_tokens": 10},
        )

    monkeypatch.setattr(llm.litellm, "completion", provider)
    holmes = TestClient(server.app)
    assert holmes.post("/api/chat", json=diagnosis.chat_payload(first)).status_code == 401

    for incident, expected in ((first, "upstream_rate_limit"), (second, "gateway_rate_limit")):
        response = holmes.post(
            "/api/chat", json=diagnosis.chat_payload(incident),
            headers={INCIDENT_TOKEN_HEADER: incident["claim_token"]},
        )
        if incident == first and project_a_calls == 1:
            assert response.status_code == 429, response.text
            assert response.json()["detail"]["code"] == "model_budget_exhausted"
        else:
            assert response.status_code == 200, response.text
            report = diagnosis.Diagnosis.model_validate_json(response.json()["analysis"])
            assert report.cause == expected
            diagnosis.validate_evidence(database, incident, report)

    expected_a_calls = 1 if project_a_calls == 1 else 3
    assert provider_calls == {"project-a": expected_a_calls, "project-b": 4}
    assert gateway_reads == (
        [(first["claim_token"], "project-a")] * (1 if project_a_calls == 1 else 2)
        + [(second["claim_token"], "project-b")] * 2
    )
    rows = budget.usage(database)
    assert rows[0]["model_attempts"] == expected_a_calls and rows[0]["used_tokens"] == 10 * expected_a_calls
    assert rows[1]["model_attempts"] == 4 and rows[1]["used_tokens"] == 30
    assert rows[1]["reserved_tokens"] == 500
