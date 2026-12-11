from dataclasses import dataclass
from pathlib import Path

from examples.llm_gateway import store


@dataclass(frozen=True)
class Limits:
    incident_tokens: int = 15_000
    incident_calls: int = 4
    daily_tokens: int = 150_000


class InactiveClaim(Exception):
    pass


class BudgetExhausted(Exception):
    pass


class ReservationConflict(Exception):
    pass


DIAGNOSIS_SECONDS = 90
SECONDS_PER_DAY = 86_400


def set_limits(database: Path, project_id: str, limits: Limits) -> None:
    with store.connect(database) as connection:
        connection.execute(
            """
            INSERT INTO gateway_budget_limits VALUES (?, ?, ?, ?)
            ON CONFLICT (project_id) DO UPDATE SET
                incident_tokens = excluded.incident_tokens,
                incident_calls = excluded.incident_calls,
                daily_tokens = excluded.daily_tokens
            """,
            (project_id, limits.incident_tokens, limits.incident_calls, limits.daily_tokens),
        )


def reserve(
    database: Path,
    token: str,
    attempt_id: str,
    model: str,
    input_tokens: int,
    max_output_tokens: int,
    now: int,
) -> int:
    """Atomically debit the incident and project budgets before a model attempt."""
    with store.connect(database) as connection:
        connection.execute("BEGIN IMMEDIATE")
        incident = store.active_claim(connection, token, now)
        if incident is None:
            raise InactiveClaim("The investigation lease is missing or expired")

        project_id = incident["project_id"]
        row = connection.execute(
            "SELECT incident_tokens, incident_calls, daily_tokens FROM gateway_budget_limits "
            "WHERE project_id = ?",
            (project_id,),
        ).fetchone()
        limits = Limits(**dict(row)) if row is not None else Limits()
        totals = connection.execute(
            """
            SELECT COUNT(*) AS calls, COALESCE(SUM(COALESCE(actual_tokens, reserved_tokens)), 0)
                                     AS tokens,
                   MIN(reserved_at) AS started_at
            FROM gateway_model_usage WHERE incident_id = ?
            """,
            (incident["id"],),
        ).fetchone()
        started_at = totals["started_at"] if totals["started_at"] is not None else now
        seconds_left = min(started_at + DIAGNOSIS_SECONDS, incident["lease_until"]) - now
        if seconds_left <= 0:
            raise BudgetExhausted("The incident investigation deadline was reached")

        required = input_tokens + max_output_tokens
        previous = connection.execute(
            """
            SELECT incident_id, claim_token, model, reserved_tokens, max_output_tokens, actual_tokens
            FROM gateway_model_usage WHERE attempt_id = ?
            """,
            (attempt_id,),
        ).fetchone()
        if previous is not None:
            expected = (incident["id"], token, model, required, max_output_tokens, None)
            if tuple(previous) != expected:
                raise ReservationConflict("The attempt ID is already in use")
            return seconds_left

        if totals["calls"] >= limits.incident_calls or totals["tokens"] + required > limits.incident_tokens:
            raise BudgetExhausted("The incident model budget was reached")

        day_start = now - now % SECONDS_PER_DAY
        daily_tokens = connection.execute(
            """
            SELECT COALESCE(SUM(COALESCE(actual_tokens, reserved_tokens)), 0)
            FROM gateway_model_usage WHERE project_id = ? AND reserved_at >= ?
            """,
            (project_id, day_start),
        ).fetchone()[0]
        if daily_tokens + required > limits.daily_tokens:
            raise BudgetExhausted("The project daily model budget was reached")

        connection.execute(
            """
            INSERT INTO gateway_model_usage (
                attempt_id, incident_id, project_id, claim_token, model, reserved_at,
                reserved_tokens, max_output_tokens
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (attempt_id, incident["id"], project_id, token, model, now, required, max_output_tokens),
        )
    return seconds_left


def settle(database: Path, token: str, attempt_id: str, actual_tokens: int) -> None:
    with store.connect(database) as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT actual_tokens FROM gateway_model_usage WHERE attempt_id = ? AND claim_token = ?",
            (attempt_id, token),
        ).fetchone()
        if row is None:
            raise InactiveClaim("The model attempt does not belong to this lease")
        if row["actual_tokens"] is None:
            connection.execute(
                "UPDATE gateway_model_usage SET actual_tokens = ? WHERE attempt_id = ?",
                (actual_tokens, attempt_id),
            )
        elif row["actual_tokens"] != actual_tokens:
            raise ReservationConflict("The attempt was settled with different usage")


def usage(database: Path) -> list[dict]:
    with store.connect(database) as connection:
        return [
            dict(row)
            for row in connection.execute(
                """
                SELECT project_id, incident_id, COUNT(*) AS model_attempts,
                       COALESCE(SUM(actual_tokens), 0) AS used_tokens,
                       SUM(CASE WHEN actual_tokens IS NULL THEN reserved_tokens ELSE 0 END)
                           AS reserved_tokens
                FROM gateway_model_usage GROUP BY project_id, incident_id
                ORDER BY project_id, incident_id
                """
            )
        ]
