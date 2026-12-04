from collections import Counter
from dataclasses import dataclass
from math import ceil
from typing import Any


@dataclass(frozen=True)
class Provider:
    capacity: int
    latency_ms: int
    cost_units: int


PROVIDERS = {
    "provider-a": Provider(capacity=50, latency_ms=120, cost_units=1),
    "provider-b": Provider(capacity=75, latency_ms=160, cost_units=2),
}
REQUESTS = 100
REJECTION_LATENCY_MS = 50


def simulate(weight_a: int) -> dict[str, Any]:
    """Replay the demo's target traffic against fixed mock provider behaviour."""
    if not 0 <= weight_a <= 100:
        raise ValueError("Provider A weight must be between 0 and 100")

    primary = {"provider-a": weight_a, "provider-b": REQUESTS - weight_a}
    completed: Counter[str] = Counter()
    fallbacks: Counter[str] = Counter()
    latencies = []
    upstream_429 = 0
    for provider, count in primary.items():
        accepted = min(count, PROVIDERS[provider].capacity)
        completed[provider] = accepted
        latencies.extend([PROVIDERS[provider].latency_ms] * accepted)
        rejected = count - accepted
        upstream_429 += rejected
        alternate = "provider-b" if provider == "provider-a" else "provider-a"
        fallbacks[alternate] = rejected

    for provider, count in fallbacks.items():
        remaining = PROVIDERS[provider].capacity - completed[provider]
        accepted = min(remaining, count)
        completed[provider] += accepted
        latencies.extend([REJECTION_LATENCY_MS + PROVIDERS[provider].latency_ms] * accepted)
        upstream_429 += count - accepted

    headroom = all(count <= PROVIDERS[name].capacity * 0.8 for name, count in primary.items())
    return {
        "primary_weights": primary,
        "requests": REQUESTS,
        "successful_requests": len(latencies),
        "upstream_attempts": REQUESTS + fallbacks.total(),
        "upstream_429": upstream_429,
        "p95_success_ms": sorted(latencies)[ceil(len(latencies) * 0.95) - 1],
        "cost_units": sum(count * PROVIDERS[name].cost_units for name, count in completed.items()),
        "capacity_headroom": headroom,
    }


def compare(weight_a: int, cost_budget: int, *, baseline_weight_a: int = 80) -> dict[str, Any]:
    baseline = simulate(weight_a=baseline_weight_a)
    candidate = simulate(weight_a)
    gates = {
        "capacity_headroom": candidate["capacity_headroom"],
        "maintains_successes": candidate["successful_requests"] >= baseline["successful_requests"],
        "within_cost_budget": candidate["cost_units"] <= cost_budget,
    }
    return {
        "baseline": baseline,
        "candidate": candidate,
        "cost_budget": cost_budget,
        "gates": gates,
        "eligible_for_review": all(gates.values()),
    }
