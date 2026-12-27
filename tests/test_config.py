import pytest
from conftest import ROOT

from shiftctl.config import InputError, is_hostname, load_config, load_desired


def desired(tmp_path, config, body, owner="owner: team-a\n"):
    (tmp_path / "a.yaml").write_text(owner + body)
    return load_desired(tmp_path, config)


def test_supplied_desired_state_is_valid(config):
    policies, hosts, problems = load_desired(ROOT / "desired", config)
    assert problems == []
    assert len(policies) == len(hosts) == 5
    steps = {p.hostname.split(".")[0]: p.max_step for p in policies}
    assert steps == {"api": 25, "video": 30, "web": 10, "status": 50, "search": 25}


def test_supplied_invalid_state_reports_every_problem_in_one_run(config):
    policies, _, problems = load_desired(ROOT / "testdata/desired-invalid", config)
    expected = [
        ("bad.yaml", "one.streamco.example", "sum to 100, got 90"),
        ("bad.yaml", "img.streamco.example", "unknown CDN 'delta'"),
        ("bad.yaml", "img.streamco.example", "duplicate hostname"),
        ("bad.yaml", "Bad_Host..streamco.example", "valid lowercase DNS name"),
        ("bad.yaml", "dl.streamco.example", "sum to 100, got 0"),
        ("bad.yaml", "cdn.streamco.example", "'alpha' must be an integer from 0 to 100"),
        ("bad.yaml", "cdn.streamco.example", "'bravo' must be an integer from 0 to 100"),
        ("bad.yaml", "cdn.streamco.example", "max_step must be"),
        ("bad.yaml", "tv.streamco.example", "'alpha' must be an integer"),
        ("bad.yaml", "tv.streamco.example", "'bravo' must be an integer"),
        ("no-owner.yaml", "", "owner must be"),
    ]
    assert len(problems) == len(expected)

    for problem, parts in zip(problems, expected, strict=True):
        assert all(part in problem for part in parts), problem


@pytest.mark.parametrize(
    "policy, expected",
    [
        ("{hostname: a.example, weights: {alpha: true, bravo: 99}}", "'alpha' must be an integer"),
        ("{hostname: a.example, weights: {alpha: '100'}}", "'alpha' must be an integer"),
        ("{hostname: a.example, weights: {}}", "non-empty mapping"),
        ("{hostname: a.example}", "non-empty mapping"),
        ("{hostname: a.example, weights: {alpha: 100}, max_steps: 5}", "unknown key 'max_steps'"),
        ("{hostname: a.example, weights: {alpha: 100}, max_step: null}", "max_step must be"),
        ("{hostname: a.example, weights: {alpha: 60, alpha: 100}}", "duplicate key 'alpha'"),
        ("{weights: {alpha: 100}}", "policy #1: hostname must be"),
        ("just-a-string", "policy #1: must be a mapping"),
    ],
)
def test_bad_policy(tmp_path, config, policy, expected):
    policies, _, problems = desired(tmp_path, config, f"policies: [{policy}]")
    assert policies == []
    assert any(expected in p for p in problems), problems


@pytest.mark.parametrize("body", ["[1, 2]", "", "owner: [", "owner: x\npolicies: {}"])
def test_malformed_file_is_a_problem_not_a_crash(tmp_path, config, body):
    _, _, problems = desired(tmp_path, config, body, owner="")
    assert problems and "a.yaml" in problems[0]


def test_duplicate_hostname_across_files(tmp_path, config):
    for name in ("a.yaml", "b.yml"):
        (tmp_path / name).write_text(
            "owner: x\npolicies: [{hostname: a.example, weights: {alpha: 100}}]"
        )

    _, _, problems = load_desired(tmp_path, config)
    assert len(problems) == 1 and "b.yml" in problems[0] and "a.yaml" in problems[0]


def test_empty_or_missing_directory_is_a_problem(tmp_path, config):
    assert load_desired(tmp_path, config)[2]
    assert load_desired(tmp_path / "missing", config)[2]


@pytest.mark.parametrize(
    "host, ok",
    [
        ("api.streamco.example", True),
        ("a-1.example", True),
        ("a" * 63 + ".example", True),
        ("a" * 64 + ".example", False),
        (".".join(["a" * 60] * 5), False),
        ("-a.example", False),
        ("a-.example", False),
        ("a.example.", False),
        ("a.example\n", False),
        ("A.example", False),
        ("a/../b.example", False),
        ("localhost", False),
        (5, False),
    ],
)
def test_hostname(host, ok):
    assert is_hostname(host) is ok


def test_config_reports_every_problem(tmp_path):
    path = tmp_path / "c.yaml"
    path.write_text("api: {base_url: 'ftp://x', timeout_seconds: .nan}\ncdns: [a, a]\n")

    with pytest.raises(InputError) as err:
        load_config(path)

    assert len(err.value.problems) == 9


def test_missing_config(tmp_path):
    with pytest.raises(InputError):
        load_config(tmp_path / "none.yaml")
