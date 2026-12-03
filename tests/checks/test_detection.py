import json
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import parse_qs, urlparse

import pytest
import requests
import responses
import yaml
from pydantic import ValidationError
from rich.console import Console
from typer.testing import CliRunner

from holmes.checks.checks import CheckRunner, load_checks_config
from holmes.checks.detection import evaluate_rule
from holmes.checks.models import ChecksConfig, CheckStatus
from holmes.config import Config
from holmes.core.tool_calling_llm import LLMResult
from holmes.main import app
from holmes.plugins.destinations.webhook.plugin import WEBHOOK_PAYLOAD_KEYS


PROMETHEUS = "https://prometheus.example/api/v1/query"
LOKI = "https://loki.example/loki/api/v1/query"
STATUS = "http://intbook.example:3000/api/status"
INTBOOK_EXAMPLE = Path(__file__).resolve().parents[2] / "examples/business_checks/intbook.yaml"


def _scalar(value: str) -> dict:
    return {"status": "success", "data": {"resultType": "scalar", "result": [1800000000, value]}}


def _threshold_check(name: str, source: str, **rule_overrides: object) -> dict:
    return {
        "name": name,
        "query": f"Investigate {name} and identify the affected service.",
        "rule": {
            "type": "threshold",
            "source": source,
            "expression": "sum(application_errors)",
            "operator": "gt",
            "threshold": 3,
            **rule_overrides,
        },
    }


def _http_check() -> dict:
    return {
        "name": "Intbook status",
        "query": "Check the Intbook process and its runtime dependencies.",
        "rule": {"type": "http", "source": "intbook", "expected_json": {"success": True}},
    }


def _sources() -> dict:
    return {
        "metrics": {"type": "prometheus", "url": "https://prometheus.example"},
        "logs": {"type": "loki", "url": "https://loki.example"},
        "intbook": {"type": "http", "url": STATUS},
    }


def test_cli_detects_anomalies_from_multiple_sources_without_a_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    create_ai = Mock(side_effect=AssertionError("Rule-based detection does not require a model"))
    monkeypatch.setattr(Config, "create_toolcalling_llm", create_ai)
    config_path = tmp_path / "checks.yaml"
    sources = _sources()
    sources["logs"]["headers_from_env"] = {"X-Scope-OrgID": "HOLMES_TEST_LOKI_TENANT"}
    monkeypatch.setenv("HOLMES_TEST_LOKI_TENANT", "check-tenant")
    config_path.write_text(yaml.safe_dump({
        "sources": sources,
        "checks": [_threshold_check("Error rate", "metrics"), _threshold_check("Exception count", "logs"), _http_check()],
    }))

    with responses.RequestsMock() as http:
        http.post(PROMETHEUS, json=_scalar("1"))
        http.get(LOKI, json={"status": "success", "data": {"resultType": "vector", "result": [
            {"metric": {}, "value": [1800000000, "4"]},
        ]}})
        http.get(STATUS, json={"success": True, "data": {"version": "test"}})
        result = CliRunner().invoke(app, ["checks", "run", "--checks-file", str(config_path), "--output", "json"])
        assert result.exit_code == 1, result.output
        output, _ = json.JSONDecoder().raw_decode(result.output[result.output.index("[\n"):])
        assert [check["status"] for check in output] == ["pass", "fail", "pass"]
        assert output[1]["error_code"] == "threshold_breached"
        assert output[1]["evidence"]["value"] == 4
        assert output[2]["evidence"]["status_code"] == 200
        assert http.calls[1].request.headers["X-Scope-OrgID"] == "check-tenant"
        assert parse_qs(urlparse(http.calls[1].request.url).query)["query"] == ["sum(application_errors)"]
        assert "check-tenant" not in result.output
    create_ai.assert_not_called()


