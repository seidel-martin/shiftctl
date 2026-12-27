"""Command line: arguments, signals, readable output and exit codes."""

import argparse
import contextlib
import os
import signal
import sys
import threading
from pathlib import Path

from .api import ApiError, Client, Stopped, read_token
from .apply import (
    ALREADY_APPLIED,
    CONFLICT,
    FAILED,
    INTERRUPTED,
    NEEDS_PERSON,
    ROLLED_BACK,
    SUCCEEDED,
    WOULD_APPLY,
    Result,
    run_plan,
)
from .config import InputError, load_config, load_desired
from .observability import Metrics, log
from .planner import Weights, build_plan, read_plan, write_plan

EXIT_OK = 0
EXIT_INVALID = 1
EXIT_INTERRUPTED = 130
EXIT_BY_OUTCOME = {
    SUCCEEDED: EXIT_OK,
    ALREADY_APPLIED: EXIT_OK,
    WOULD_APPLY: EXIT_OK,
    FAILED: 2,
    ROLLED_BACK: 2,
    CONFLICT: 2,
    NEEDS_PERSON: 3,
    INTERRUPTED: EXIT_INTERRUPTED,
}


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse exits 2 by default, which here means "rolled back or conflict"
        self.print_usage(sys.stderr)
        self.exit(EXIT_INVALID, f"{self.prog}: error: {message}\n")


def _parse_args(argv):
    parser = _Parser(prog="shiftctl", description="Safe multi-CDN traffic shifting")
    commands = parser.add_subparsers(dest="command", required=True)

    plan = commands.add_parser("plan", help="compare desired with live state and write a plan")
    plan.add_argument("--desired", type=Path, required=True, help="directory of desired state")
    plan.add_argument("--out", type=Path, required=True, help="plan file to write")
    plan.set_defaults(run=_plan)

    apply = commands.add_parser("apply", help="execute a reviewed plan")
    apply.add_argument("--plan", type=Path, required=True, help="plan file to execute")
    apply.add_argument("--dry-run", action="store_true", help="check the plan, write nothing")
    apply.set_defaults(run=_apply)

    for command in (plan, apply):
        command.add_argument("--config", type=Path, required=True)
        command.add_argument("--metrics-file", help="write Prometheus metrics here at the end")

    return parser.parse_args(argv)


def _print(text: str) -> None:
    """Print, and carry on if stdout is gone, so the exit code and metrics stay right."""
    with contextlib.suppress(OSError):
        print(text, flush=True)


def format_weights(weights: Weights) -> str:
    return " / ".join(f"{cdn} {weight}" for cdn, weight in sorted(weights.items()))


def _plan(args, metrics: Metrics, stop: threading.Event) -> int:
    config = load_config(args.config)
    policies, files_by_host, problems = load_desired(args.desired, config)
    live = None

    try:
        live = Client(config, read_token(config), metrics, stop).list_records()
    except InputError as exc:
        problems += exc.problems
    except ApiError as exc:
        problems.append(f"cannot read live records: {exc}")

    if live is not None:
        problems += [
            f"{file}: {host}: no live record, and shiftctl never creates one"
            for host, file in files_by_host.items()
            if host not in live
        ]

    if problems:
        raise InputError(*problems)

    plan = build_plan(policies, live, config)

    if stop.is_set():
        raise Stopped(maybe_applied=False)

    write_plan(plan, args.out)
    _print_plan(plan)
    _print(f"\nPlan written to {args.out}. After review, run:")
    _print(f"  shiftctl apply --config {args.config} --plan {args.out}")
    return EXIT_OK


def _apply(args, metrics: Metrics, stop: threading.Event) -> int:
    config = load_config(args.config)
    plan = read_plan(args.plan, config)
    client = Client(config, read_token(config), metrics, stop)

    if args.dry_run:
        _print_plan(plan)

    results = run_plan(plan, config, client, metrics, stop, args.dry_run)
    _print_summary(plan, results, args.dry_run)
    return EXIT_INTERRUPTED if stop.is_set() else exit_code(results)


