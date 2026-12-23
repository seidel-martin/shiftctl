"""Execute a reviewed plan: write a step, soak, check health, continue or roll back."""

import queue
import secrets
import threading
import time
import traceback
from dataclasses import dataclass, field, replace

from .api import ApiError, Client, Record, Stopped
from .config import Config, is_int
from .observability import Metrics, log
from .planner import Weights, same_weights

# After a signal, how long running requests and rollbacks may take to finish.
STOP_GRACE_SECONDS = 5.0

SUCCEEDED = "succeeded"
ALREADY_APPLIED = "already_applied"
CONFLICT = "conflict"  # someone else changed the record, we left their change alone
ROLLED_BACK = "rolled_back"
FAILED = "failed"  # the API failed before anything changed for this hostname
NEEDS_PERSON = "needs_person"
INTERRUPTED = "interrupted"
WOULD_APPLY = "would_apply"  # dry run only


@dataclass
class Result:
    """Outcome for one hostname. Updated while the rollout runs, so it is always current."""

    hostname: str
    weights: Weights  # last known live weights
    outcome: str = INTERRUPTED
    detail: str = "not started"
    weights_certain: bool = False  # True only if read, with no write that may still land
    writes: int = 0
    unjudged: set[str] = field(default_factory=set)  # too few requests at the last check

    def finish(self, outcome: str, detail: str) -> None:
        self.outcome, self.detail = outcome, detail


class Conflict(Exception):
    """Someone else changed the record. `current` is what is live now."""

    def __init__(self, current: Record):
        super().__init__(f"record is now version {current.version} by {current.updated_by!r}")
        self.current = current


class _NotWritten(Exception):
    """A write failed, and the record read back afterwards was unchanged."""


def judge_health(weights: Weights, health: dict, config: Config) -> tuple[list[str], list[str]]:
    """Return (failures, CDNs with too few requests to judge) for CDNs with weight above 0."""
    failures, unjudged = [], []
    for cdn, weight in sorted(weights.items()):
        if weight == 0:
            continue
        stats = health.get(cdn, {"requests": 0, "errors_5xx": 0})
        requests = stats.get("requests") if isinstance(stats, dict) else None
        errors = stats.get("errors_5xx") if isinstance(stats, dict) else None
        if not is_int(requests, 0) or not is_int(errors, 0):
            raise ApiError(f"malformed health data for {cdn}")
        if requests == 0 or requests < config.min_requests:
            unjudged.append(cdn)
        elif errors / requests > config.max_error_ratio:
            failures.append(
                f"{cdn} has {errors / requests:.2%} 5xx over {requests} requests, "
                f"limit {config.max_error_ratio:.2%}"
            )
    return failures, unjudged


