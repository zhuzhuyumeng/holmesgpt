from datetime import timezone
from pathlib import Path
from typing import Literal

from pydantic import AwareDatetime, BaseModel, Field, model_validator

from examples.llm_gateway import store


class Alert(BaseModel):
    status: Literal["firing", "resolved"]
    labels: dict[str, str]
    fingerprint: str = Field(min_length=1, max_length=128)
    starts_at: AwareDatetime = Field(alias="startsAt")
    ends_at: AwareDatetime | None = Field(default=None, alias="endsAt")

    @model_validator(mode="after")
    def check_gateway_labels(self):
        if self.labels.get("alertname") != "GatewayRateLimit":
            return self
        if any(not 1 <= len(self.labels.get(key, "")) <= 128 for key in ("project_id", "route_id")):
            raise ValueError("GatewayRateLimit requires project_id and route_id labels")
        if self.status == "resolved" and (self.ends_at is None or self.ends_at < self.starts_at):
            raise ValueError("A resolved alert requires endsAt at or after startsAt")
        return self


class AlertmanagerWebhook(BaseModel):
    alerts: list[Alert]


def ingest(database: Path, webhook: AlertmanagerWebhook, now: int) -> list[int]:
    """Start each Alertmanager occurrence once, retaining resolution on replay."""
    created = []
    with store.connect(database) as connection:
        connection.execute("BEGIN IMMEDIATE")
        for alert in webhook.alerts:
            if alert.labels.get("alertname") != "GatewayRateLimit":
                continue
            start = alert.starts_at.astimezone(timezone.utc)
            window_end = int(start.timestamp())
            source_key = f"alertmanager:{alert.fingerprint}:{start.isoformat()}"
            resolved_at = int(alert.ends_at.timestamp()) if alert.status == "resolved" and alert.ends_at else None
            row = connection.execute(
                """
                INSERT INTO gateway_incidents (
                    project_id, route_id, source_key, window_start, window_end, last_seen_at, queued_at, resolved_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (project_id, route_id, source_key) WHERE source_key <> 'sql'
                    DO NOTHING
                RETURNING id
                """,
                (
                    alert.labels["project_id"], alert.labels["route_id"], source_key,
                    window_end - 300, window_end, now, now, resolved_at,
                ),
            ).fetchone()
            if row is not None and resolved_at is None:
                created.append(row["id"])
            elif row is None:
                connection.execute(
                    """
                    UPDATE gateway_incidents SET last_seen_at = MAX(last_seen_at, ?),
                                                 resolved_at = COALESCE(resolved_at, ?)
                    WHERE project_id = ? AND route_id = ? AND source_key = ?
                    """,
                    (now, resolved_at, alert.labels["project_id"], alert.labels["route_id"], source_key),
                )
    return created
