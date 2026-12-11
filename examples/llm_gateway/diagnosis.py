from collections.abc import Callable
import json
from pathlib import Path
import time
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
import requests

from examples.llm_gateway import store
from holmes.core.model_budget import INCIDENT_LEASE_REQUIRED, INCIDENT_TOKEN_HEADER


SIGNAL_COUNTS = {
    "upstream_5xx": "requests_with_upstream_5xx",
    "upstream_timeout": "requests_with_upstream_timeout",
    "high_ttft": "slow_ttft_requests",
    "retry_amplification": "retried_requests",
}


class DiagnosisBudgetExhausted(Exception):
    pass


class Diagnosis(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cause: Literal[
        "upstream_rate_limit",
        "gateway_rate_limit",
        "mixed_rate_limits",
        "upstream_5xx",
        "upstream_timeout",
        "high_ttft",
        "retry_amplification",
        "insufficient_evidence",
    ]
    evidence_request_ids: list[str] = Field(max_length=6)
    summary: str = Field(min_length=1, max_length=1000)
    next_step: str = Field(min_length=1, max_length=1000)


def question(incident: dict[str, Any]) -> str:
    context = {
        "incident_id": incident["id"],
        "project_id": incident.get("project_id", store.DEFAULT_PROJECT),
        "route_id": incident["route_id"],
        "kind": incident.get("kind", "rate_limit"),
        "window_start": incident["window_start"],
        "window_end": incident["window_end"],
    }
    if context["kind"] != "rate_limit":
        return (
            "Investigate this LLM gateway incident. "
            f"Incident: {json.dumps(context)}. "
            "Use the llm_gateway tool to query route metrics for the incident window and pass the incident's kind. "
            "Fetch the sample request traces. Verify upstream_5xx against an upstream HTTP 5xx, "
            "upstream_timeout against an upstream error_type of timeout, high_ttft against "
            f"a first-token time of at least {store.SLOW_TTFT_MS} ms, and retry_amplification against multiple upstream attempts. "
            "Cite request IDs and explain impact. Use insufficient_evidence when the traces do not support the cause."
        )
    return (
        "Investigate the HTTP 429 alert for this LLM gateway incident. "
        f"Incident: {json.dumps(context)}. "
        "Use the llm_gateway HTTP tool to read the route metrics within this time "
        "window, then fetch the listed example request traces. An upstream attempt "
        "with status 429 is evidence of upstream rate limiting even if the client "
        "ultimately received 200. A gateway_rate_limited flag with no upstream "
        "attempts is evidence of gateway rate limiting. Use mixed_rate_limits if "
        "both occurred and insufficient_evidence if the traces do not support a "
        "cause. Cite request IDs from the returned traces. Describe the impact and "
        "suggest the next check or a change to evaluate."
    )


def evidence_sources(
    database: Path, incident: dict[str, Any], request_ids: list[str]
) -> set[str]:
    observed = set()
    kind = incident.get("kind", "rate_limit")
    for request_id in set(request_ids):
        trace = store.request_trace(
            database, request_id, project_id=incident.get("project_id", store.DEFAULT_PROJECT)
        )
        if (
            trace is None
            or trace["route_id"] != incident["route_id"]
            or not incident["window_start"] <= trace["finished_at"] < incident["window_end"]
        ):
            raise ValueError(f"Request {request_id!r} is outside the incident evidence")
        attempts = trace["attempts"]
        if kind == "rate_limit":
            if any(attempt["status"] == 429 for attempt in attempts):
                observed.add("upstream_rate_limit")
            if trace["gateway_rate_limited"] and not attempts:
                observed.add("gateway_rate_limit")
        else:
            matches = {
                "upstream_5xx": any(attempt["status"] is not None and 500 <= attempt["status"] <= 599 for attempt in attempts),
                "upstream_timeout": any(attempt["error_type"] == "timeout" for attempt in attempts),
                "high_ttft": trace["ttft_ms"] is not None and trace["ttft_ms"] >= store.SLOW_TTFT_MS,
                "retry_amplification": len(attempts) > 1,
            }
            if matches.get(kind):
                observed.add(kind)
    return observed


def validate_evidence(
    database: Path, incident: dict[str, Any], report: Diagnosis
) -> None:
    observed = evidence_sources(database, incident, report.evidence_request_ids)
    if report.cause != "insufficient_evidence":
        required = (
            {"gateway_rate_limit", "upstream_rate_limit"}
            if report.cause == "mixed_rate_limits"
            else {report.cause}
        )
        if observed != required:
            raise ValueError(f"Trace evidence does not support {report.cause!r}")


def chat_payload(incident: dict[str, Any]) -> dict[str, Any]:
    return {
        "ask": question(incident),
        "stream": False,
        "response_format": {
            "type": "json_schema",
            "json_schema": {
                "name": "gateway_diagnosis",
                "strict": True,
                "schema": Diagnosis.model_json_schema(),
            },
        },
    }


def _error_detail(response: requests.Response) -> dict[str, Any]:
    try:
        detail = response.json().get("detail", {})
    except (ValueError, AttributeError):
        return {}
    return detail if isinstance(detail, dict) else {}


def investigate(
    database: Path, holmes_url: str, incident: dict[str, Any]
) -> dict[str, Any]:
    url = f"{holmes_url.rstrip('/')}/api/chat"
    payload = chat_payload(incident)
    lease = {INCIDENT_TOKEN_HEADER: incident["claim_token"]}
    scoped = incident.get("project_id", store.DEFAULT_PROJECT) != store.DEFAULT_PROJECT
    response = requests.post(url, json=payload, headers=lease if scoped else None, timeout=95, allow_redirects=False)
    if not scoped and response.status_code == 401 and _error_detail(response).get("code") == INCIDENT_LEASE_REQUIRED:
        response = requests.post(url, json=payload, headers=lease, timeout=95, allow_redirects=False)
    if response.status_code == 429 and (detail := _error_detail(response)).get("code") == "model_budget_exhausted":
        raise DiagnosisBudgetExhausted(detail.get("message", "The model budget was reached"))
    if not 200 <= response.status_code < 300:
        raise ValueError(
            f"Holmes /api/chat returned HTTP {response.status_code}: {response.text[:300]}"
        )
    analysis = response.json()["analysis"]
    report = (
        Diagnosis.model_validate_json(analysis)
        if isinstance(analysis, str)
        else Diagnosis.model_validate(analysis)
    )
    validate_evidence(database, incident, report)
    return report.model_dump()


def rules_report(database: Path, incident: dict[str, Any], reason: str | None = None) -> dict[str, Any]:
    kind = incident.get("kind", "rate_limit")
    metrics = store.route_metrics(
        database, incident["route_id"], incident["window_start"], incident["window_end"],
        project_id=incident.get("project_id", store.DEFAULT_PROJECT), kind=kind,
    )
    sample_ids = metrics["sample_request_ids"]
    observed = evidence_sources(database, incident, sample_ids)
    sources = (
        {"upstream_rate_limit": "upstream_429", "gateway_rate_limit": "gateway_429"}
        if kind == "rate_limit" else {kind: SIGNAL_COUNTS[kind]}
    )
    expected = {cause for cause, count in sources.items() if metrics.get(count)}
    if observed != expected:
        observed.clear()
    cause = "mixed_rate_limits" if len(observed) == 2 else next(iter(observed), "insufficient_evidence")
    details = {
        "rate_limit": (
            f"{metrics.get('upstream_attempts', 0)} upstream attempts, "
            f"{metrics.get('upstream_429', 0)} upstream 429s and {metrics.get('gateway_429', 0)} local 429s."
        ),
        "upstream_5xx": f"{metrics.get('requests_with_upstream_5xx', 0)} requests saw an upstream 5xx.",
        "upstream_timeout": f"{metrics.get('requests_with_upstream_timeout', 0)} requests saw an upstream timeout.",
        "high_ttft": f"{metrics.get('slow_ttft_requests', 0)} first-token samples took at least {store.SLOW_TTFT_MS} ms.",
        "retry_amplification": f"{metrics.get('retried_requests', 0)} requests used more than one upstream attempt.",
    }
    report = {
        "cause": cause,
        "evidence_request_ids": sample_ids,
        "summary": f"{metrics['requests']} requests. {details[kind]}",
        "next_step": "Review the cited request traces and provider or gateway metrics.",
        "diagnosis_mode": "rules",
    }
    if reason is not None:
        report["degraded_reason"] = reason
    return report


def investigate_pending(
    database: Path,
    holmes_url: str,
    *,
    prefer_rules: bool = True,
    now: int | None = None,
    on_progress: Callable[[], None] | None = None,
) -> dict[str, Any]:
    completed = []
    rule_based = []
    degraded = []
    errors = []
    while incident := store.claim(database, int(time.time()) if now is None else now, lease_seconds=120):
        local = rules_report(database, incident) if prefer_rules else None
        outcome = completed
        try:
            if local is not None and local["cause"] not in {"insufficient_evidence", "mixed_rate_limits"}:
                report = local
                outcome = rule_based
            else:
                report = investigate(database, holmes_url, incident)
        except DiagnosisBudgetExhausted as error:
            report = {**(local or rules_report(database, incident)), "degraded_reason": str(error)}
            outcome = degraded
        except (requests.RequestException, ValueError, KeyError, TypeError) as error:
            message = str(error)[:500]
            if incident["diagnosis_failures"] >= 2:
                report = {**(local or rules_report(database, incident)), "degraded_reason": message}
                outcome = degraded
            else:
                failed_at = int(time.time()) if now is None else now
                if store.release(database, incident, failed_at + 30, message, now=now):
                    errors.append({"incident_id": incident["id"], "message": message})
                report = None
        if report is not None and store.finish(database, incident, report, now=now):
            outcome.append(incident["id"])
        if on_progress is not None:
            on_progress()
    result = {"investigations_completed": completed, "investigation_errors": errors}
    if rule_based:
        result["investigations_rule_based"] = rule_based
    if degraded:
        result["investigations_degraded"] = degraded
    return result
