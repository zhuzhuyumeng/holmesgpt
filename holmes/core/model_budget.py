from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from uuid import uuid4

import requests  # type: ignore


INCIDENT_TOKEN_HEADER = "X-Holmes-Incident-Token"
INCIDENT_LEASE_REQUIRED = "investigation_lease_required"


class ModelBudgetExceeded(Exception):
    pass


class ModelBudgetUnavailable(Exception):
    pass


@dataclass(frozen=True)
class BudgetPermit:
    attempt_id: str
    timeout_seconds: int


@dataclass(frozen=True)
class ModelBudgetClient:
    url: str
    token: str

    def _post(self, path: str, payload: dict) -> requests.Response:
        try:
            response = requests.post(
                f"{self.url.rstrip('/')}{path}",
                headers={INCIDENT_TOKEN_HEADER: self.token},
                json=payload,
                timeout=5,
                allow_redirects=False,
            )
        except requests.RequestException as error:
            raise ModelBudgetUnavailable("The model budget service is unavailable") from error
        if response.status_code == 429:
            raise ModelBudgetExceeded("The model budget or diagnosis deadline was reached")
        if not 200 <= response.status_code < 300:
            raise ModelBudgetUnavailable(
                f"The model budget service returned HTTP {response.status_code}"
            )
        return response

    def reserve(self, model: str, input_tokens: int, max_output_tokens: int) -> BudgetPermit:
        attempt_id = str(uuid4())
        response = self._post(
            "/reservations",
            {
                "attempt_id": attempt_id,
                "model": model,
                "input_tokens": input_tokens,
                "max_output_tokens": max_output_tokens,
            },
        )
        try:
            timeout_seconds = int(response.json()["timeout_seconds"])
        except (ValueError, TypeError, KeyError) as error:
            raise ModelBudgetUnavailable("The budget service returned an invalid permit") from error
        if timeout_seconds <= 0:
            raise ModelBudgetUnavailable("The model attempt permit expired")
        return BudgetPermit(attempt_id, timeout_seconds)

    def settle(self, permit: BudgetPermit, actual_tokens: int) -> None:
        self._post(f"/reservations/{permit.attempt_id}/settle", {"actual_tokens": actual_tokens})


_model_budget: ContextVar[ModelBudgetClient | None] = ContextVar("model_budget", default=None)


@contextmanager
def model_budget_scope(client: ModelBudgetClient | None) -> Iterator[None]:
    previous = _model_budget.set(client)
    try:
        yield
    finally:
        _model_budget.reset(previous)


def current_model_budget() -> ModelBudgetClient | None:
    return _model_budget.get()
