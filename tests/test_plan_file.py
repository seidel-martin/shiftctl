import json
from pathlib import Path

import pytest

from shiftctl.config import InputError, Policy
from shiftctl.planner import build_plan, plan_checksum, read_plan, write_plan

HOST = "api.streamco.example"


def policy(weights, host=HOST, max_step=25):
    return Policy("a.yaml", "team-a", host, weights, max_step)


def record(weights, host=HOST, version=7):
    return {"hostname": host, "weights": weights, "version": version}


def sample(config):
    live = {HOST: record({"alpha": 100}), "old.example": record({"alpha": 100}, "old.example")}
    return build_plan([policy({"alpha": 50, "bravo": 50})], live, config)


def test_plan_records_everything_apply_needs(config):
    plan = sample(config)
    assert plan["unmanaged"] == ["old.example"]
    assert plan["changes"] == [
        {
            "hostname": HOST,
            "owner": "team-a",
            "version": 7,
            "max_step": 25,
            "start": {"alpha": 100, "bravo": 0},
            "steps": [{"alpha": 75, "bravo": 25}, {"alpha": 50, "bravo": 50}],
            "target": {"alpha": 50, "bravo": 50},
        }
    ]


def test_missing_cdn_means_zero(config):
    live = {HOST: record({"alpha": 100, "bravo": 0})}
    plan = build_plan([policy({"alpha": 100, "charlie": 0})], live, config)
    assert plan["unchanged"] == [HOST] and plan["changes"] == []


def test_a_cdn_removed_from_config_is_drained(config, tmp_path):
    plan = build_plan([policy({"alpha": 100})], {HOST: record({"delta": 100})}, config)
    assert plan["changes"][0]["steps"][0] == {"alpha": 25, "delta": 75}
    write_plan(plan, tmp_path / "p.json")
    read_plan(tmp_path / "p.json", config)


def test_broken_live_record_is_rejected(config):
    with pytest.raises(InputError, match="sum to 100"):
        build_plan([policy({"alpha": 100})], {HOST: record({"alpha": 90})}, config)


def test_order_of_input_does_not_change_the_plan(config):
    a, b = policy({"bravo": 100}, "a.example"), policy({"bravo": 100}, "b.example")
    live = {h: record({"alpha": 100}, h) for h in ("a.example", "b.example")}
    first = build_plan([a, b], live, config)
    second = build_plan([b, a], dict(reversed(live.items())), config)
    assert json.dumps(first) == json.dumps(second)


def test_round_trip_leaves_no_temporary_file(config, tmp_path):
    write_plan(sample(config), tmp_path / "p.json")
    assert read_plan(tmp_path / "p.json", config)["changes"] == sample(config)["changes"]
    assert [p.name for p in tmp_path.iterdir()] == ["p.json"]


def test_unmanaged_records_may_have_names_that_policies_may_not(config, tmp_path):
    wildcard = "*.streamco.example"
    live = {HOST: record({"alpha": 100}), wildcard: record({"alpha": 100}, wildcard)}
    write_plan(build_plan([policy({"bravo": 100})], live, config), tmp_path / "p.json")
    assert read_plan(tmp_path / "p.json", config)["unmanaged"] == [wildcard]


def test_unusable_output_path_is_an_input_error(config, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    file = tmp_path / "file"
    file.touch()

    for path in (Path(""), tmp_path / "missing" / "p.json", file / "p.json", Path("x" * 250)):
        with pytest.raises(InputError, match="cannot write plan"):
            write_plan(sample(config), path)

    assert list(tmp_path.iterdir()) == [file]


def test_edited_or_truncated_plan_is_rejected(config, tmp_path):
    path = tmp_path / "p.json"
    write_plan(sample(config), path)
    text = path.read_text()
    path.write_text(text.replace("75", "74"))

    with pytest.raises(InputError, match="checksum"):
        read_plan(path, config)

    path.write_text(text[:-20])

    with pytest.raises(InputError, match="cannot read"):
        read_plan(path, config)

    path.write_text("[]")

    with pytest.raises(InputError, match="checksum"):
        read_plan(path, config)


@pytest.mark.parametrize(
    "edit, message",
    [
        (lambda p: p["changes"][0]["steps"].pop(0), "more than max_step"),
        (lambda p: p["changes"][0]["steps"].pop(), "not the target"),
        (lambda p: p["changes"][0].pop("version"), "malformed"),
        (lambda p: p["changes"][0].update(hostname="../x"), "invalid hostname"),
        (lambda p: p["changes"][0].pop("owner"), "malformed"),
        (lambda p: p["changes"][0].update(owner=None), "invalid owner"),
        (lambda p: p.pop("unchanged"), "malformed"),
        (lambda p: p.update(unmanaged=None), "malformed"),
        (lambda p: p.update(unmanaged=[1]), "must list hostnames"),
        (lambda p: p["changes"].append(p["changes"][0]), "appears twice"),
        (lambda p: p.update(api_base_url="http://other"), "plan was made for"),
        (
            lambda p: p["changes"][0].update(
                steps=[{"alpha": 75, "delta": 25}, {"alpha": 50, "delta": 50}],
                start={"alpha": 100, "delta": 0},
                target={"alpha": 50, "delta": 50},
            ),
            "unknown CDN 'delta' in target",
        ),
        (lambda p: p.update(format=2), "unsupported plan format"),
    ],
)
def test_unsafe_plan_with_a_valid_checksum_is_rejected(config, tmp_path, edit, message):
    plan = sample(config)
    edit(plan)
    plan["checksum"] = plan_checksum(plan)
    (tmp_path / "p.json").write_text(json.dumps(plan))

    with pytest.raises(InputError, match=message):
        read_plan(tmp_path / "p.json", config)
