import dataclasses

import pytest

from shiftctl.api import ApiError
from shiftctl.apply import judge_health


def health(requests, errors, cdn="bravo"):
    return {"alpha": {"requests": 9000, "errors_5xx": 9}} | {
        cdn: {"requests": requests, "errors_5xx": errors}
    }


@pytest.mark.parametrize(
    "requests, errors, failed, unjudged",
    [
        (10000, 200, False, []),  # exactly 2% is allowed
        (10000, 201, True, []),
        (500, 11, True, []),  # exactly min_requests is enough to judge
        (499, 499, False, ["bravo"]),
        (0, 0, False, ["bravo"]),
    ],
)
def test_limits(config, requests, errors, failed, unjudged):
    failures, few = judge_health({"alpha": 50, "bravo": 50}, health(requests, errors), config)
    assert bool(failures) is failed and few == unjudged


def test_cdn_with_weight_zero_is_ignored(config):
    assert judge_health({"alpha": 100, "bravo": 0}, health(9000, 9000), config) == ([], [])


def test_every_cdn_with_weight_is_judged_not_only_the_receiving_one(config):
    failures, _ = judge_health({"alpha": 1, "bravo": 99}, health(9000, 900, "alpha"), config)
    assert "alpha has 10.00% 5xx over 9000 requests" in failures[0]


def test_cdn_missing_from_health_is_unjudged(config):
    assert judge_health({"charlie": 100}, {}, config) == ([], ["charlie"])


def test_zero_requests_never_divides_by_zero(config):
    settings = dataclasses.replace(config, min_requests=0)
    assert judge_health({"bravo": 100}, health(0, 0), settings) == ([], ["bravo"])


@pytest.mark.parametrize("stats", [None, [], {}, {"requests": "9", "errors_5xx": 0}])
def test_malformed_data_is_an_error_not_a_pass(config, stats):
    with pytest.raises(ApiError):
        judge_health({"bravo": 100}, {"bravo": stats}, config)
