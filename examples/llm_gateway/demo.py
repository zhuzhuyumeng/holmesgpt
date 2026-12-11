import hmac
import os
from pathlib import Path
import time
from typing import Annotated
from uuid import UUID

from fastapi import FastAPI, Header, HTTPException, Query
from pydantic import BaseModel, Field

from examples.llm_gateway import alerts, budget, store, telemetry
from holmes.core.model_budget import INCIDENT_TOKEN_HEADER


def seed(database: Path, window_end: int, *, multi_project: bool = False) -> None:
    """Record fixture routes with 100 logical requests each."""
    routes = (
        [("project-a", "shared-route", "upstream"), ("project-b", "shared-route", "local")]
        if multi_project
        else [
            (store.DEFAULT_PROJECT, "route-a", "upstream"),
            (store.DEFAULT_PROJECT, "route-b", "local"),
            (store.DEFAULT_PROJECT, "route-c", "healthy"),
        ]
    )
    with store.connect(database) as connection:
        connection.execute("BEGIN IMMEDIATE")
        if connection.execute("SELECT 1 FROM gateway_requests LIMIT 1").fetchone():
            raise ValueError("Seed the demonstration into an empty database")

        requests = []
        attempts = []
        for project_id, route_id, fault in routes:
            for index in range(100):
                request_id = f"{route_id}-{index:03}"
                finished_at = window_end - 1 - index
                gateway_limited = fault == "local" and index < 30
                requests.append(
                    (
                        project_id,
                        request_id,
                        route_id,
                        finished_at,
                        429 if gateway_limited else 200,
                        gateway_limited,
                    )
                )
                if fault == "upstream" and index < 30:
                    attempts.extend(
                        [
                            (project_id, request_id, 1, "provider-a", 429),
                            (project_id, request_id, 2, "provider-b", 200),
                        ]
                    )
                elif not gateway_limited:
                    provider = "provider-a" if index < 80 else "provider-b"
                    attempts.append((project_id, request_id, 1, provider, 200))

        connection.executemany(
            """
            INSERT INTO gateway_requests
                (project_id, request_id, route_id, finished_at, client_status, gateway_rate_limited)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            requests,
        )
        connection.executemany(
            """
            INSERT INTO upstream_attempts (project_id, request_id, attempt_number, provider, status)
            VALUES (?, ?, ?, ?, ?)
            """,
            attempts,
        )


class ReservationRequest(BaseModel):
    attempt_id: UUID
    model: str = Field(min_length=1, max_length=200)
    input_tokens: int = Field(ge=0, le=2**31 - 1)
    max_output_tokens: int = Field(gt=0, le=2**31 - 1)


class SettlementRequest(BaseModel):
    actual_tokens: int = Field(ge=0, le=2**31 - 1)


IncidentToken = Annotated[str | None, Header(alias=INCIDENT_TOKEN_HEADER)]


def _require_bearer(authorization: str | None, setting: str, receiver: str) -> None:
    expected = os.environ.get(setting)
    if not expected:
        raise HTTPException(status_code=503, detail=f"The {receiver} receiver is not configured")
    if not hmac.compare_digest((authorization or "").encode(), f"Bearer {expected}".encode()):
        raise HTTPException(status_code=401, detail=f"Invalid {receiver} credentials")


def create_app(database: Path) -> FastAPI:
    app = FastAPI(title="LLM gateway diagnostics fixture")

    @app.post("/ops/alerts/alertmanager")
    def alertmanager(webhook: alerts.AlertmanagerWebhook, authorization: Annotated[str | None, Header()] = None):
        _require_bearer(authorization, "GATEWAY_ALERTMANAGER_TOKEN", "Alertmanager")
        return {"incidents_created": alerts.ingest(database, webhook, int(time.time()))}

    @app.post("/ops/telemetry/requests")
    def record_requests(batch: telemetry.RequestBatch, authorization: Annotated[str | None, Header()] = None):
        _require_bearer(authorization, "GATEWAY_TELEMETRY_TOKEN", "gateway telemetry")
        try:
            return {"requests_added": telemetry.ingest(database, batch)}
        except telemetry.ConflictingSample as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    def evidence_scope(token: str | None, requested_project: str | None):
        if not token:
            if requested_project and requested_project != store.DEFAULT_PROJECT:
                raise HTTPException(status_code=401, detail="An investigation lease is required")
            return store.DEFAULT_PROJECT, None
        with store.connect(database) as connection:
            incident = store.active_claim(connection, token, int(time.time()))
        if incident is None:
            raise HTTPException(status_code=401, detail="The investigation lease is unavailable")
        project_id = incident["project_id"]
        if requested_project and project_id != requested_project:
            raise HTTPException(status_code=403, detail="The project is outside the investigation scope")
        return project_id, incident

    @app.get("/ops/route-metrics")
    def route_metrics(
        route_id: Annotated[str, Query(min_length=1, max_length=128)],
        window_start: int,
        window_end: int,
        project_id: Annotated[str | None, Query(max_length=128)] = None,
        kind: store.IncidentKind = "rate_limit",
        incident_token: IncidentToken = None,
    ):
        if not 0 < window_end - window_start <= 3600:
            raise HTTPException(
                status_code=422, detail="Use a time window of 1–3600 seconds"
            )
        project_id, incident = evidence_scope(incident_token, project_id)
        if incident is not None and (
            route_id != incident["route_id"]
            or window_start < incident["window_start"]
            or window_end > incident["window_end"]
        ):
            raise HTTPException(status_code=403, detail="The metrics are outside the investigation scope")
        return store.route_metrics(
            database, route_id, window_start, window_end,
            project_id=project_id, kind=incident["kind"] if incident is not None else kind,
        )

    @app.get("/ops/request-trace")
    def request_trace(
        request_id: Annotated[str, Query(min_length=1, max_length=128)],
        project_id: Annotated[str | None, Query(max_length=128)] = None,
        incident_token: IncidentToken = None,
    ):
        project_id, incident = evidence_scope(incident_token, project_id)
        trace = store.request_trace(database, request_id, project_id=project_id)
        if trace is None or (incident is not None and (
            trace["route_id"] != incident["route_id"]
            or not incident["window_start"] <= trace["finished_at"] < incident["window_end"]
        )):
            raise HTTPException(status_code=404, detail="No matching request in the investigation scope")
        return trace

    @app.post("/ops/model-budget/reservations")
    def reserve(request: ReservationRequest, incident_token: IncidentToken = None):
        try:
            timeout_seconds = budget.reserve(
                database, incident_token or "", str(request.attempt_id), request.model,
                request.input_tokens, request.max_output_tokens, int(time.time()),
            )
        except budget.InactiveClaim as error:
            raise HTTPException(status_code=401, detail=str(error)) from error
        except budget.BudgetExhausted as error:
            raise HTTPException(status_code=429, detail=str(error)) from error
        except budget.ReservationConflict as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        return {"timeout_seconds": timeout_seconds}

    @app.post("/ops/model-budget/reservations/{attempt_id}/settle", status_code=204)
    def settle(attempt_id: UUID, request: SettlementRequest, incident_token: IncidentToken = None):
        try:
            budget.settle(database, incident_token or "", str(attempt_id), request.actual_tokens)
        except budget.InactiveClaim as error:
            raise HTTPException(status_code=401, detail=str(error)) from error
        except budget.ReservationConflict as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    return app
