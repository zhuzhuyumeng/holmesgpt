"""Deterministic checks against metrics, log aggregates, and HTTP endpoints."""

import json
import math
import operator
import os
import re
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
WIRE_IDENTIFIER = re.compile(r"[-a-zA-Z0-9_.:]{1,96}")
HTTP_ERROR_CODES = {
    400: "invalid_request",
    401: "authentication_required",
    402: "payment_required",
    403: "permission_denied",
    404: "not_found",
    405: "method_not_allowed",
    408: "request_timeout",
    409: "conflict",
    413: "request_too_large",
    415: "unsupported_media_type",
    422: "invalid_request",
    429: "rate_limited",
    499: "request_canceled",
    500: "internal_error",
    502: "upstream_error",
    503: "service_unavailable",
    504: "upstream_timeout",
}
COMPARISONS = {
    "gt": operator.gt,
    "gte": operator.ge,
    "lt": operator.lt,
    "lte": operator.le,
    "eq": operator.eq,
    "ne": operator.ne,
}
RuleResult = tuple[CheckStatus, str, str | None]


class NoSignalData(Exception):
    def __init__(self, message: str, code: str = "no_data") -> None:
        super().__init__(message)
        self.code = code


class SignalQueryError(Exception):
    def __init__(
        self, message: str, *, code: str = "source_query_failed", status_code: int | None = None
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def _http_error_code(status_code: int) -> str:
    if status_code in HTTP_ERROR_CODES:
        return HTTP_ERROR_CODES[status_code]
    if 400 <= status_code < 500:
        return "http_client_error"
    if 500 <= status_code < 600:
        return "http_server_error"
    return "unexpected_http_status"


def _source_headers(source: CheckSource) -> dict[str, str]:
    headers = {}
    for header, variable in source.headers_from_env.items():
        value = os.environ.get(variable)
        if not value:
            raise SignalQueryError(
                f"Missing environment variable {variable!r} for source authentication or headers",
                code="source_header_unconfigured",
            )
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
            raise SignalQueryError(
                f"{source.type} query returned HTTP {response.status_code}",
                code=f"source_{_http_error_code(response.status_code)}",
                status_code=response.status_code,
            )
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
) -> RuleResult:
    evaluated_at = evidence["evaluated_at"]
    if rule.required_query is not None:
        evidence["required_query"] = rule.required_query
        try:
            evidence["required_value"] = _metric_value(source, headers, rule.required_query, evaluated_at)
        except NoSignalData as error:
            raise NoSignalData(f"Required query has no data: {error}", "insufficient_coverage") from error
        if evidence["required_value"] <= 0:
            raise NoSignalData("Required query did not confirm sufficient source data", "insufficient_coverage")

    value = _metric_value(source, headers, rule.expression, evaluated_at)
    evidence["value"] = value
    failed = COMPARISONS[rule.operator](value, rule.threshold)
    condition = f"{rule.operator} {rule.threshold:g}"
    if failed:
        return CheckStatus.FAIL, f"Observed {value:g} meets the failure condition ({condition})", "threshold_breached"
    return CheckStatus.PASS, f"Observed {value:g} is outside the failure condition ({condition})", None


def _wire_identifier(value: Any) -> str | None:
    if type(value) is int:
        value = str(value)
    return value if isinstance(value, str) and WIRE_IDENTIFIER.fullmatch(value) else None


def _http_failure(
    message: str,
    fallback_code: str,
    source: CheckSource,
    body: Any,
    evidence: dict[str, Any],
) -> RuleResult:
    if not isinstance(body, dict):
        return CheckStatus.FAIL, message, fallback_code

    nested = body.get("error")
    error = nested if isinstance(nested, dict) else body
    code = _wire_identifier(error.get("code")) or _wire_identifier(body.get("code"))
    error_type = _wire_identifier(error.get("type")) or _wire_identifier(body.get("type"))
    if code is not None:
        evidence["application_error_code"] = code
        message += f" (application code {code})"
    if error_type is not None:
        evidence["application_error_type"] = error_type
    normalized = source.error_code_map.get(code or "") or source.error_code_map.get(error_type or "")
    return CheckStatus.FAIL, message, normalized or fallback_code


def _probe_transport_code(error: requests.RequestException) -> str:
    if isinstance(error, requests.exceptions.SSLError):
        return "tls_error"
    if isinstance(error, requests.Timeout):
        return "probe_timeout"
    if isinstance(error, requests.exceptions.ChunkedEncodingError):
        return "response_interrupted"
    if isinstance(error, requests.exceptions.ContentDecodingError):
        return "invalid_response"
    return "connection_error"