@pytest.mark.parametrize(
    ("payload", "status_code", "expected"),
    [
        ({"status": "success", "data": {"resultType": "vector", "result": []}}, 200, CheckStatus.NO_DATA),
        (_scalar("NaN"), 200, CheckStatus.NO_DATA),
        ({**_scalar("0"), "warnings": ["partial data"]}, 200, CheckStatus.ERROR),
        ({"status": "success", "data": {"resultType": "vector", "result": [{}, {}]}}, 200, CheckStatus.ERROR),
        ({"status": "error"}, 503, CheckStatus.ERROR),
    ],
)
def test_metric_unavailability_has_its_own_verdict(
    payload: dict, status_code: int, expected: CheckStatus
) -> None:
    config = ChecksConfig(sources=_sources(), checks=[_threshold_check("Errors", "metrics")])
    check = config.checks[0]
    assert check.rule is not None
    with responses.RequestsMock() as http:
        http.post(PROMETHEUS, json=payload, status=status_code)
        result = evaluate_rule(check, check.rule, config.sources["metrics"])
    assert result.status == expected
    assert result.evidence is not None and "value" not in result.evidence


def test_required_query_uses_the_same_instant_and_preserves_missing_coverage() -> None:
    config = ChecksConfig(sources=_sources(), checks=[
        _threshold_check("Errors", "metrics", required_query='min(up{job="intbook"})'),
    ])
    check = config.checks[0]
    assert check.rule is not None

    with responses.RequestsMock() as http:
        http.post(PROMETHEUS, json=_scalar("0"))
        result = evaluate_rule(check, check.rule, config.sources["metrics"])
        assert result.status == CheckStatus.NO_DATA
        assert result.error_code == "insufficient_coverage"
        assert len(http.calls) == 1

    with responses.RequestsMock() as http:
        http.post(PROMETHEUS, json=_scalar("1"))
        http.post(PROMETHEUS, json=_scalar("4"))
        result = evaluate_rule(check, check.rule, config.sources["metrics"])
        assert result.status == CheckStatus.FAIL
        coverage, signal = [parse_qs(call.request.body) for call in http.calls]
        assert coverage["query"] == ['min(up{job="intbook"})']
        assert signal["query"] == ["sum(application_errors)"]
        assert coverage["time"] == signal["time"]


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        ({"json": {"success": False}}, "JSON did not match"),
        ({"json": {"success": 1}}, "JSON did not match"),
        ({"body": "healthy"}, "invalid response"),
        ({"status": 503}, "returned 503"),
        ({"body": requests.Timeout()}, "could not complete"),
    ],
)
def test_intbook_probe_covers_transport_and_response_contract(response: dict, expected: str) -> None:
    config = ChecksConfig(sources=_sources(), checks=[_http_check()])
    check = config.checks[0]
    assert check.rule is not None
    with responses.RequestsMock() as http:
        http.get(STATUS, **response)
        result = evaluate_rule(check, check.rule, config.sources["intbook"])
    assert result.status == CheckStatus.FAIL
    assert expected in result.message


