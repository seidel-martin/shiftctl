import json
import threading

import pytest
from conftest import ROOT

DESIRED = str(ROOT / "desired")
INVALID = str(ROOT / "testdata/desired-invalid")


def test_plan_writes_a_reviewable_plan_and_changes_nothing(api, run_cli, tmp_path):
    out = tmp_path / "plan.json"
    metrics = tmp_path / "m.prom"
    code, text, _ = run_cli(
        api, "plan", "--desired", DESIRED, "--out", str(out), "--metrics-file", str(metrics)
    )
    assert code == 0
    assert "4 to change, 1 unchanged, 1 unmanaged" in text
    assert "step 1  alpha 75 / bravo 25" in text
    assert api.count("PUT") == 0
    plan = json.loads(out.read_text())
    assert plan["unchanged"] == ["search.streamco.example"]
    assert plan["unmanaged"] == ["legacy.streamco.example"]
    assert "shiftctl_api_requests_total" in metrics.read_text()

    first = out.read_bytes()
    run_cli(api, "plan", "--desired", DESIRED, "--out", str(out))
    assert out.read_bytes() == first


def test_invalid_state_lists_all_problems_and_writes_no_plan(api, run_cli, tmp_path):
    out = tmp_path / "plan.json"
    code, text, logs = run_cli(api, "plan", "--desired", INVALID, "--out", str(out))
    assert code == 1 and not out.exists()
    # both the file checks and the live-record check are in the same report
    assert "owner must be" in text
    assert "radio.streamco.example: no live record" in text
    assert "one.streamco.example: no live record" in text
    assert "one.streamco.example: weights must sum to 100" in text
    assert sum(e["event"] == "invalid_input" for e in logs) == text.count("  - ")


def test_failed_listing_writes_no_plan(make_api, run_cli, tmp_path):
    out = tmp_path / "plan.json"
    code, text, _ = run_cli(
        make_api("list-outage"), "plan", "--desired", DESIRED, "--out", str(out)
    )
    assert code == 1 and "cannot read live records" in text and not out.exists()


def test_missing_token_is_an_input_error(api, run_cli, tmp_path, monkeypatch):
    monkeypatch.delenv("SHIFTCTL_TOKEN")
    code, text, _ = run_cli(api, "plan", "--desired", DESIRED, "--out", str(tmp_path / "p"))
    assert code == 1 and "SHIFTCTL_TOKEN" in text and api.calls == []


def test_usage_error_exits_1_not_2(api, run_cli):
    with pytest.raises(SystemExit) as err:
        run_cli(api, "plan")

    assert err.value.code == 1


def test_signal_during_plan_exits_130_without_a_plan(api, run_cli, tmp_path):
    stop, out = threading.Event(), tmp_path / "plan.json"
    api.fault("GET /v1/records?", before=stop.set)
    code, text, _ = run_cli(api, "plan", "--desired", DESIRED, "--out", str(out), stop=stop)
    assert code == 130 and "interrupted" in text and not out.exists()
