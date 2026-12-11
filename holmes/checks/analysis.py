"""Select an incident runbook from one round of rule results."""

from typing import Any

from holmes.checks.models import Check, CheckAnalysis, CheckResult, CheckStatus


RELATED_EVIDENCE_FIELDS = (
    "evaluated_at",
    "status_code",
    "application_error_code",
    "request_id",
    "value",
    "required_value",
    "latency_ms",
)


def _observation(result: CheckResult | None) -> dict[str, Any]:
    if result is None:
        return {"status": "not_checked"}
    evidence = result.evidence or {}
    return {
        "status": result.status.value,
        "error_code": result.error_code,
        **{field: evidence[field] for field in RELATED_EVIDENCE_FIELDS if field in evidence},
    }


def analyze_check(
    check: Check, result: CheckResult, observations: dict[str, CheckResult]
) -> CheckAnalysis | None:
    if result.status == CheckStatus.PASS or not check.runbooks:
        return None

    candidates = [
        runbook for runbook in check.runbooks
        if runbook.status == result.status
        and (not runbook.error_codes or result.error_code in runbook.error_codes)
    ]
    related = {
        name: _observation(observations.get(name))
        for runbook in candidates for name in runbook.related_statuses
    }
    for runbook in candidates:
        if all(related[name]["status"] == status.value for name, status in runbook.related_statuses.items()):
            return CheckAnalysis(
                confidence=runbook.confidence,
                summary=runbook.summary,
                next_steps=runbook.next_steps,
                related_checks=related,
            )

    if result.status == CheckStatus.NO_DATA:
        summary = "The check lacks enough observations to determine service health."
        next_steps = ["Verify that the source is collecting data and that the selected window contains enough samples."]
    elif result.status == CheckStatus.ERROR:
        summary = "The Agent could not complete the check against its data source."
        next_steps = ["Check the source address, credentials and query from the Agent's network."]
    else:
        summary = "The check confirmed an anomaly. The available evidence leaves its cause unresolved."
        next_steps = ["Check the affected requests or time window for matching errors in the available metrics and logs."]
    return CheckAnalysis(
        confidence="insufficient_evidence",
        summary=summary,
        next_steps=next_steps,
        related_checks=related,
    )
