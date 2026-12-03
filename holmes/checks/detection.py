"""Deterministic checks against metrics, log aggregates, and HTTP endpoints."""

import json
import math
import operator
import os
import time
from typing import Any

import requests  # type: ignore

from holmes.checks.models import (
    Check,
    CheckResult,
    CheckRule,
    CheckSource,
    CheckStatus,
    HttpRule,
    ThresholdRule,
)


MAX_RESPONSE_BYTES = 64 * 1024
COMPARISONS = {
    "gt": operator.gt,
    "gte": operator.ge,
    "lt": operator.lt,
    "lte": operator.le,
    "eq": operator.eq,
    "ne": operator.ne,
}


class NoSignalData(Exception):
    pass


class SignalQueryError(Exception):
    pass


def _source_headers(source: CheckSource) -> dict[str, str]:
    headers = {}
    for header, variable in source.headers_from_env.items():
        value = os.environ.get(variable)
        if not value:
            raise SignalQueryError(f"Missing environment variable {variable!r} for source authentication or headers")
        headers[header] = value
    return headers


def _read_json(response: requests.Response) -> Any:
    body = bytearray()
    for chunk in response.iter_content(chunk_size=4096):
        if len(body) + len(chunk) > MAX_RESPONSE_BYTES:
            raise SignalQueryError(f"Response exceeded {MAX_RESPONSE_BYTES} bytes")
        body.extend(chunk)
    try:
        return json.loads(body)
    except ValueError as error:
        raise SignalQueryError("Response is not valid JSON") from error


def _metric_value(
    source: CheckSource, headers: dict[str, str], expression: str, evaluated_at: float
) -> float:
    base_url = str(source.url).rstrip("/")
    if source.type == "prometheus":
        request = requests.post(
            f"{base_url}/api/v1/query",
            data={"query": expression, "time": evaluated_at, "limit": 2},
            headers=headers,
            timeout=source.timeout_seconds,
            allow_redirects=False,
            stream=True,
        )
    else:
        request = requests.get(
            f"{base_url}/loki/api/v1/query",
            params={"query": expression, "time": str(int(evaluated_at * 1_000_000_000))},
            headers=headers,
            timeout=source.timeout_seconds,
            allow_redirects=False,
            stream=True,
        )

    with request as response:
        if not 200 <= response.status_code < 300:
            raise SignalQueryError(f"{source.type} query returned HTTP {response.status_code}")
        payload = _read_json(response)
    if not isinstance(payload, dict):
        raise SignalQueryError("Query returned an invalid response object")
    if payload.get("status") != "success":
        raise SignalQueryError(f"Query failed: {str(payload.get('error', 'unknown error'))[:240]}")
    if payload.get("warnings"):
        raise SignalQueryError(f"Query returned warnings: {str(payload['warnings'])[:240]}")

    data = payload.get("data")
    if not isinstance(data, dict):
        raise SignalQueryError("Query response lacks a data object")
    point = data.get("result")
    result_type = data.get("resultType")
    if result_type == "vector" and isinstance(point, list):
        if not point:
            raise NoSignalData("Query returned no series")
        if len(point) != 1:
            raise SignalQueryError("Query returned multiple series. Aggregate the expression to a single value.")
        point = point[0].get("value") if isinstance(point[0], dict) else None
    elif result_type != "scalar":
        raise SignalQueryError("Expected a scalar or an instant vector from the query")

    if not isinstance(point, list) or len(point) != 2 or isinstance(point[1], bool):
        raise SignalQueryError("Query did not return a numeric sample")
    try:
        value = float(point[1])
    except (TypeError, ValueError, OverflowError) as error:
        raise SignalQueryError("Query did not return a numeric sample") from error
    if not math.isfinite(value):
        raise NoSignalData("Query returned a non-finite sample")
    return value