def exit_code(results: list[Result]) -> int:
    if any(r.outcome == FAILED for r in results) and all(
        r.outcome in (FAILED, ALREADY_APPLIED, WOULD_APPLY) for r in results
    ):
        return EXIT_INVALID  # a pre-check failed and nothing was written

    return max((EXIT_BY_OUTCOME[r.outcome] for r in results), default=EXIT_OK)


def _print_summary(plan: dict, results: list[Result], dry_run: bool) -> None:
    _print("\nDry run, nothing was written:" if dry_run else "\nResult:")

    for result in results:
        known = "" if result.weights_certain else "  (LAST KNOWN, may be out of date)"
        _print(f"  {result.outcome.upper():16} {result.hostname}")
        _print(f"  {'':16} live: {format_weights(result.weights)}{known}")
        _print(f"  {'':16} {result.detail}")

        if result.unjudged:
            _print(
                f"  {'':16} NOT VERIFIED: too few requests to judge "
                f"{', '.join(sorted(result.unjudged))}"
            )

    for host in plan["unchanged"]:
        _print(f"  {'UNCHANGED':16} {host} (when planned)")

    changes = {change["hostname"]: change for change in plan["changes"]}
    urgent = [r for r in results if r.outcome == NEEDS_PERSON]

    if urgent:
        _print("\nACTION NEEDED. shiftctl could not bring these hostnames to a safe state:")

    for result in urgent:
        change = changes[result.hostname]
        _print(f"  {result.hostname} (owner {change['owner']})")
        _print(f"    weights before this run: {format_weights(change['start'])}")
        _print("    Check the live record and its health, then set the weights by hand.")


def _print_plan(plan: dict) -> None:
    _print(
        f"Plan for {plan['api_base_url']}: {len(plan['changes'])} to change, "
        f"{len(plan['unchanged'])} unchanged, {len(plan['unmanaged'])} unmanaged"
    )

    for change in plan["changes"]:
        _print(
            f"\n  {change['hostname']}  ({change['owner']}, live version {change['version']}, "
            f"max step {change['max_step']})"
        )
        _print(f"    now     {format_weights(change['start'])}")

        for number, step in enumerate(change["steps"], 1):
            _print(f"    step {number}  {format_weights(step)}")

    for title in ("unchanged", "unmanaged"):
        if plan[title]:
            _print(f"\n  {title}: {', '.join(plan[title])}")


def main(argv, stop: threading.Event) -> int:
    args = _parse_args(argv)
    metrics = Metrics()

    try:
        code = args.run(args, metrics, stop)
    except InputError as exc:
        for problem in exc.problems:
            log("error", "invalid_input", problem=problem)

        _print(f"{args.command} failed, nothing was changed. {len(exc.problems)} problem(s):")

        for problem in exc.problems:
            _print(f"  - {problem}")

        code = EXIT_INVALID
    except Stopped:
        _print(f"{args.command} was interrupted, nothing was changed.")
        code = EXIT_INTERRUPTED

    if args.metrics_file:
        try:
            metrics.write(args.metrics_file)
        except OSError as exc:
            log("error", "metrics_not_written", path=args.metrics_file, error=str(exc))

    log("info", "exit", command=args.command, code=code)
    return code


def entry_point() -> None:
    # A closed stdout or stderr is None in Python, and logging to it would crash the run.
    sys.stdout = sys.stdout or open(os.devnull, "w")
    sys.stderr = sys.stderr or open(os.devnull, "w")
    sys.stdout.reconfigure(errors="backslashreplace")  # names may not fit the terminal encoding

    # A Python signal handler interrupts the main thread anywhere, also inside the lock that
    # stop.set() needs, and would then wait forever. A thread that waits for signals cannot.
    signals = {signal.SIGINT, signal.SIGTERM}

    if signal.getsignal(signal.SIGHUP) != signal.SIG_IGN:  # a lost terminal, but respect nohup
        signals.add(signal.SIGHUP)

    signal.pthread_sigmask(signal.SIG_BLOCK, signals)
    stop = threading.Event()

    def watch():
        signal.sigwait(signals)
        stop.set()

    threading.Thread(target=watch, daemon=True).start()
    code = main(sys.argv[1:], stop)

    with contextlib.suppress(OSError):
        sys.stderr.flush()

    # A request that outlived the stop grace period must not keep the process alive.
    os._exit(code)
