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


PROMETHEUS = "https://prometheus.example/api/v1/query"
LOKI = "https://loki.example/loki/api/v1/query"
STATUS = "http://intbook.example:3000/api/status"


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