class Rollout:
    """Moves one hostname through its steps."""

    def __init__(
        self,
        change: dict,
        result: Result,
        change_prefix: str,
        run_id: str,
        config: Config,
        client: Client,
        metrics: Metrics,
        stop: threading.Event,
    ):
        self._host = change["hostname"]
        self._change = change
        self._result = result
        self._prefix = f"{change_prefix}:{self._host}"
        self._run_id = run_id
        self._config = config
        self._client = client
        self._metrics = metrics
        self._stop = stop

    def dry_run(self) -> None:
        if self._precheck():
            self._result.finish(WOULD_APPLY, "live state still matches the plan")

    def run(self) -> None:
        record = self._precheck()
        if record is None:
            return
        steps = self._change["steps"]
        for number, weights in enumerate(steps, 1):
            name = f"{number}/{len(steps)}"
            if self._stop.is_set():
                return self._result.finish(INTERRUPTED, f"stopped before step {name}")
            started = time.monotonic()
            context = self._context(f"step-{number}")
            try:
                record = self._write(weights, record, context)
            except Conflict as exc:
                return self._conflict(exc, f"at step {name}")
            except _NotWritten as exc:
                if self._stop.is_set():
                    doubt = "" if self._result.weights_certain else ", which may still go live"
                    return self._result.finish(INTERRUPTED, f"stopped before step {name}{doubt}")
                if number == 1 and self._result.weights_certain:
                    return self._result.finish(FAILED, f"step {name} was refused: {exc}")
                if number == 1:
                    return self._unknown_state(f"step {name} may still go live: {exc}")
                return self._rollback(record, f"step {name} was not written: {exc}")
            except ApiError as exc:
                return self._unknown_state(f"step {name} may or may not be live: {exc}")

            if self._stop.wait(self._config.soak_seconds):
                return self._result.finish(INTERRUPTED, f"stopped after step {name}, not checked")
            try:
                problem = self._check_health(weights, context)
            except Stopped:
                return self._result.finish(INTERRUPTED, f"stopped after step {name}, not checked")
            self._metrics.step_duration.observe(time.monotonic() - started)
            if problem:
                return self._rollback(record, f"health gate failed at step {name}: {problem}")
        self._confirm(record)

    def _context(self, step: str) -> dict:
        # The run id tells our own write from one by another run of the same plan.
        change_id = f"{self._prefix}:{step}:{self._run_id}"
        return {"hostname": self._host, "step": step, "change_id": change_id}

    def _precheck(self) -> Record | None:
        """Read the record. Return it only if it is still what the plan started from."""
        try:
            record = self._client.get_record(self._host, context={"hostname": self._host})
        except ApiError as exc:
            self._result.finish(FAILED, f"cannot read the record: {exc}")
            return None
        except Stopped:
            self._result.finish(INTERRUPTED, "stopped before the record was read")
            return None
        self._saw_live(record)
        if same_weights(record.weights, self._change["target"]):
            self._result.finish(ALREADY_APPLIED, "live weights already match the target")
            return None
        # weights are compared too, in case the API ever reuses a version number
        if record.version != self._change["version"] or not same_weights(
            record.weights, self._change["start"]
        ):
            self._result.finish(
                CONFLICT,
                f"planned from version {self._change['version']}, live is version "
                f"{record.version} by {record.updated_by!r}. Make a new plan",
            )
            return None
        return record

    def _write(self, weights: Weights, record: Record, context: dict, ignore_stop=False) -> Record:
        """Write and return the new record.

        Raises Conflict if someone else changed the record, _NotWritten if the record is
        still unchanged, and ApiError if the record cannot be read.
        """
        self._result.weights_certain = False
        try:
            live = self._client.put_weights(
                self._host,
                weights,
                record.etag,
                context["change_id"],
                ignore_stop=ignore_stop,
                context=context,
            )
        except (ApiError, Stopped) as exc:
            if isinstance(exc, Stopped) and not exc.maybe_applied:
                self._result.weights_certain = True
                raise _NotWritten(str(exc)) from exc
            # Even a 412 can come from our own write, if an earlier attempt was applied but
            # answered with an error. The change id tells, as it is unique to this run and step.
            log("warning", "write_not_confirmed", error=str(exc), **context)
            live = self._client.get_record(self._host, ignore_stop=True, context=context)
            if live.version == record.version:
                # after a timeout or 5xx the server may still be working on the write
                self._result.weights_certain = not exc.maybe_applied
                raise _NotWritten(str(exc)) from exc
            if live.updated_by != context["change_id"] or not same_weights(live.weights, weights):
                raise Conflict(live) from exc
        self._result.weights = live.weights
        self._result.weights_certain = True
        self._result.writes += 1
        self._result.unjudged = set()  # it described the weights before this write
        log("info", "write", weights=weights, version=live.version, **context)
        return live

    def _check_health(self, weights: Weights, context: dict) -> str | None:
        """Return why the gate failed, or None if the rollout may continue."""
        try:
            health = self._client.get_health(self._host, context=context)
            failures, unjudged = judge_health(weights, health, self._config)
        except ApiError as exc:
            # without health data nobody knows whether viewers are fine
            log("error", "health_decision", decision="fail", reason=str(exc), **context)
            return f"cannot read health: {exc}"
        self._result.unjudged = set(unjudged)
        log(
            "error" if failures else "warning" if unjudged else "info",
            "health_decision",
            decision="fail" if failures else "pass",
            failures=failures,
            too_few_requests=unjudged,
            health=health,
            **context,
        )
        return "; ".join(failures) or None

    def _rollback(self, record: Record, reason: str) -> None:
        """Return to the starting weights in one write, even while stopping."""
        start = self._change["start"]
        context = self._context("rollback")
        log("error", "rollback_started", reason=reason, weights=start, **context)
        # stands only if a signal cuts the rollback off
        self._result.finish(NEEDS_PERSON, f"{reason}. ROLLBACK DID NOT FINISH")
        try:
            try:
                self._write(start, record, context, ignore_stop=True)
            except Conflict as exc:
                if not self._is_our_step(exc.current):
                    raise
                # a step we gave up on was applied after all, so roll back from there
                self._saw_live(exc.current)
                self._write(start, exc.current, context, ignore_stop=True)
        except Conflict as exc:
            self._saw_live(exc.current)
            self._needs_person(f"{reason}. Not rolled back, because {exc}")
        except _NotWritten as exc:
            self._needs_person(f"{reason}. ROLLBACK FAILED: {exc}")
        except ApiError as exc:
            self._unknown_state(f"{reason}. ROLLBACK may or may not be live: {exc}")
        else:
            log("warning", "rolled_back", reason=reason, **context)
            self._result.finish(ROLLED_BACK, reason)

    def _is_our_step(self, record: Record) -> bool:
        steps = range(1, len(self._change["steps"]) + 1)
        return record.updated_by in {self._context(f"step-{n}")["change_id"] for n in steps}

    def _conflict(self, conflict: Conflict, where: str) -> None:
        self._saw_live(conflict.current)
        log("error", "conflict", where=where, reason=str(conflict), hostname=self._host)
        self._result.finish(CONFLICT, f"{where}, {conflict}. Their change was left alone")

    def _saw_live(self, record: Record) -> None:
        self._result.weights = record.weights
        self._result.weights_certain = True

    def _unknown_state(self, detail: str) -> None:
        self._result.weights_certain = False
        self._needs_person(detail)

    def _needs_person(self, detail: str) -> None:
        log("critical", "needs_person", reason=detail, hostname=self._host)
        self._result.finish(NEEDS_PERSON, detail)

    def _confirm(self, record: Record) -> None:
        """No later write would notice an edit made during the last soak, so look once more."""
        try:
            live = self._client.get_record(self._host, context={"hostname": self._host})
        except (ApiError, Stopped) as exc:
            log("warning", "final_check_failed", error=str(exc), hostname=self._host)
            return self._result.finish(SUCCEEDED, "all steps passed, final re-read failed")
        if live.version != record.version:
            return self._conflict(Conflict(live), "after the last step")
        self._result.finish(SUCCEEDED, "all steps passed")


