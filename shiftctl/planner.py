"""Split weight changes into safe steps."""

Weights = dict[str, int]


def compute_steps(start: Weights, target: Weights, max_step: int) -> list[Weights]:
    """Move start to target in ceil(largest change / max_step) integer steps.

    Rounding a straight line can move a CDN by more than max_step, so whole points are
    moved instead. In each step a CDN moves at least what the remaining steps could not
    cover, and at most max_step. Spreading the total evenly always fits those limits.
    """
    current = dict(start)
    steps = []
    remaining_steps = -(-max(abs(target[c] - start[c]) for c in start) // max_step)
    for later_steps in range(remaining_steps - 1, -1, -1):
        left = {c: target[c] - current[c] for c in sorted(current)}
        points = -(-sum(d for d in left.values() if d > 0) // (later_steps + 1))
        following = dict(current)
        for sign in (1, -1):
            side = {c: d * sign for c, d in left.items() if d * sign > 0}
            move = {c: max(0, d - later_steps * max_step) for c, d in side.items()}
            for _ in range(points - sum(move.values())):
                open_cdns = [c for c in side if move[c] < min(max_step, side[c])]
                move[max(open_cdns, key=lambda c: side[c] - move[c])] += 1
            for cdn, amount in move.items():
                following[cdn] += sign * amount
        steps.append(following)
        current = following
    return steps