@pytest.mark.parametrize(
    ("http_status", "application_code", "expected_code"),
    [
        (400, "context_length_exceeded", "context_length_exceeded"),
        (401, "", "authentication_required"),
        (402, "insufficient_quota", "quota_exhausted"),
        (403, "", "permission_denied"),
        (403, "insufficient_user_quota", "quota_exhausted"),
        (403, "pre_consume_token_quota_failed", "quota_reservation_failed"),
        (404, "", "not_found"),
        (413, "bad_response_status_code", "request_too_large"),
        (429, "rate_limit_exceeded", "rate_limited"),
        (500, "query_data_error", "database_error"),
        (502, "upstream_connection_error", "upstream_connection_error"),
        (503, "model_not_found", "model_unavailable"),
        (503, "channel:no_available_key", "channel_unavailable"),
        (503, "upstream_capacity_exhausted", "upstream_capacity_exhausted"),
        (503, "unknown_service_code", "service_unavailable"),
        (504, "upstream_timeout", "upstream_timeout"),
    ],
)
def test_intbook_reports_observed_error_codes(
    http_status: int, application_code: str, expected_code: str
) -> None:
    config = load_checks_config(INTBOOK_EXAMPLE)
    check = config.checks[0]
    assert check.rule is not None
    source = config.sources["intbook"].model_copy(update={"url": STATUS})
    with responses.RequestsMock() as http:
        http.get(
            STATUS,
            status=http_status,
            headers={"X-Intbook-Trace-Id": "intbook-test-01"},
            json={"error": {"code": application_code, "type": "new_api_error", "message": "private diagnostic text"}},
        )
        result = evaluate_rule(check, check.rule, source)

    assert result.status == CheckStatus.FAIL
    assert result.error_code == expected_code
    assert result.evidence is not None
    assert result.evidence["status_code"] == http_status
    assert result.evidence.get("application_error_code") == (application_code or None)
    assert result.evidence["application_error_type"] == "new_api_error"
    assert result.evidence["request_id"] == "intbook-test-01"
    assert "intbook-test-01" in result.message
    assert "private diagnostic text" not in str(result)


@pytest.mark.parametrize(
    ("body", "expected_code"),
    [
        ({"success": False, "code": "insufficient_quota"}, "quota_exhausted"),
        ({"code": "insufficient_quota", "error": {"message": "request failed"}}, "quota_exhausted"),
        ({"type": "error", "error": {"type": "upstream_timeout"}}, "upstream_timeout"),
        ({"error": {"code": 9001}}, "application_error"),
    ],
)
def test_http_200_application_error_is_detected(body: dict, expected_code: str) -> None:
    config = load_checks_config(INTBOOK_EXAMPLE)
    check = config.checks[0]
    assert check.rule is not None
    source = config.sources["intbook"].model_copy(update={"url": STATUS})
    with responses.RequestsMock() as http:
        http.get(STATUS, json=body)
        result = evaluate_rule(check, check.rule, source)

    assert result.status == CheckStatus.FAIL
    assert result.error_code == expected_code
    assert result.evidence is not None and result.evidence["status_code"] == 200


def test_invalid_http_error_body_keeps_the_http_classification() -> None:
    config = ChecksConfig(sources=_sources(), checks=[_http_check()])
    check = config.checks[0]
    assert check.rule is not None
    with responses.RequestsMock() as http:
        http.get(STATUS, status=503, content_type="application/json", body="{broken")
        result = evaluate_rule(check, check.rule, config.sources["intbook"])

    assert result.status == CheckStatus.FAIL
    assert result.error_code == "service_unavailable"
    assert result.evidence is not None and result.evidence["error_body_unavailable"] is True


def test_an_explicitly_expected_http_error_can_pass() -> None:
    check_data = _http_check()
    check_data["rule"].update(expected_statuses=[401], expected_json={}, detect_application_errors=True)
    config = ChecksConfig(sources=_sources(), checks=[check_data])
    check = config.checks[0]
    assert check.rule is not None
    with responses.RequestsMock() as http:
        http.get(STATUS, status=401, json={"error": {"type": "new_api_error"}})
        result = evaluate_rule(check, check.rule, config.sources["intbook"])

    assert result.status == CheckStatus.PASS
    assert result.error_code is None


@pytest.mark.parametrize(
    ("error", "expected_code"),
    [
        (requests.ConnectTimeout(), "probe_timeout"),
        (requests.ConnectionError(), "connection_error"),
        (requests.exceptions.SSLError(), "tls_error"),
        (requests.exceptions.ChunkedEncodingError(), "response_interrupted"),
    ],
)
def test_probe_transport_codes(error: requests.RequestException, expected_code: str) -> None:
    config = ChecksConfig(sources=_sources(), checks=[_http_check()])
    check = config.checks[0]
    assert check.rule is not None
    with responses.RequestsMock() as http:
        http.get(STATUS, body=error)
        result = evaluate_rule(check, check.rule, config.sources["intbook"])

    assert result.status == CheckStatus.FAIL
    assert result.error_code == expected_code


