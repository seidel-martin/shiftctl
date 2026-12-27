import math
import random

import pytest

from shiftctl.planner import compute_steps


def w(alpha, bravo, charlie=0):
    return {"alpha": alpha, "bravo": bravo, "charlie": charlie}


@pytest.mark.parametrize(
    "start, target, max_step, expected",
    [
        (w(100, 0), w(50, 50), 25, [w(75, 25), w(50, 50)]),  # example from the brief
        (w(80, 20), w(20, 80), 30, [w(50, 50), w(20, 80)]),
        (w(60, 30, 10), w(50, 50), 10, [w(55, 40, 5), w(50, 50)]),
        (w(100, 0), w(0, 100), 100, [w(0, 100)]),
        (w(100, 0), w(90, 10), 25, [w(90, 10)]),
        (w(50, 50), w(50, 50), 25, []),
    ],
)
def test_known_steps(start, target, max_step, expected):
    assert compute_steps(start, target, max_step) == expected


def split(rng, count):
    cuts = sorted(rng.randint(0, 100) for _ in range(count - 1))
    return [b - a for a, b in zip([0, *cuts], [*cuts, 100], strict=True)]


def test_step_rules_hold_for_random_changes():
    rng = random.Random(1)

    for _ in range(5000):
        cdns = [f"cdn{i}" for i in range(rng.randint(2, 7))]
        start = dict(zip(cdns, split(rng, len(cdns)), strict=True))
        target = dict(zip(cdns, split(rng, len(cdns)), strict=True))
        max_step = rng.randint(1, 100)
        steps = compute_steps(start, target, max_step)
        case = (start, target, max_step, steps)

        largest = max(abs(target[c] - start[c]) for c in cdns)
        assert len(steps) == math.ceil(largest / max_step), case
        assert [start, *steps][-1] == target, case

        for before, after in zip([start, *steps], steps, strict=False):
            assert sum(after.values()) == 100, case

            for cdn in cdns:
                assert abs(after[cdn] - before[cdn]) <= max_step, case
                # never overshoots, so no CDN gets more traffic than start or target gave it
                assert min(start[cdn], target[cdn]) <= after[cdn], case
                assert after[cdn] <= max(start[cdn], target[cdn]), case

        shuffled = {c: start[c] for c in reversed(cdns)}
        assert compute_steps(shuffled, target, max_step) == steps, case
