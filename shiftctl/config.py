"""Load and validate shiftctl.yaml and the desired-state files."""

import math
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import yaml

_LABEL = r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?"
_HOSTNAME = re.compile(rf"(?=.{{1,253}}\Z){_LABEL}(\.{_LABEL})+")


class InputError(Exception):
    """Invalid input or a failed pre-check. Nothing was written to the API."""

    def __init__(self, *problems: str):
        super().__init__("; ".join(problems))
        self.problems = list(problems)


@dataclass(frozen=True)
class Config:
    base_url: str
    token_env: str
    timeout_seconds: float
    cdns: tuple[str, ...]
    max_step: int
    max_error_ratio: float
    min_requests: int
    soak_seconds: float
    concurrency: int


@dataclass(frozen=True)
class Policy:
    file: str
    owner: str
    hostname: str
    weights: dict[str, int]
    max_step: int


class _StrictLoader(yaml.SafeLoader):
    """PyYAML keeps the last of two duplicate keys, which would hide a typo in a weight."""

    def construct_mapping(self, node, deep=False):
        seen = set()

        for key_node, _ in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":
                continue

            key = self.construct_object(key_node, deep=True)

            if isinstance(key, str) and key in seen:
                raise yaml.constructor.ConstructorError(
                    None, None, f"duplicate key {key!r}", key_node.start_mark
                )

            if isinstance(key, str):
                seen.add(key)

        return super().construct_mapping(node, deep)


def _load_yaml(path: Path):
    try:
        return yaml.load(path.read_text(encoding="utf-8"), Loader=_StrictLoader)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise InputError(f"{path}: cannot read YAML: {' '.join(str(exc).split())}") from exc


def is_int(value, low: int, high: float = math.inf) -> bool:
    # bool is a subclass of int, and `alpha: true` is not a weight
    return isinstance(value, int) and not isinstance(value, bool) and low <= value <= high


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def is_hostname(value) -> bool:
    return isinstance(value, str) and _HOSTNAME.fullmatch(value) is not None


def weight_problems(weights, cdns) -> list[str]:
    if not isinstance(weights, dict) or not weights:
        return ["weights must be a non-empty mapping of CDN to weight"]

    problems = [f"unknown CDN {cdn!r}" for cdn in weights if cdn not in cdns]
    bad = [cdn for cdn, value in weights.items() if not is_int(value, 0, 100)]
    problems += [
        f"weight for {cdn!r} must be an integer from 0 to 100, got {weights[cdn]!r}" for cdn in bad
    ]

    if not bad and sum(weights.values()) != 100:
        problems.append(f"weights must sum to 100, got {sum(weights.values())}")

    return problems


def _is_base_url(value) -> bool:
    if not isinstance(value, str):
        return False

    try:
        parts = urlsplit(value)
        return parts.scheme in ("http", "https") and bool(parts.hostname) and parts.port != 0
    except ValueError:
        return False


def load_config(path: Path) -> Config:
    raw = _load_yaml(path)

    if not isinstance(raw, dict):
        raise InputError(f"{path}: must be a mapping")

    problems = []

    def get(key: str, valid, expected: str):
        value = raw

        for part in key.split("."):
            value = value.get(part) if isinstance(value, dict) else None

        if not valid(value):
            problems.append(f"{path}: {key} must be {expected}, got {value!r}")

        return value

    base_url = get("api.base_url", _is_base_url, "an http(s) URL")
    token_env = get("api.token_env", lambda v: isinstance(v, str) and v, "a variable name")
    timeout = get("api.timeout_seconds", lambda v: _is_number(v) and v > 0, "a number above 0")
    cdns = get(
        "cdns",
        lambda v: (
            isinstance(v, list)
            and v
            and all(isinstance(c, str) and c for c in v)
            and len(set(v)) == len(v)
        ),
        "a non-empty list of unique names",
    )
    max_step = get("defaults.max_step", lambda v: is_int(v, 1, 100), "an integer from 1 to 100")
    ratio = get(
        "health.max_error_ratio", lambda v: _is_number(v) and 0 <= v <= 1, "a number from 0 to 1"
    )
    min_requests = get("health.min_requests", lambda v: is_int(v, 0), "an integer of 0 or more")
    soak = get("health.soak_seconds", lambda v: _is_number(v) and v >= 0, "a number of 0 or more")
    concurrency = get("apply.concurrency", lambda v: is_int(v, 1), "an integer of 1 or more")

    if problems:
        raise InputError(*problems)

    return Config(
        base_url=base_url.rstrip("/"),
        token_env=token_env,
        timeout_seconds=timeout,
        cdns=tuple(cdns),
        max_step=max_step,
        max_error_ratio=ratio,
        min_requests=min_requests,
        soak_seconds=soak,
        concurrency=concurrency,
    )


def load_desired(directory: Path, config: Config):
    """Return (valid policies, {well-formed hostname: file}, problems)."""
    policies: list[Policy] = []
    files_by_host: dict[str, str] = {}
    problems: list[str] = []
    paths = sorted(p for p in directory.glob("*") if p.suffix in (".yaml", ".yml"))

    if not paths:
        problems.append(f"{directory}: no .yaml files found")

    for path in paths:
        try:
            raw = _load_yaml(path)
        except InputError as exc:
            problems += exc.problems
            continue

        if not isinstance(raw, dict):
            problems.append(f"{path}: must be a mapping with owner and policies")
            continue

        problems += [f"{path}: unknown key {k!r}" for k in raw if k not in ("owner", "policies")]
        owner = raw.get("owner")

        if not isinstance(owner, str) or not owner.strip():
            problems.append(f"{path}: owner must be a non-empty string")

        entries = raw.get("policies")

        if not isinstance(entries, list):
            problems.append(f"{path}: policies must be a list")
            continue

        for index, entry in enumerate(entries, 1):
            if not isinstance(entry, dict):
                problems.append(f"{path}: policy #{index}: must be a mapping")
                continue

            host = entry.get("hostname")
            found = [
                f"unknown key {k!r}" for k in entry if k not in ("hostname", "weights", "max_step")
            ]

            if not is_hostname(host):
                found.append("hostname must be a valid lowercase DNS name")
            elif host in files_by_host:
                found.append(f"duplicate hostname, already defined in {files_by_host[host]}")
            else:
                files_by_host[host] = str(path)

            weights = entry.get("weights")
            found += weight_problems(weights, config.cdns)
            max_step = entry.get("max_step", config.max_step)

            if not is_int(max_step, 1, 100):
                found.append(f"max_step must be an integer from 1 to 100, got {max_step!r}")

            label = host if host is not None else f"policy #{index}"
            problems += [f"{path}: {label}: {problem}" for problem in found]

            if not found:
                policies.append(Policy(str(path), owner, host, weights, max_step))

    return policies, files_by_host, problems
