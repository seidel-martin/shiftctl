"""Execute a reviewed plan: write a step, soak, check health, continue or roll back."""

from .api import ApiError
from .config import Config, is_int
from .planner import Weights


def judge_health(weights: Weights, health: dict, config: Config) -> tuple[list[str], list[str]]:
    """Return (failures, CDNs with too few requests to judge) for CDNs with weight above 0."""
    failures, unjudged = [], []
    for cdn, weight in sorted(weights.items()):
        if weight == 0:
            continue
        stats = health.get(cdn, {"requests": 0, "errors_5xx": 0})
        requests = stats.get("requests") if isinstance(stats, dict) else None
        errors = stats.get("errors_5xx") if isinstance(stats, dict) else None
        if not is_int(requests, 0) or not is_int(errors, 0):
            raise ApiError(f"malformed health data for {cdn}")
        if requests == 0 or requests < config.min_requests:
            unjudged.append(cdn)
        elif errors / requests > config.max_error_ratio:
            failures.append(
                f"{cdn} has {errors / requests:.2%} 5xx over {requests} requests, "
                f"limit {config.max_error_ratio:.2%}"
            )
    return failures, unjudged
