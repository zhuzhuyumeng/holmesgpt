import json
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import parse_qs, urlparse

import pytest
import responses
from pydantic import ValidationError
from rich.console import Console

from holmes.checks.checks import CheckRunner, load_checks_config
from holmes.checks.models import ChecksConfig, CheckStatus, HttpRule, ThresholdRule
from holmes.config import Config
from holmes.core.tool_calling_llm import LLMResult


INTBOOK_EXAMPLE = Path(__file__).resolve().parents[2] / "examples/business_checks/intbook.yaml"
INTBOOK_STATUS = "http://127.0.0.1:3000/api/status"
INTBOOK_COMPLETION = "https://intbook.example/v1/chat/completions"
PROMETHEUS = "http://127.0.0.1:9090/api/v1/query"
LOKI = "http://127.0.0.1:3100/loki/api/v1/query"
ERROR_RATE = "intbook-http-error-rate"
DEPENDENCIES = "intbook-dependencies"
LOGS = "intbook-request-errors-in-logs"


def _scalar(value: int | float) -> str:
    return json.dumps({"status": "success", "data": {"resultType": "scalar", "result": [1800000000, str(value)]}})


@pytest.mark.parametrize(
    ("dependency_health", "loki_status", "confidence", "summary_fragment"),
    [
        (0, 200, "suspected", "依赖健康检查失败"),
        (1, 200, "suspected", "优先排查失败请求的业务路径"),
        (1, 503, "insufficient_evidence", "本轮证据还不足"),
    ],
)
def test_intbook_correlates_observations_from_the_same_round(
    dependency_health: int, loki_status: int, confidence: str, summary_fragment: str
) -> None:
    settings = load_checks_config(INTBOOK_EXAMPLE)
    values = {
        "intbook-metrics-scrape": 1, ERROR_RATE: 0.12, "intbook-http-latency": 500,
        DEPENDENCIES: dependency_health, LOGS: 8,
    }
    signals = {}
    for check in settings.checks:
        rule = check.rule
        if isinstance(rule, ThresholdRule):
            if rule.required_query:
                signals[rule.required_query] = 1
            signals[rule.expression] = values[check.name]

    def query_metrics(request):
        expression = parse_qs(request.body)["query"][0]
        return 200, {"Content-Type": "application/json"}, _scalar(signals[expression])

    def query_logs(request):
        expression = parse_qs(urlparse(request.url).query)["query"][0]
        return loki_status, {"Content-Type": "application/json"}, _scalar(signals[expression])

    config = Mock(spec=Config)
    runner = CheckRunner(config, Console(), sources=settings.sources, parallel=True)
    with responses.RequestsMock() as http:
        http.get(INTBOOK_STATUS, json={"success": True})
        http.add_callback(responses.POST, PROMETHEUS, callback=query_metrics)
        http.add_callback(responses.GET, LOKI, callback=query_logs)
        results = {result.check_name: result for result in runner.run_checks(settings.checks)}

    assert results["intbook-status"].status == CheckStatus.PASS
    assert results["intbook-status"].analysis is None
    assert results[ERROR_RATE].status == CheckStatus.FAIL
    analysis = results[ERROR_RATE].analysis
    assert analysis is not None and analysis.confidence == confidence
    assert summary_fragment in analysis.summary and analysis.next_steps
    assert analysis.related_checks[DEPENDENCIES]["value"] == dependency_health
    assert analysis.related_checks[LOGS]["status"] == ("fail" if loki_status == 200 else "error")
    config.create_toolcalling_llm.assert_not_called()


def test_business_probe_identifies_reported_upstream_capacity_without_a_model() -> None:
    settings = load_checks_config(INTBOOK_EXAMPLE)
    source = settings.sources["intbook"].model_copy(update={"url": INTBOOK_COMPLETION})
    request_body = {"model": "test-model", "messages": [{"role": "user", "content": "private probe text"}]}
    check = settings.checks[0].model_copy(update={
        "name": "intbook-completion",
        "rule": HttpRule(type="http", source="intbook", method="POST", request_json=request_body),
        "investigate_on_failure": True,
    })
    config = Mock(spec=Config)
    runner = CheckRunner(config, Console(), sources={"intbook": source})

    with responses.RequestsMock() as http:
        http.post(
            INTBOOK_COMPLETION,
            status=503,
            headers={"X-Intbook-Trace-Id": "test-completion-503"},
            json={"error": {"code": "upstream_capacity_exhausted"}},
        )
        [result] = runner.run_checks([check])
        assert json.loads(http.calls[0].request.body) == request_body

    assert result.status == CheckStatus.FAIL
    assert result.error_code == "upstream_capacity_exhausted"
    assert result.evidence is not None and result.evidence["request_id"] == "test-completion-503"
    assert "request_json" not in result.evidence
    assert result.analysis is not None and result.analysis.confidence == "confirmed"
    assert "上游容量耗尽" in result.analysis.summary
    config.create_toolcalling_llm.assert_not_called()


def test_investigation_receives_runbook_results_when_related_evidence_is_missing() -> None:
    settings = load_checks_config(INTBOOK_EXAMPLE)
    check = next(check for check in settings.checks if check.name == ERROR_RATE)
    check.investigate_on_failure = True
    ai = Mock()
    ai.llm.model = "test-model"
    ai.call.return_value = LLMResult(result='{"passed": false, "rationale": "No matching dependency log."}')
    config = Mock(spec=Config)
    config.create_toolcalling_llm.return_value = ai
    runner = CheckRunner(config, Console(), sources=settings.sources)

    with responses.RequestsMock() as http:
        for value in (1, 0.12, 1, 0.13):
            http.post(PROMETHEUS, body=_scalar(value), content_type="application/json")
        [first] = runner.run_checks(settings.checks, name_filter=ERROR_RATE)
        [repeat] = runner.run_checks(settings.checks, name_filter=ERROR_RATE)

    assert first.status == repeat.status == CheckStatus.FAIL
    assert first.analysis is not None and first.analysis.confidence == "insufficient_evidence"
    assert first.analysis.related_checks[DEPENDENCIES] == {"status": "not_checked"}
    assert first.investigation == "No matching dependency log."
    assert repeat.investigation is None
    ai.call.assert_called_once()
    assert '"runbook_analysis"' in ai.call.call_args.args[0][1]["content"]


def test_under_sampled_rule_preserves_unknown_health() -> None:
    settings = load_checks_config(INTBOOK_EXAMPLE)
    config = Mock(spec=Config)
    runner = CheckRunner(config, Console(), sources=settings.sources)

    with responses.RequestsMock() as http:
        http.post(PROMETHEUS, body=_scalar(0), content_type="application/json")
        [result] = runner.run_checks(settings.checks, name_filter=ERROR_RATE)

    assert result.status == CheckStatus.NO_DATA
    assert result.error_code == "insufficient_coverage"
    assert result.analysis is not None and result.analysis.confidence == "insufficient_evidence"
    config.create_toolcalling_llm.assert_not_called()


def test_unconfigured_related_check_is_rejected() -> None:
    settings = load_checks_config(INTBOOK_EXAMPLE)
    data = settings.model_dump()
    data["checks"][0]["runbooks"][0]["related_statuses"] = {"missing": "fail"}
    with pytest.raises(ValidationError, match="invalid related checks: missing"):
        ChecksConfig.model_validate(data)
