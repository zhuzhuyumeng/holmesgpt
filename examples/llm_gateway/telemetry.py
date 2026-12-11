from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from examples.llm_gateway import store


Identifier = Annotated[str, Field(min_length=1, max_length=128)]
HttpStatus = Annotated[int, Field(ge=100, le=599)]


class UpstreamAttempt(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: Identifier
    status: HttpStatus | None = None
    error_type: Literal["timeout", "connection_error", "cancelled", "other"] | None = None

    @model_validator(mode="after")
    def validate_outcome(self) -> "UpstreamAttempt":
        if self.status is None and self.error_type is None:
            raise ValueError("An upstream attempt requires an HTTP status or an error type")
        return self


class RequestSample(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: Identifier
    route_id: Identifier
    request_id: Identifier
    finished_at: int = Field(ge=0, le=2**63 - 1)
    client_status: HttpStatus
    gateway_rate_limited: bool = False
    ttft_ms: int | None = Field(default=None, ge=0, le=2**31 - 1)
    attempts: list[UpstreamAttempt] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def validate_local_limit(self) -> "RequestSample":
        if self.gateway_rate_limited and (self.client_status != 429 or self.attempts):
            raise ValueError("Gateway-local rate limiting requires HTTP 429 and no upstream attempts")
        return self


class RequestBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    requests: list[RequestSample] = Field(min_length=1, max_length=500)


class ConflictingSample(ValueError):
    pass


def ingest(database: Path, batch: RequestBatch) -> int:
    added = 0
    with store.connect(database) as connection:
        connection.execute("BEGIN IMMEDIATE")
        for sample in batch.requests:
            key = (sample.project_id, sample.request_id)
            request = (sample.route_id, sample.finished_at, sample.client_status, sample.gateway_rate_limited, sample.ttft_ms)
            attempts = [
                (number, attempt.provider, attempt.status, attempt.error_type)
                for number, attempt in enumerate(sample.attempts, 1)
            ]
            inserted = connection.execute(
                """
                INSERT INTO gateway_requests (
                    project_id, request_id, route_id, finished_at, client_status, gateway_rate_limited, ttft_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (project_id, request_id) DO NOTHING
                """,
                (*key, *request),
            ).rowcount
            if inserted:
                connection.executemany(
                    """
                    INSERT INTO upstream_attempts (project_id, request_id, attempt_number, provider, status, error_type)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    ((*key, *attempt) for attempt in attempts),
                )
                added += 1
                continue
            saved_request = connection.execute(
                """
                SELECT route_id, finished_at, client_status, gateway_rate_limited, ttft_ms
                FROM gateway_requests WHERE project_id = ? AND request_id = ?
                """,
                key,
            ).fetchone()
            saved_attempts = connection.execute(
                """
                SELECT attempt_number, provider, status, error_type FROM upstream_attempts
                WHERE project_id = ? AND request_id = ? ORDER BY attempt_number
                """,
                key,
            ).fetchall()
            if tuple(saved_request) != request or [tuple(attempt) for attempt in saved_attempts] != attempts:
                raise ConflictingSample("This project and request ID already have different telemetry")
    return added
