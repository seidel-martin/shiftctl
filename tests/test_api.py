import threading
import time

import pytest

from shiftctl.api import MAX_ATTEMPTS, ApiError, Conflict, Stopped, read_token
from shiftctl.config import InputError

HOST = "api.streamco.example"
HALF = {"alpha": 50, "bravo": 50}


def samples(client, counter):
    return {
        tuple(s.labels.values()): s.value
        for metric in getattr(client._metrics, counter).collect()
        for s in metric.samples
    }


def test_list_follows_every_page(api, make_client):
    assert len(make_client(api).list_records()) == 6
    assert api.count("GET /v1/records?") == 3


def test_list_never_returns_a_partial_result(make_api, make_client):
    with pytest.raises(ApiError, match="http_500"):
        make_client(make_api("list-outage")).list_records()


@pytest.mark.parametrize(
    "page", [{"items": []}, {"items": [{}], "next_cursor": None}, [], {"items": 5}]
)
def test_malformed_page_is_an_error(api, make_client, page):
    api.fault("GET /v1/records?", 200, body=page)
    with pytest.raises(ApiError, match="malformed"):
        make_client(api).list_records()


def test_repeated_cursor_does_not_loop_forever(api, make_client):
    api.fault("GET /v1/records?", 200, times=99, body={"items": [], "next_cursor": "x"})
    with pytest.raises(ApiError, match="repeats a cursor"):
        make_client(api).list_records()


def test_5xx_is_retried_up_to_the_limit(api, make_client):
    client = make_client(api)
    api.fault("GET", 503, times=MAX_ATTEMPTS - 1)
    assert client.get_record(HOST).version == 1
    assert samples(client, "retries")[("http_503",)] == MAX_ATTEMPTS - 1
    assert samples(client, "api_requests")[("GET", "200")] == 1

    api.calls.clear()
    api.fault("GET", 503, times=99)
    with pytest.raises(ApiError, match="after 6 attempts"):
        client.get_record(HOST)
    assert len(api.calls) == MAX_ATTEMPTS


@pytest.mark.parametrize("status", [302, 401, 404, 422])
def test_other_statuses_are_not_retried_or_followed(api, make_client, status):
    api.fault("GET", status, headers={"Location": "/v1/health/" + HOST})
    with pytest.raises(ApiError, match=f"HTTP {status}"):
        make_client(api).get_record(HOST)
    assert len(api.calls) == 1


def test_429_waits_for_retry_after_in_every_thread(api, make_client):
    client = make_client(api)
    api.fault("GET", 429, headers={"Retry-After": "1"})
    started = time.monotonic()
    client.get_record(HOST)
    assert time.monotonic() - started >= 1

    api.fault("GET", 429, headers={"Retry-After": "1"})
    first = threading.Thread(target=client.get_record, args=(HOST,))
    started = time.monotonic()
    first.start()
    time.sleep(0.2)
    client.get_record(HOST)
    assert time.monotonic() - started >= 1
    first.join()


def test_timeout_is_retried(api, make_client):
    client = make_client(api, timeout=0.1)
    api.fault("GET", before=lambda: time.sleep(0.3))
    assert client.get_record(HOST).version == 1
    assert samples(client, "retries")[("timeout",)] == 1


def test_connection_error_is_an_api_error(api, make_client):
    api.server.shutdown()
    api.server.server_close()
    with pytest.raises(ApiError, match="connection_error"):
        make_client(api).get_record(HOST)


def test_requests_from_all_threads_share_one_rate(api, make_client):
    client = make_client(api, rate=20)
    started = time.monotonic()
    threads = [threading.Thread(target=client.get_record, args=(HOST,)) for _ in range(9)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert time.monotonic() - started >= 8 / 20


def test_write_applied_but_answered_with_an_error_counts_as_written(api, make_client):
    api.fault("PUT", 504, applied=True)
    record = make_client(api).put_weights(HOST, HALF, '"1"', "change-1")
    assert record.version == 2 and api.weights(HOST) == HALF
    assert api.count("PUT") == 2


def test_someone_elses_write_is_a_conflict_even_with_the_same_weights(api, make_client):
    api.drift(HOST, HALF)
    with pytest.raises(Conflict) as err:
        make_client(api).put_weights(HOST, HALF, '"1"', "change-1")
    assert err.value.current.updated_by == "console:operator"
    assert api.state.records[HOST]["version"] == 2


def test_edit_after_our_ambiguous_write_is_a_conflict(api, make_client):
    api.fault("PUT", 504, applied=True)
    api.fault("PUT", before=lambda: api.drift(HOST, {"alpha": 100}))
    with pytest.raises(Conflict):
        make_client(api).put_weights(HOST, HALF, '"1"', "change-1")
    assert api.weights(HOST) == {"alpha": 100}


@pytest.mark.parametrize("body", [[], {"cdns": None}, {}])
def test_malformed_health_is_an_error(api, make_client, body):
    api.fault("GET /v1/health", 200, body=body)
    with pytest.raises(ApiError, match="malformed health"):
        make_client(api).get_health(HOST)


def test_stop_interrupts_waiting_unless_ignored(api, make_client):
    stop = threading.Event()
    stop.set()
    client = make_client(api, stop=stop)
    with pytest.raises(Stopped):
        client.get_record(HOST)
    assert api.calls == []
    assert client.get_record(HOST, ignore_stop=True).version == 1


@pytest.mark.parametrize("token", [None, "", "dev token", "dev-token\n", "é"])
def test_unusable_token_is_rejected_without_printing_it(config, monkeypatch, token):
    monkeypatch.delenv("SHIFTCTL_TOKEN", raising=False)
    if token is not None:
        monkeypatch.setenv("SHIFTCTL_TOKEN", token)
    with pytest.raises(InputError) as err:
        read_token(config)
    assert "SHIFTCTL_TOKEN" in str(err.value)
    assert not token or token not in str(err.value)


def test_token_never_reaches_the_logs(api, make_client, capsys):
    api.fault("GET", 503)
    make_client(api).get_record(HOST)
    api.fault("GET", 401)
    with pytest.raises(ApiError) as err:
        make_client(api).get_record(HOST)
    logs = capsys.readouterr().err
    assert "api_retry" in logs
    assert "dev-token" not in logs + str(err.value)
