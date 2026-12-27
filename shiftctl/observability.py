"""Structured JSON logs on stderr, and Prometheus metrics for one run."""

import contextlib
import json
import sys
from datetime import UTC, datetime

from prometheus_client import (
    CollectorRegistry,
    Counter,
    Histogram,
    disable_created_metrics,
    write_to_textfile,
)

disable_created_metrics()


def log(level: str, event: str, **fields) -> None:
    entry = {"ts": datetime.now(UTC).isoformat(timespec="milliseconds"), "level": level}
    entry |= {"event": event, **fields}

    # one write call per line, so lines from parallel hostnames do not mix
    with contextlib.suppress(OSError):  # a closed pipe or full disk must not stop a rollback
        sys.stderr.write(json.dumps(entry, default=str) + "\n")


class Metrics:
    def __init__(self):
        self.registry = CollectorRegistry()
        self.api_requests = Counter(
            "shiftctl_api_requests_total",
            "Traffic API requests by method and status (or timeout, connection_error).",
            ["method", "status"],
            registry=self.registry,
        )
        self.retries = Counter(
            "shiftctl_api_retries_total",
            "Traffic API retries by reason.",
            ["reason"],
            registry=self.registry,
        )
        self.step_duration = Histogram(
            "shiftctl_step_duration_seconds",
            "Time for one step: write, soak and health check.",
            buckets=(1, 2.5, 5, 10, 30, 60, 120, 180, 300, 600),
            registry=self.registry,
        )
        self.results = Counter(
            "shiftctl_hostname_results_total",
            "Hostnames by outcome.",
            ["outcome"],
            registry=self.registry,
        )

    def write(self, path: str) -> None:
        write_to_textfile(path, self.registry)