def _check_threshold(
    rule: ThresholdRule, source: CheckSource, headers: dict[str, str], evidence: dict[str, Any]
) -> tuple[CheckStatus, str]:
    evaluated_at = evidence["evaluated_at"]
    if rule.required_query is not None:
        evidence["required_query"] = rule.required_query
        try:
            evidence["required_value"] = _metric_value(source, headers, rule.required_query, evaluated_at)
        except NoSignalData as error:
            raise NoSignalData(f"Required query has no data: {error}") from error
        if evidence["required_value"] <= 0:
            raise NoSignalData("Required query did not confirm sufficient source data")

    value = _metric_value(source, headers, rule.expression, evaluated_at)
    evidence["value"] = value
    failed = COMPARISONS[rule.operator](value, rule.threshold)
    condition = f"{rule.operator} {rule.threshold:g}"
    if failed:
        return CheckStatus.FAIL, f"Observed {value:g} meets the failure condition ({condition})"
    return CheckStatus.PASS, f"Observed {value:g} is outside the failure condition ({condition})"


def _check_http(
    rule: HttpRule, source: CheckSource, headers: dict[str, str], evidence: dict[str, Any]
) -> tuple[CheckStatus, str]:
    start = time.monotonic()
    body = None
    try:
        with requests.get(
            str(source.url),
            headers=headers,
            timeout=source.timeout_seconds,
            allow_redirects=False,
            stream=True,
        ) as response:
            status_code = response.status_code
            evidence["status_code"] = status_code
            if status_code in rule.expected_statuses and rule.expected_json:
                body = _read_json(response)
    except SignalQueryError as error:
        return CheckStatus.FAIL, f"HTTP probe received an invalid response: {error}"
    except (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError) as error:
        evidence["transport_error"] = type(error).__name__
        return CheckStatus.FAIL, f"HTTP probe could not complete the request ({type(error).__name__})"

    latency_ms = (time.monotonic() - start) * 1000
    evidence["latency_ms"] = round(latency_ms, 2)
    if status_code not in rule.expected_statuses:
        return CheckStatus.FAIL, f"HTTP probe returned {status_code}, expected {rule.expected_statuses}"
    if rule.expected_json:
        if not isinstance(body, dict):
            return CheckStatus.FAIL, "HTTP probe expected a JSON object"
        mismatched = [
            key for key, expected in rule.expected_json.items()
            if key not in body
            or body[key] != expected
            or isinstance(body[key], bool) != isinstance(expected, bool)
        ]
        if mismatched:
            return CheckStatus.FAIL, f"HTTP probe JSON did not match fields: {', '.join(mismatched)}"
    if rule.max_latency_ms is not None and latency_ms > rule.max_latency_ms:
        return CheckStatus.FAIL, f"HTTP probe took {latency_ms:.0f} ms, limit is {rule.max_latency_ms} ms"
    return CheckStatus.PASS, f"HTTP probe returned {status_code} in {latency_ms:.0f} ms"


def evaluate_rule(check: Check, rule: CheckRule, source: CheckSource) -> CheckResult:
    start = time.monotonic()
    evidence: dict[str, Any] = {
        "source_type": source.type,
        "evaluated_at": time.time(),
        **rule.model_dump(exclude_none=True),
    }
    error_message = None
    try:
        headers = _source_headers(source)
        if isinstance(rule, ThresholdRule):
            status, message = _check_threshold(rule, source, headers, evidence)
        else:
            status, message = _check_http(rule, source, headers, evidence)
    except NoSignalData as error:
        status, message = CheckStatus.NO_DATA, str(error)
    except SignalQueryError as error:
        status, message = CheckStatus.ERROR, str(error)
        error_message = message
    except requests.RequestException as error:
        status = CheckStatus.ERROR
        message = error_message = f"Source request failed ({type(error).__name__})"

    return CheckResult(
        check_name=check.name,
        status=status,
        message=f"{rule.source}: {message}",
        query=check.query,
        duration=time.monotonic() - start,
        error=error_message,
        evidence=evidence,
    )