def _check_http(
    rule: HttpRule, source: CheckSource, headers: dict[str, str], evidence: dict[str, Any]
) -> RuleResult:
    start = time.monotonic()
    body = None
    try:
        with requests.request(
            rule.method,
            str(source.url),
            headers=headers,
            json=rule.request_json,
            timeout=source.timeout_seconds,
            allow_redirects=False,
            stream=True,
        ) as response:
            status_code = response.status_code
            evidence["status_code"] = status_code
            request_id = _wire_identifier(response.headers.get(source.request_id_header))
            if request_id is not None:
                evidence["request_id"] = request_id

            expected_status = status_code in rule.expected_statuses
            check_application_error = rule.detect_application_errors and 200 <= status_code < 300
            content_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
            if expected_status and (rule.expected_json or check_application_error):
                body = _read_json(response)
            elif not expected_status and (content_type == "application/json" or content_type.endswith("+json")):
                try:
                    body = _read_json(response)
                except (SignalQueryError, requests.RequestException):
                    # Headers still provide a definitive HTTP failure if the body cannot be read.
                    evidence["error_body_unavailable"] = True
    except SignalQueryError as error:
        return CheckStatus.FAIL, f"HTTP probe received an invalid response: {error}", "invalid_response"
    except (
        requests.ConnectionError,
        requests.Timeout,
        requests.exceptions.ChunkedEncodingError,
        requests.exceptions.ContentDecodingError,
    ) as error:
        evidence["transport_error"] = type(error).__name__
        message = f"HTTP probe could not complete the request ({type(error).__name__})"
        return CheckStatus.FAIL, message, _probe_transport_code(error)

    latency_ms = (time.monotonic() - start) * 1000
    evidence["latency_ms"] = round(latency_ms, 2)
    if not expected_status:
        message = f"HTTP probe returned {status_code}, expected {rule.expected_statuses}"
        return _http_failure(message, _http_error_code(status_code), source, body, evidence)
    if check_application_error and isinstance(body, dict) and (
        body.get("success") is False or body.get("type") == "error" or body.get("error")
    ):
        message = f"HTTP probe received an application failure in a {status_code} response"
        return _http_failure(message, "application_error", source, body, evidence)
    if rule.expected_json:
        if not isinstance(body, dict):
            return CheckStatus.FAIL, "HTTP probe expected a JSON object", "response_contract_mismatch"
        mismatched = [
            key for key, expected in rule.expected_json.items()
            if key not in body
            or body[key] != expected
            or isinstance(body[key], bool) != isinstance(expected, bool)
        ]
        if mismatched:
            message = f"HTTP probe JSON did not match fields: {', '.join(mismatched)}"
            return _http_failure(message, "response_contract_mismatch", source, body, evidence)
    if rule.max_latency_ms is not None and latency_ms > rule.max_latency_ms:
        message = f"HTTP probe took {latency_ms:.0f} ms, limit is {rule.max_latency_ms} ms"
        return CheckStatus.FAIL, message, "latency_exceeded"
    return CheckStatus.PASS, f"HTTP probe returned {status_code} in {latency_ms:.0f} ms", None


def evaluate_rule(check: Check, rule: CheckRule, source: CheckSource) -> CheckResult:
    start = time.monotonic()
    evidence: dict[str, Any] = {
        "source_type": source.type,
        "evaluated_at": time.time(),
        **rule.model_dump(exclude_none=True, exclude={"request_json"}),
    }
    error_message = None
    try:
        headers = _source_headers(source)
        if isinstance(rule, ThresholdRule):
            status, message, error_code = _check_threshold(rule, source, headers, evidence)
        else:
            status, message, error_code = _check_http(rule, source, headers, evidence)
    except NoSignalData as error:
        status, message, error_code = CheckStatus.NO_DATA, str(error), error.code
    except SignalQueryError as error:
        status, message, error_code = CheckStatus.ERROR, str(error), error.code
        if error.status_code is not None:
            evidence["status_code"] = error.status_code
        error_message = message
    except requests.RequestException as error:
        status = CheckStatus.ERROR
        error_code = "source_request_failed"
        message = error_message = f"Source request failed ({type(error).__name__})"

    request_id = evidence.get("request_id")
    if error_code is not None and request_id is not None:
        message += f" (request ID {request_id})"
    return CheckResult(
        check_name=check.name,
        status=status,
        message=f"{rule.source}: {message}",
        query=check.query,
        duration=time.monotonic() - start,
        error=error_message,
        error_code=error_code,
        evidence=evidence,
    )
