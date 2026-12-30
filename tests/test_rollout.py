import dataclasses
import json
import threading

import pytest

from shiftctl.api import MAX_ATTEMPTS
from shiftctl.apply import Result, Rollout, run_plan
from shiftctl.observability import Metrics

HOST = "video.streamco.example"
START = {"alpha": 80, "bravo": 20}
STEP_1 = {"alpha": 50, "bravo": 50}
TARGET = {"alpha": 20, "bravo": 80}
OTHER = {"alpha": 10, "bravo": 90}
PUT = f"PUT /v1/records/{HOST}"
GET = f"GET /v1/records/{HOST}"
HEALTH = f"GET /v1/health/{HOST}"


@pytest.fixture
def rollout(config, make_client):
    def run(api, stop=None, soak=0, run_id="run1", **change):
        stop = stop or threading.Event()
        settings = dataclasses.replace(config, soak_seconds=soak)
        change = {
            "hostname": HOST,
            "version": 1,
            "max_step": 30,
            "start": START,
            "steps": [STEP_1, TARGET],
            "target": TARGET,
        } | change
        result = Result(change["hostname"], change["start"])
        client = make_client(api, stop=stop)
        Rollout(change, result, "plan1", run_id, settings, client, Metrics(), stop).run()
        return result

    return run


def test_every_step_is_written_in_order_and_checked(api, rollout, capsys):
    result = rollout(api)
    assert (result.outcome, result.weights, result.writes) == ("succeeded", TARGET, 2)
    kinds = [c for c in api.calls if c in (PUT, HEALTH)]
    assert kinds == [PUT, HEALTH, PUT, HEALTH]
    assert api.state.records[HOST]["updated_by"] == f"plan1:{HOST}:step-2:run1"
    logs = capsys.readouterr().err
    assert '"event": "write"' in logs and '"event": "health_decision"' in logs


def test_failed_gate_rolls_back_and_stops(make_api, rollout, capsys):
    api = make_api("degraded")
    result = rollout(api)
    assert result.outcome == "rolled_back" and "bravo has 8.00% 5xx" in result.detail
    assert api.weights(HOST) == result.weights == START
    assert api.count("PUT") == 2  # one step, one rollback
    change_id = f"plan1:{HOST}:rollback:run1"
    assert api.state.records[HOST]["updated_by"] == change_id
    logs = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    events = [e["event"] for e in logs if e.get("change_id") == change_id]
    assert events == ["rollback_started", "write", "rolled_back"]


def test_changed_version_is_skipped_without_a_write(api, rollout):
    api.drift(HOST, OTHER)
    result = rollout(api)
    assert (result.outcome, result.weights) == ("conflict", OTHER)
    assert api.count("PUT") == 0


def test_edited_and_set_back_is_still_a_conflict(api, rollout):
    api.drift(HOST, OTHER)
    api.drift(HOST, START)
    result = rollout(api)
    assert (result.outcome, result.weights) == ("conflict", START) and api.count("PUT") == 0


def test_same_version_with_other_weights_is_a_conflict(api, rollout):
    api.state.records[HOST]["weights"] = OTHER
    assert rollout(api).outcome == "conflict" and api.count("PUT") == 0


def test_target_already_live_is_already_applied(api, rollout):
    api.drift(HOST, TARGET | {"charlie": 0})
    assert rollout(api).outcome == "already_applied" and api.count("PUT") == 0


def test_edit_between_steps_is_never_overwritten(api, rollout):
    api.fault(HEALTH, before=lambda: api.drift(HOST, OTHER))
    result = rollout(api)
    assert result.outcome == "conflict" and "console:operator" in result.detail
    assert api.weights(HOST) == result.weights == OTHER


def test_edit_during_the_last_soak_is_reported(api, rollout):
    api.fault(HEALTH)
    api.fault(HEALTH, before=lambda: api.drift(HOST, OTHER))
    result = rollout(api)
    assert (result.outcome, result.weights) == ("conflict", OTHER)


def test_edit_before_a_rollback_is_never_overwritten(make_api, rollout):
    api = make_api("degraded")
    api.fault(HEALTH, before=lambda: api.drift(HOST, {"alpha": 45, "bravo": 55}))
    result = rollout(api)
    assert result.outcome == "needs_person" and "Not rolled back" in result.detail
    assert api.state.records[HOST]["updated_by"] == "console:operator"
    assert result.weights == {"alpha": 45, "bravo": 55} and result.weights_certain


