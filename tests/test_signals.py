"""Signals need a real process."""

import os
import signal
import subprocess
import sys
import time

import pytest
from conftest import ROOT

VIDEO = "video.streamco.example"


@pytest.fixture
def start(run_cli, tmp_path):
    """Write a plan in-process, then start `apply` as a process with the given soak time."""

    def run(api, soak):
        plan = str(tmp_path / "plan.json")
        args = ("plan", "--desired", str(ROOT / "desired"), "--out", plan)
        assert run_cli(api, *args, soak=soak)[0] == 0
        api.calls.clear()
        return subprocess.Popen(
            [sys.executable, "-m", "shiftctl", "apply", "--plan", plan]
            + ["--config", str(tmp_path / "shiftctl.yaml")],
            cwd=ROOT,
            env=os.environ | {"SHIFTCTL_TOKEN": "dev-token", "PYTHONIOENCODING": "latin-1"},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    return run


def wait_for(condition):
    deadline = time.monotonic() + 15

    while not condition():
        assert time.monotonic() < deadline, "condition not reached"
        time.sleep(0.02)


def stop(process, *signums):
    started = time.monotonic()

    for signum in signums:
        process.send_signal(signum)

    out, err = process.communicate(timeout=15)
    assert "Traceback" not in err
    return out, time.monotonic() - started


@pytest.mark.parametrize(
    "signums", [[signal.SIGINT], [signal.SIGTERM], [signal.SIGHUP], [signal.SIGINT, signal.SIGTERM]]
)
def test_signal_during_soak_prints_last_known_weights(api, start, signums):
    process = start(api, soak=60)
    wait_for(lambda: api.count("PUT") == 4)
    time.sleep(0.3)
    out, seconds = stop(process, *signums)
    assert process.returncode == 130 and seconds < 3
    assert out.count("INTERRUPTED") == 4
    assert "live: alpha 50 / bravo 50" in out.split(VIDEO)[1]
    assert api.count("PUT") == 4


def test_signal_during_a_hanging_write_exits_and_admits_doubt(api, start):
    api.fault(f"PUT /v1/records/{VIDEO}", before=lambda: time.sleep(20))
    process = start(api, soak=60)
    wait_for(lambda: api.count(f"PUT /v1/records/{VIDEO}") == 1)
    # the request times out after 5 s and is then read back, which hangs as well
    api.fault(f"GET /v1/records/{VIDEO}", before=lambda: time.sleep(20))
    out, seconds = stop(process, signal.SIGTERM)
    assert process.returncode == 130 and seconds < 7
    assert "LAST KNOWN, may be out of date" in out.split(VIDEO)[1].split("\n")[1]


def test_signal_during_a_hanging_rollback_asks_for_a_person(make_api, start):
    api = make_api("degraded")
    put = f"PUT /v1/records/{VIDEO}"
    api.fault(put)
    # every attempt hangs, or a retry inside the grace period would complete the rollback
    api.fault(put, times=99, before=lambda: time.sleep(20))
    process = start(api, soak=0.1)
    wait_for(lambda: api.count(put) == 2)
    api.fault(f"GET /v1/records/{VIDEO}", before=lambda: time.sleep(20))
    out, _ = stop(process, signal.SIGINT)
    assert process.returncode == 130
    assert "ROLLBACK" in out and "ACTION NEEDED" in out, out


def test_nohup_keeps_running_after_the_terminal_is_lost(api, start):
    previous = signal.signal(signal.SIGHUP, signal.SIG_IGN)  # inherited, as nohup does it

    try:
        process = start(api, soak=0.5)
    finally:
        signal.signal(signal.SIGHUP, previous)

    wait_for(lambda: api.count("PUT") >= 1)
    process.send_signal(signal.SIGHUP)
    out, _ = process.communicate(timeout=30)
    assert process.returncode == 0 and out.count("SUCCEEDED") == 4


def test_name_outside_the_terminal_encoding_does_not_hide_the_summary(api, start):
    process = start(api, soak=0.1)
    wait_for(lambda: api.count(f"PUT /v1/records/{VIDEO}") == 1)
    api.drift(VIDEO, {"alpha": 100}, by="console:\u0141ukasz")
    out, _ = process.communicate(timeout=30)
    assert process.returncode == 2 and "console:\\u0141ukasz" in out
    assert out.count("SUCCEEDED") == 3


def test_closed_output_pipes_do_not_cancel_a_rollback(make_api, start):
    # `apply 2>&1 | tee run.log` loses its reader when Ctrl-C kills tee
    api = make_api("degraded")
    process = start(api, soak=1)
    wait_for(lambda: api.count(f"PUT /v1/records/{VIDEO}") == 1)
    process.stderr.close()
    process.stdout.close()
    assert process.wait(timeout=20) == 2
    assert api.weights(VIDEO) == {"alpha": 80, "bravo": 20}
