from collections.abc import Callable
import json
from pathlib import Path
import time
from uuid import uuid4

import requests

from examples.llm_gateway import store


def claim(database: Path, now: int) -> dict | None:
    with store.connect(database) as connection:
        delivery = connection.execute(
            """
            UPDATE gateway_notifications SET claim_token = ?, lease_until = ?
            WHERE id = (
                SELECT id FROM gateway_notifications
                WHERE delivered_at IS NULL AND retry_at <= ? AND lease_until <= ?
                ORDER BY incident_id LIMIT 1
            )
            RETURNING id, incident_id, claim_token
            """,
            (uuid4().hex, now + 30, now, now),
        ).fetchone()
        if delivery is None:
            return None
        incident = connection.execute(
            """
            SELECT project_id, route_id, kind, window_start, window_end
            FROM gateway_incidents WHERE id = ?
            """,
            (delivery["incident_id"],),
        ).fetchone()
    return {**dict(delivery), **dict(incident)}


def complete(database: Path, delivery: dict, now: int, error: str | None = None) -> bool:
    with store.connect(database) as connection:
        updated = connection.execute(
            """
            UPDATE gateway_notifications SET delivered_at = ?, retry_at = ?, last_error = ?,
                                             claim_token = NULL, lease_until = 0
            WHERE id = ? AND claim_token = ?
            """,
            (None if error else now, now + 30 if error else 0, error, delivery["id"], delivery["claim_token"]),
        ).rowcount
    return updated == 1


def notify_pending(
    database: Path, webhook_url: str | None = None, *, on_progress: Callable[[], None] | None = None
) -> dict:
    delivered = []
    errors = []
    while delivery := claim(database, int(time.time())):
        event = {key: value for key, value in delivery.items() if key != "claim_token"}
        try:
            if webhook_url:
                response = requests.post(
                    webhook_url, json=event, headers={"Idempotency-Key": delivery["id"]}, timeout=8
                )
                response.raise_for_status()
            else:
                print(json.dumps({"oncall_alert": event}), flush=True)
        except requests.RequestException as error:
            message = str(error)[:300]
            complete(database, delivery, int(time.time()), message)
            errors.append({"notification_id": delivery["id"], "message": message})
        else:
            if complete(database, delivery, int(time.time())):
                delivered.append(delivery["id"])
        if on_progress is not None:
            on_progress()
    return {"notifications_delivered": delivered, "notification_errors": errors}