def test_two_runs_of_one_plan_do_not_accept_each_others_writes(api, rollout):
    # the other run writes the same step between our read and our write
    other = f"plan1:{HOST}:step-1:run2"
    api.fault(PUT, before=lambda: api.drift(HOST, STEP_1, by=other))
    result = rollout(api, run_id="run1")
    assert result.outcome == "conflict" and result.writes == 0


def test_applied_writes_answered_with_504_still_succeed(api, rollout):
    api.fault(PUT, 504, times=1, applied=True)
    result = rollout(api)
    assert (result.outcome, api.state.records[HOST]["version"]) == ("succeeded", 3)


def test_write_that_landed_although_every_attempt_failed_continues(api, rollout):
    api.fault(PUT, 504, times=1, applied=True)
    api.fault(PUT, 503, times=MAX_ATTEMPTS - 1)
    assert rollout(api).outcome == "succeeded"


def test_first_step_that_may_still_land_needs_a_person(api, rollout):
    api.fault(PUT, 503, times=99)
    result = rollout(api)
    assert (result.outcome, result.weights, result.writes) == ("needs_person", START, 0)
    assert not result.weights_certain and api.count("PUT") == MAX_ATTEMPTS


@pytest.mark.parametrize("statuses", [[403], [429, 403], [429] * MAX_ATTEMPTS])
def test_refused_first_step_failed_for_certain(api, rollout, statuses):
    for status in statuses:
        api.fault(PUT, status, headers={"Retry-After": "0"})

    result = rollout(api)
    assert result.outcome == "failed" and result.weights_certain
    assert api.count("PUT") == len(statuses)


def test_refusal_after_an_ambiguous_attempt_is_not_certain(api, rollout):
    api.fault(PUT, 503)
    api.fault(PUT, 403)
    result = rollout(api)
    assert result.outcome == "needs_person" and not result.weights_certain


def test_later_step_never_written_rolls_back(api, rollout):
    api.fault(PUT)
    api.fault(PUT, 503, times=MAX_ATTEMPTS)
    result = rollout(api)
    assert result.outcome == "rolled_back" and api.weights(HOST) == START


def test_failed_rollback_needs_a_person(make_api, rollout, capsys):
    api = make_api("degraded")
    api.fault(PUT)
    api.fault(PUT, 503, times=99)
    result = rollout(api)
    assert result.outcome == "needs_person" and "ROLLBACK FAILED" in result.detail
    assert result.weights == api.weights(HOST) == STEP_1 and not result.weights_certain
    assert '"level": "critical"' in capsys.readouterr().err


def test_unknown_state_is_not_presented_as_known(api, rollout):
    api.fault(GET)
    api.fault("records/" + HOST, 503, times=99)
    result = rollout(api)
    assert result.outcome == "needs_person" and not result.weights_certain


@pytest.mark.parametrize(
    "fault",
    [{"status": 503, "times": 6}, {"status": 200, "body": {}}, {"status": 404}]
    + [{"status": 200, "body": b"<html>", "times": 6}],
)
def test_unreadable_health_rolls_back(api, rollout, fault):
    api.fault(HEALTH, **fault)
    result = rollout(api)
    assert result.outcome == "rolled_back" and "cannot read health" in result.detail
    assert api.weights(HOST) == START


def test_too_few_requests_continues_and_is_reported(api, rollout):
    host = "status.streamco.example"
    steps = [{"alpha": 50, "bravo": 50}, {"alpha": 0, "bravo": 100}]
    result = rollout(
        api, hostname=host, start={"alpha": 100, "bravo": 0}, steps=steps, target=steps[-1]
    )
    assert result.outcome == "succeeded" and result.unjudged == {"bravo"}


def test_unreadable_record_fails_without_a_write(api, rollout):
    api.fault(GET, 404)
    result = rollout(api)
    assert result.outcome == "failed" and api.count("PUT") == 0
    assert not result.weights_certain  # the plan's weights, never confirmed


def test_stop_during_soak_leaves_weights_and_starts_no_step(api, rollout):
    stop = threading.Event()
    threading.Timer(0.4, stop.set).start()
    result = rollout(api, stop=stop, soak=30)
    assert (result.outcome, result.weights) == ("interrupted", STEP_1)
    assert api.count("PUT") == 1