def run_plan(
    plan: dict,
    config: Config,
    client: Client,
    metrics: Metrics,
    stop: threading.Event,
    dry_run: bool = False,
) -> list[Result]:
    """Run every change, up to config.concurrency hostnames at a time."""
    run_id = secrets.token_hex(4)
    plan_id = plan["checksum"].removeprefix("sha256:")[:12]
    log("info", "apply_started", plan=plan_id, run=run_id, dry_run=dry_run)
    results = []
    pending = queue.SimpleQueue()
    for change in plan["changes"]:
        result = Result(change["hostname"], change["start"])
        results.append(result)
        rollout = Rollout(change, result, plan_id, run_id, config, client, metrics, stop)
        pending.put((rollout, result))

    def work():
        while not stop.is_set():
            try:
                rollout, result = pending.get_nowait()
            except queue.Empty:
                return
            # stands only if the process has to exit before the rollout reports back
            result.detail = "cut off while a request was running"
            try:
                rollout.dry_run() if dry_run else rollout.run()
            except Exception as exc:  # one hostname must never stop the others
                log(
                    "critical",
                    "internal_error",
                    hostname=result.hostname,
                    traceback=traceback.format_exc(),
                )
                result.finish(NEEDS_PERSON, f"internal error: {exc!r}")

    threads = [
        threading.Thread(target=work, daemon=True)
        for _ in range(min(config.concurrency, len(results)))
    ]
    for thread in threads:
        thread.start()
    deadline = None
    while any(thread.is_alive() for thread in threads):
        time.sleep(0.05)
        if stop.is_set():
            deadline = deadline or time.monotonic() + STOP_GRACE_SECONDS
            if time.monotonic() > deadline:
                log("error", "stop_grace_exceeded", seconds=STOP_GRACE_SECONDS)
                break
    # copies, because a thread that was cut off still holds the originals
    results = [replace(result) for result in results]
    for result in results:
        metrics.results.labels(result.outcome).inc()
        log("info", "hostname_result", **vars(result) | {"unjudged": sorted(result.unjudged)})
    return results
