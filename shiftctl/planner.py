"""Split weight changes into safe steps, and build, write and read the plan file."""

import contextlib
import hashlib
import json
import os
from pathlib import Path

from .config import Config, InputError, Policy, is_hostname, is_int, weight_problems

PLAN_FORMAT = 1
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


def same_weights(a: Weights, b: Weights) -> bool:
    """Compare weights, treating a missing CDN as weight 0."""
    return all(a.get(cdn, 0) == b.get(cdn, 0) for cdn in a.keys() | b.keys())


def build_plan(policies: list[Policy], live: dict[str, dict], config: Config) -> dict:
    """Compare desired with live state. Every policy must have a live record."""
    changes, unchanged, problems = [], [], []

    for policy in sorted(policies, key=lambda p: p.hostname):
        record = live[policy.hostname]
        # a CDN we no longer configure may still be live, and must be drained in steps too
        found = weight_problems(record.get("weights"), record.get("weights") or ())

        if not is_int(record.get("version"), 0):
            found.append("version must be an integer")

        if found:
            problems += [f"{policy.file}: {policy.hostname}: live record: {p}" for p in found]
            continue

        if same_weights(record["weights"], policy.weights):
            unchanged.append(policy.hostname)
            continue

        cdns = sorted(record["weights"].keys() | policy.weights.keys())
        start = {cdn: record["weights"].get(cdn, 0) for cdn in cdns}
        target = {cdn: policy.weights.get(cdn, 0) for cdn in cdns}
        changes.append(
            {
                "hostname": policy.hostname,
                "owner": policy.owner,
                "version": record["version"],
                "max_step": policy.max_step,
                "start": start,
                "steps": compute_steps(start, target, policy.max_step),
                "target": target,
            }
        )

    if problems:
        raise InputError(*problems)

    return {
        "format": PLAN_FORMAT,
        "api_base_url": config.base_url,
        "changes": changes,
        "unchanged": unchanged,
        "unmanaged": sorted(live.keys() - {p.hostname for p in policies}),
    }


def plan_checksum(plan: dict) -> str:
    body = {key: value for key, value in plan.items() if key != "checksum"}
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(canonical.encode()).hexdigest()


def write_plan(plan: dict, path: Path) -> None:
    """Write through a temporary file, so a crash cannot leave half a plan."""
    temporary = Path(f"{path}.{os.getpid()}.tmp")

    try:
        document = {**plan, "checksum": plan_checksum(plan)}
        temporary.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, path)
    except OSError as exc:
        with contextlib.suppress(OSError):
            temporary.unlink()

        raise InputError(f"{path}: cannot write plan: {exc}") from exc


def read_plan(path: Path, config: Config) -> dict:
    try:
        plan = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        raise InputError(f"{path}: cannot read plan: {exc}") from exc

    if not isinstance(plan, dict) or plan.get("checksum") != plan_checksum(plan):
        raise InputError(f"{path}: checksum mismatch, the plan was edited or corrupted")

    if plan.get("format") != PLAN_FORMAT:
        raise InputError(f"{path}: unsupported plan format {plan.get('format')!r}")

    if plan.get("api_base_url") != config.base_url:
        raise InputError(
            f"{path}: plan was made for {plan.get('api_base_url')}, "
            f"but the config points at {config.base_url}"
        )

    try:
        hosts = [change["hostname"] for change in plan["changes"]]
        problems = [
            f"{path}: {change['hostname']}: {problem}"
            for change in plan["changes"]
            for problem in _change_problems(change, config)
        ]

        for title in ("unchanged", "unmanaged"):
            if not all(isinstance(host, str) for host in plan[title]):
                problems.append(f"{path}: {title} must list hostnames")

        if len(set(hosts)) != len(hosts):
            problems.append(f"{path}: a hostname appears twice")
    except (KeyError, TypeError, AttributeError) as exc:
        raise InputError(f"{path}: plan is malformed: {exc!r}") from exc

    if problems:
        raise InputError(*problems)

    return plan


def _change_problems(change: dict, config: Config) -> list[str]:
    """The checksum is not a signature, so check that the steps are safe as well."""
    start, steps, target = change["start"], change["steps"], change["target"]
    problems = []

    if not is_hostname(change["hostname"]):
        problems.append("invalid hostname")

    if not isinstance(change["owner"], str):
        problems.append("invalid owner")

    if not is_int(change["version"], 0) or not is_int(change["max_step"], 1, 100):
        problems.append("invalid version or max_step")

    for weights in (start, *steps, target):
        problems += weight_problems(weights, start)

    if problems:
        return problems

    problems += [
        f"unknown CDN {c!r} in target" for c, v in target.items() if v and c not in config.cdns
    ]

    if not steps or steps[-1] != target:
        problems.append("the last step is not the target")

    for before, after in zip([start, *steps], steps, strict=False):
        if before.keys() != after.keys():
            problems.append("steps do not name the same CDNs")
        elif any(abs(after[c] - before[c]) > change["max_step"] for c in after):
            problems.append("a step changes a weight by more than max_step")

    return problems
