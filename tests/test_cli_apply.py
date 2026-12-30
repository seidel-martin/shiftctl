import json
import threading

import pytest
from conftest import ROOT

from shiftctl import cli
from shiftctl.apply import Result, Rollout
from shiftctl.cli import exit_code

API, VIDEO, WEB, STATUS = (f"{h}.streamco.example" for h in ("api", "video", "web", "status"))


@pytest.fixture
def plan_path(tmp_path):
    return str(tmp_path / "plan.json")


@pytest.fixture
def planned(run_cli, plan_path):
    def make(api):
        args = ("plan", "--desired", str(ROOT / "desired"), "--out", plan_path)
        assert run_cli(api, *args)[0] == 0
        api.calls.clear()

    return make


def test_happy_path_then_again(api, run_cli, planned, plan_path, tmp_path):
    planned(api)
    metrics = tmp_path / "m.prom"
    code, text, logs = run_cli(api, "apply", "--plan", plan_path, "--metrics-file", str(metrics))
    assert code == 0 and text.count("SUCCEEDED") == 4
    assert api.weights(WEB) == {"alpha": 50, "bravo": 50, "charlie": 0}
    assert api.weights("legacy.streamco.example") == {"alpha": 100}
    assert "NOT VERIFIED: too few requests to judge bravo" in text
    assert 'shiftctl_hostname_results_total{outcome="succeeded"} 4.0' in metrics.read_text()
    assert 'shiftctl_hostname_results_total{outcome="unchanged"} 1.0' in metrics.read_text()
    assert "shiftctl_step_duration_seconds_count 8.0" in metrics.read_text()
    writes = [e for e in logs if e["event"] == "write"]
    assert len(writes) == 8
    assert all(e["hostname"] and e["step"] and e["change_id"] for e in writes)

    api.calls.clear()
    code, text, _ = run_cli(api, "apply", "--plan", plan_path)
    assert code == 0 and text.count("ALREADY_APPLIED") == 4 and api.count("PUT") == 0


def test_unwritable_metrics_file_does_not_change_the_exit_code(
    api, run_cli, planned, plan_path, tmp_path
):
    planned(api)
    metrics = str(tmp_path / "missing" / "m.prom")
    code, text, logs = run_cli(api, "apply", "--plan", plan_path, "--metrics-file", metrics)
    assert code == 0 and text.count("SUCCEEDED") == 4
    assert any(e["event"] == "metrics_not_written" for e in logs)


def test_rollback_and_conflict_do_not_stop_the_others(make_api, run_cli, planned, plan_path):
    api = make_api("degraded")
    planned(api)
    api.drift(WEB, {"alpha": 100})
    code, text, _ = run_cli(api, "apply", "--plan", plan_path)
    assert code == 2
    assert f"ROLLED_BACK      {VIDEO}" in text and f"CONFLICT         {WEB}" in text
    assert text.count("SUCCEEDED") == 2
    assert api.weights(VIDEO) == {"alpha": 80, "bravo": 20}
    assert api.weights(WEB) == {"alpha": 100}


def test_failed_rollback_exits_3_and_says_what_to_do(make_api, run_cli, planned, plan_path):
    api = make_api("degraded")
    planned(api)
    api.fault(f"PUT /v1/records/{VIDEO}")
    api.fault(f"PUT /v1/records/{VIDEO}", 503, times=99)
    code, text, _ = run_cli(api, "apply", "--plan", plan_path)
    assert code == 3
    action = text.split("ACTION NEEDED")[1]
    assert VIDEO in action and "team-playback" in action and "alpha 80 / bravo 20" in action


def test_dry_run_writes_nothing_and_reports_conflicts(api, run_cli, planned, plan_path):
    planned(api)
    code, text, _ = run_cli(api, "apply", "--plan", plan_path, "--dry-run")
    assert code == 0 and text.count("WOULD_APPLY") == 4 and "step 1" in text
    api.drift(API, {"bravo": 100})
    code, text, _ = run_cli(api, "apply", "--plan", plan_path, "--dry-run")
    assert code == 2 and "CONFLICT" in text
    assert api.count("PUT") == 0


def test_edited_plan_is_refused_before_any_request(api, run_cli, planned, plan_path):
    planned(api)

    with open(plan_path) as file:
        plan = json.load(file)

    plan["changes"][0]["steps"][0] = {"alpha": 0, "bravo": 100}

    with open(plan_path, "w") as file:
        json.dump(plan, file)

    code, text, _ = run_cli(api, "apply", "--plan", plan_path)
    assert code == 1 and "checksum" in text and api.calls == []


def test_wrong_token_exits_1_without_writes(api, run_cli, planned, plan_path, monkeypatch):
    planned(api)
    monkeypatch.setenv("SHIFTCTL_TOKEN", "wrong")
    code, text, _ = run_cli(api, "apply", "--plan", plan_path)
    assert code == 1 and "HTTP 401" in text


def test_hostnames_run_in_parallel_up_to_the_limit(api, run_cli, planned, plan_path):
    planned(api)
    together = threading.Barrier(4, timeout=5)

    for host in (API, VIDEO, WEB, STATUS):
        api.fault(f"PUT /v1/records/{host}", before=together.wait)

    assert run_cli(api, "apply", "--plan", plan_path)[0] == 0  # a broken barrier drops requests
    assert not together.broken


def test_no_more_hostnames_than_the_limit_run_together(
    api, run_cli, planned, plan_path, monkeypatch
):
    lock, running, most = threading.Lock(), [0], [0]
    original = Rollout.run

    def counted(self):
        with lock:
            running[0] += 1
            most[0] = max(most[0], running[0])

        original(self)

        with lock:
            running[0] -= 1

    monkeypatch.setattr(Rollout, "run", counted)
    planned(api)
    code, text, _ = run_cli(api, "apply", "--plan", plan_path, concurrency=2)
    assert code == 0 and text.count("SUCCEEDED") == 4 and most[0] == 2


def test_signal_after_the_last_result_still_exits_130(
    api, run_cli, planned, plan_path, monkeypatch
):
    planned(api)
    stop = threading.Event()

    def finished_then_signalled(*args):
        stop.set()
        return [Result(API, {}, "succeeded")]

    monkeypatch.setattr(cli, "run_plan", finished_then_signalled)
    assert run_cli(api, "apply", "--plan", plan_path, stop=stop)[0] == 130


def test_a_bug_in_one_rollout_is_reported_and_isolated(
    api, run_cli, planned, plan_path, monkeypatch
):
    original = Rollout._check_health

    def broken(self, weights, context):
        if context["hostname"] == VIDEO:
            raise RuntimeError("bug")

        return original(self, weights, context)

    monkeypatch.setattr(Rollout, "_check_health", broken)
    planned(api)
    code, text, _ = run_cli(api, "apply", "--plan", plan_path)
    assert code == 3 and text.count("SUCCEEDED") == 3 and "internal error" in text


@pytest.mark.parametrize(
    "outcomes, code",
    [
        ([], 0),
        (["succeeded", "already_applied"], 0),
        (["failed", "already_applied"], 1),
        (["failed", "succeeded"], 2),
        (["conflict", "failed"], 2),
        (["rolled_back", "needs_person"], 3),
        (["needs_person", "interrupted"], 130),
    ],
)
def test_highest_exit_code_wins(outcomes, code):
    assert exit_code([Result("a.example", {}, outcome) for outcome in outcomes]) == code