def test_stop_during_an_ambiguous_write_reads_the_truth(api, rollout):
    stop = threading.Event()
    api.fault(PUT, 504, applied=True, before=stop.set)
    result = rollout(api, stop=stop)
    assert (result.outcome, result.weights) == ("interrupted", STEP_1)
    assert result.weights_certain


def test_stop_after_an_unconfirmed_write_warns_that_it_may_land(api, rollout):
    stop = threading.Event()
    api.fault(PUT, 504, before=stop.set)
    result = rollout(api, stop=stop)
    assert result.outcome == "interrupted" and "may still go live" in result.detail
    assert not result.weights_certain


def test_cdn_judged_healthy_later_is_no_longer_unverified(api, rollout):
    few = {"alpha": {"requests": 9000, "errors_5xx": 0}, "bravo": {"requests": 5, "errors_5xx": 0}}
    api.fault(HEALTH, 200, body={"cdns": few})
    result = rollout(api)
    assert result.outcome == "succeeded" and result.unjudged == set()


def test_rollback_clears_not_verified(api, rollout):
    body = {
        "cdns": {
            "alpha": {"requests": 9000, "errors_5xx": 900},
            "bravo": {"requests": 5, "errors_5xx": 0},
        }
    }
    api.fault(HEALTH, 200, body=body)
    result = rollout(api)
    assert result.outcome == "rolled_back" and result.unjudged == set()


def test_stop_during_a_rollback_still_finishes_it(make_api, rollout):
    api = make_api("degraded")
    stop = threading.Event()
    api.fault(PUT)
    api.fault(PUT, 503, before=stop.set)
    result = rollout(api, stop=stop)
    assert result.outcome == "rolled_back" and api.weights(HOST) == START


def test_our_own_step_landing_late_does_not_block_the_rollback(api, rollout):
    late = f"plan1:{HOST}:step-2:run1"
    api.fault(PUT)
    api.fault(PUT, 504, times=MAX_ATTEMPTS)
    api.fault(PUT, before=lambda: api.drift(HOST, TARGET, by=late))
    result = rollout(api)
    assert result.outcome == "rolled_back" and api.weights(HOST) == START


def test_failed_rollback_after_our_late_step_shows_what_is_live(api, rollout):
    late = f"plan1:{HOST}:step-2:run1"
    api.fault(PUT)
    api.fault(PUT, 504, times=MAX_ATTEMPTS)
    api.fault(PUT, before=lambda: api.drift(HOST, TARGET, by=late))
    api.fault(PUT, 403)
    result = rollout(api)
    assert result.outcome == "needs_person"
    assert result.weights == api.weights(HOST) == TARGET


def test_stop_before_the_first_read_says_so(api, rollout):
    stop = threading.Event()
    stop.set()
    result = rollout(api, stop=stop)
    assert (result.outcome, result.detail) == ("interrupted", "stopped before the record was read")


def test_stop_before_a_write_is_sent_leaves_no_doubt(api, rollout):
    stop = threading.Event()
    api.fault(GET, before=stop.set)
    result = rollout(api, stop=stop)
    assert result.outcome == "interrupted" and result.weights_certain


def test_edit_after_our_ambiguous_write_is_a_conflict(api, rollout):
    api.fault(PUT, 504, applied=True)
    api.fault(PUT, before=lambda: api.drift(HOST, OTHER))
    result = rollout(api)
    assert result.outcome == "conflict" and api.weights(HOST) == OTHER


def test_hostname_still_queued_at_a_stop_does_not_claim_live_weights(api, config, make_client):
    stop = threading.Event()
    stop.set()
    change = {"hostname": HOST, "start": START, "steps": [TARGET], "target": TARGET}
    plan = {"checksum": "sha256:x", "changes": [change], "unchanged": []}
    [result] = run_plan(plan, config, make_client(api, stop=stop), Metrics(), stop)
    assert (result.outcome, result.detail) == ("interrupted", "not started")
    assert not result.weights_certain and api.calls == []


def test_failed_final_read_does_not_undo_a_healthy_rollout(api, rollout):
    api.fault(GET)
    api.fault(GET, 404)
    result = rollout(api)
    assert result.outcome == "succeeded" and "final re-read failed" in result.detail
