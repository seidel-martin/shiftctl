"""Command line: arguments, signals, readable output and exit codes."""

import argparse
import signal
import sys
import threading
from pathlib import Path

from .api import ApiError, Client, Stopped, read_token
from .config import InputError, load_config, load_desired
from .observability import Metrics, log
from .planner import Weights, build_plan, write_plan

EXIT_OK = 0
EXIT_INVALID = 1
EXIT_INTERRUPTED = 130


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

    for command in (plan,):
        command.add_argument("--config", type=Path, required=True)
        command.add_argument("--metrics-file", help="write Prometheus metrics here at the end")
    return parser.parse_args(argv)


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
        raise Stopped
    write_plan(plan, args.out)
    _print_plan(plan)
    print(f"\nPlan written to {args.out}. After review, run:")
    print(f"  shiftctl apply --config {args.config} --plan {args.out}")
    return EXIT_OK


def _print_plan(plan: dict) -> None:
    print(
        f"Plan for {plan['api_base_url']}: {len(plan['changes'])} to change, "
        f"{len(plan['unchanged'])} unchanged, {len(plan['unmanaged'])} unmanaged"
    )
    for change in plan["changes"]:
        print(
            f"\n  {change['hostname']}  ({change['owner']}, live version {change['version']}, "
            f"max step {change['max_step']})"
        )
        print(f"    now     {format_weights(change['start'])}")
        for number, step in enumerate(change["steps"], 1):
            print(f"    step {number}  {format_weights(step)}")
    for title in ("unchanged", "unmanaged"):
        if plan[title]:
            print(f"\n  {title}: {', '.join(plan[title])}")


def main(argv=None) -> int:
    args = _parse_args(argv)
    metrics = Metrics()
    stop = threading.Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: stop.set())
    try:
        code = args.run(args, metrics, stop)
    except InputError as exc:
        for problem in exc.problems:
            log("error", "invalid_input", problem=problem)
        print(f"{args.command} failed, nothing was changed. {len(exc.problems)} problem(s):")
        for problem in exc.problems:
            print(f"  - {problem}")
        code = EXIT_INVALID
    except Stopped:
        print(f"{args.command} was interrupted, nothing was changed.")
        code = EXIT_INTERRUPTED
    if args.metrics_file:
        try:
            metrics.write(args.metrics_file)
        except OSError as exc:
            log("error", "metrics_not_written", path=args.metrics_file, error=str(exc))
    log("info", "exit", command=args.command, code=code)
    return code
