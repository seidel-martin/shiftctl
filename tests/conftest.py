import dataclasses
import json
import threading
from argparse import Namespace
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

import mock_traffic_api as mock
from shiftctl import api as api_module
from shiftctl.cli import main
from shiftctl.config import load_config
from shiftctl.observability import Metrics

ROOT = Path(__file__).parent.parent


@pytest.fixture
def config():
    return load_config(ROOT / "shiftctl.yaml")


class FaultyHandler(mock.Handler):
    """The provided mock, plus faults that a test asks for."""

    forced = None

    def _dispatch(self, method):
        self.server.calls.append(f"{method} {self.path}")

        for fault in list(self.server.faults):
            if fault["times"] > 0 and fault["match"] in f"{method} {self.path}":
                fault["times"] -= 1

                if fault["before"]:
                    fault["before"]()

                if fault["status"] is None:
                    break

                if not fault["applied"]:
                    self._body()

                    if isinstance(fault["body"], bytes):
                        self.send_response(fault["status"])
                        self.end_headers()
                        return self.wfile.write(fault["body"])

                    return self._json(fault["status"], fault["body"], fault["headers"])

                self.forced = fault["status"]
                break

        return super()._dispatch(method)

    def _json(self, status, payload, headers=None):
        super()._json(self.forced or status, payload, headers)


class FakeApi:
    def __init__(self, scenario="happy"):
        args = Namespace(
            scenario=scenario, error_rate=0, rate=1e6, max_latency_ms=20, seed=1, quiet=True
        )
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), FaultyHandler)
        # clients that exit mid-request are expected here, and tests parse stderr as JSON
        self.server.handle_error = lambda *_: None
        self.server.state = self.state = mock.State(args)
        self.server.faults = []
        self.calls = self.server.calls = []
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()

    def fault(
        self, match, status=None, times=1, applied=False, before=None, body=None, headers=None
    ):
        """Answer matching requests with status. `applied` lets the request take effect first."""
        self.server.faults.append(
            {
                "match": match,
                "status": status,
                "times": times,
                "applied": applied,
                "before": before,
                "body": body,
                "headers": headers,
            }
        )

    def drift(self, hostname, weights, by="console:operator"):
        with self.state.lock:
            record = self.state.records[hostname]
            record.update(weights=weights, version=record["version"] + 1, updated_by=by)

    def weights(self, hostname):
        return self.state.records[hostname]["weights"]

    def count(self, prefix):
        return sum(call.startswith(prefix) for call in self.calls)


@pytest.fixture
def make_api(monkeypatch):
    monkeypatch.setattr(api_module, "BACKOFF_BASE_SECONDS", 0.001)
    monkeypatch.setattr(api_module, "REQUESTS_PER_SECOND", 1000)
    started = []

    def make(scenario="happy"):
        started.append(FakeApi(scenario))
        return started[-1]

    yield make

    for fake in started:
        fake.server.shutdown()
        fake.server.server_close()


@pytest.fixture
def api(make_api):
    return make_api()


@pytest.fixture
def make_client(config):
    def make(fake, stop=None, token="dev-token", timeout=2):
        settings = dataclasses.replace(config, base_url=fake.url, timeout_seconds=timeout)
        return api_module.Client(settings, token, Metrics(), stop or threading.Event())

    return make


@pytest.fixture
def run_cli(tmp_path, monkeypatch, capsys):
    """Run the CLI in-process against a fake API. Returns (exit code, stdout, log entries)."""
    monkeypatch.setenv("SHIFTCTL_TOKEN", "dev-token")

    def run(fake, *args, soak=0.01, concurrency=4, stop=None):
        text = (ROOT / "shiftctl.yaml").read_text()
        text = text.replace("http://127.0.0.1:8080", fake.url)
        text = text.replace("soak_seconds: 3", f"soak_seconds: {soak}")
        text = text.replace("concurrency: 4", f"concurrency: {concurrency}")
        (tmp_path / "shiftctl.yaml").write_text(text)
        argv = [*args, "--config", str(tmp_path / "shiftctl.yaml")]
        code = main(argv, stop or threading.Event())
        out, err = capsys.readouterr()
        return code, out, [json.loads(line) for line in err.splitlines()]

    return run