def test_telemetry_source_auth_error_is_distinct_from_the_business_probe() -> None:
    config = ChecksConfig(sources=_sources(), checks=[_threshold_check("Errors", "logs")])
    check = config.checks[0]
    assert check.rule is not None
    with responses.RequestsMock() as http:
        http.get(LOKI, status=401)
        result = evaluate_rule(check, check.rule, config.sources["logs"])

    assert result.status == CheckStatus.ERROR
    assert result.error_code == "source_authentication_required"
    assert result.evidence is not None and result.evidence["status_code"] == 401


def test_rule_alert_keeps_the_webhook_schema_and_includes_the_error_code() -> None:
    check = {**_http_check(), "mode": "alert", "destinations": ["webhook"]}
    webhook_url = "https://hooks.example.com/intbook"
    config = ChecksConfig(
        sources=_sources(), checks=[check], destinations={"webhook": {"webhook_url": webhook_url}}
    )
    runtime_config = Mock(spec=Config, webhook_method=None, webhook_headers=None)
    runner = CheckRunner(runtime_config, Console(), sources=config.sources, destinations_config=config.destinations)
    with responses.RequestsMock() as http:
        http.get(STATUS, status=429)
        http.post(webhook_url, status=200)
        runner.run_checks(config.checks)
        payload = json.loads(http.calls[1].request.body)

    assert tuple(payload.keys()) == WEBHOOK_PAYLOAD_KEYS
    assert payload["error"] == "rate_limited"


def test_investigation_runs_once_until_positive_recovery() -> None:
    checks_config = ChecksConfig(sources=_sources(), checks=[{
        **_threshold_check("Checkout latency", "metrics"), "investigate_on_failure": True,
    }])
    ai = Mock()
    ai.llm.model = "test-model"
    ai.call.return_value = LLMResult(result='{"passed": true, "rationale": "Inspect the database queue."}')
    config = Mock(spec=Config)
    config.create_toolcalling_llm.return_value = ai
    runner = CheckRunner(config, Console(), sources=checks_config.sources, parallel=True)

    with responses.RequestsMock() as http:
        for value in ("4", "NaN", "4", "0", "5"):
            http.post(PROMETHEUS, json=_scalar(value))
        results = [runner.run_checks(checks_config.checks)[0] for _ in range(5)]

    assert [result.status for result in results] == [
        CheckStatus.FAIL, CheckStatus.NO_DATA, CheckStatus.FAIL, CheckStatus.PASS, CheckStatus.FAIL,
    ]
    assert results[0].investigation == "Inspect the database queue."
    assert results[2].investigation is None
    assert results[-1].investigation == "Inspect the database queue."
    assert ai.call.call_count == 2
    assert '"value": 4.0' in ai.call.call_args_list[0].args[0][1]["content"]
    config.create_toolcalling_llm.assert_called_once()


def test_model_error_preserves_the_detected_anomaly() -> None:
    checks_config = ChecksConfig(sources=_sources(), checks=[{
        **_http_check(), "investigate_on_failure": True,
    }])
    config = Mock(spec=Config)
    config.create_toolcalling_llm.side_effect = ValueError("No model configured")
    runner = CheckRunner(config, Console(), sources=checks_config.sources)
    with responses.RequestsMock() as http:
        http.get(STATUS, status=503)
        result = runner.run_checks(checks_config.checks)[0]
    assert result.status == CheckStatus.FAIL
    assert result.investigation_error == "No model configured"


@pytest.mark.parametrize("source", ["intbook", "missing"])
def test_file_rejects_incompatible_and_unknown_sources(tmp_path: Path, source: str) -> None:
    path = tmp_path / "checks.yaml"
    path.write_text(yaml.safe_dump({"sources": _sources(), "checks": [_threshold_check("Errors", source)]}))
    with pytest.raises(ValidationError, match="source"):
        load_checks_config(path)
