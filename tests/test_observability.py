import json

from shiftctl.observability import Metrics, log


def test_log_is_one_json_line_on_stderr(capsys):
    log("info", "write", hostname="a.example", step=1)
    out, err = capsys.readouterr()
    entry = json.loads(err)
    assert out == "" and err.count("\n") == 1
    assert (entry["event"], entry["hostname"], entry["step"]) == ("write", "a.example", 1)


def test_metrics_file(tmp_path):
    metrics = Metrics()
    metrics.api_requests.labels("GET", "200").inc()
    metrics.retries.labels("rate_limited").inc()
    metrics.results.labels("rolled_back").inc()
    metrics.step_duration.observe(3)
    metrics.write(str(tmp_path / "m.prom"))
    text = (tmp_path / "m.prom").read_text()
    assert 'shiftctl_api_requests_total{method="GET",status="200"} 1.0' in text
    assert 'shiftctl_api_retries_total{reason="rate_limited"} 1.0' in text
    assert 'shiftctl_hostname_results_total{outcome="rolled_back"} 1.0' in text
    assert "shiftctl_step_duration_seconds_count 1.0" in text
