# shiftctl

Plans CDN weight changes from files in Git and applies them in small steps, checking health after
each one. The assignment is in [BRIEF.md](BRIEF.md).

## Run it

Needs Python 3.11 or later. On Debian and Ubuntu, `python3 -m venv` also needs the `python3-venv`
package.

```sh
make setup                               # creates .venv and installs shiftctl into it
make test                                # all tests, no running mock needed
make lint

python3 mock_traffic_api.py --scenario happy        # in a second terminal

export SHIFTCTL_TOKEN=dev-token
.venv/bin/shiftctl plan  --config shiftctl.yaml --desired ./desired --out plan.json
.venv/bin/shiftctl apply --config shiftctl.yaml --plan plan.json --dry-run
.venv/bin/shiftctl apply --config shiftctl.yaml --plan plan.json --metrics-file shiftctl.prom
```

The plan and the summary go to stdout, JSON logs to stderr (`2>apply.log` separates them).

Libraries: `PyYAML` reads the YAML files, `prometheus_client` writes the metrics file. `pytest`,
`ruff` and `flake8` (with `flake8-bas`, for blank lines around blocks) are for development.
HTTP uses the standard library.

Every pull request runs lint, the tests and `pip-audit` (known vulnerabilities in the installed
packages) in GitHub Actions.

## Design

| File | Job |
|---|---|
| `config.py` | Loads the config and desired state, collects every problem |
| `planner.py` | Splits changes into steps. Builds, writes and verifies the plan file |
| `api.py` | HTTP client: rate limit, retries, pagination, conditional writes |
| `apply.py` | Health gate, the rollout of one hostname, and the parallel run |
| `observability.py` | JSON logs and metrics |
| `cli.py` | Arguments, signals, readable output, exit codes |

One hostname moves like this:

```text
read record ─ matches plan? ─ no ─> conflict, or already applied
      │ yes
      v
 ┌> write step (If-Match) ── 412, not our write ─> conflict, stop
 │    │
 │  soak, read health ── gate failed or unreadable ─> rollback ── fails ─> needs a person
 │    │ passed
 └────┘ more steps
      │ last step
      v
read record again ── changed meanwhile ─> conflict
      │
      v
  succeeded
```

**Steps.** Rounding a straight line can move a CDN by more than `max_step`. The planner moves whole
points instead: each step moves a CDN by at least what the later steps could not cover and by at
most `max_step`. No CDN ever overshoots its start or target.

**Plan file.** It carries a SHA-256 checksum, and `apply` also checks that the steps are safe. The
checksum finds accidents. It is not a signature, so it does not stop someone who recomputes it. The
plan also records the API URL, so a staging plan cannot run against production.

**Writes with an unknown result.** After a timeout or 5xx, the write may still be live, and the
retry then gets a 412 caused by our own write. `shiftctl` reads the record and accepts it only if
`updated_by` is the `change_id` it sent. The `change_id` is `plan:hostname:step:run`. The random
run part matters: without it, two people applying the same plan would each accept the other's writes.

**Retries.** At most 6 attempts per request, for 429, 5xx, timeouts, connection errors and invalid
JSON. The delay is random between 0 and 0.5 s at first, doubling each time up to 8 s. A 429 holds
back all threads for the whole `Retry-After` period. All threads share a limit of 4 requests per second, below the
API's 5, because other clients share that limit.

## Decisions

| Case | What it does | Why |
|---|---|---|
| Too few requests to judge | Continues and logs a warning each time. The summary prints `NOT VERIFIED` if it was still so at the last check | `status.streamco.example` gets 40 requests a minute and could otherwise never move. The cost: a broken CDN can go live on a quiet hostname. |
| Health cannot be read after retries | Rolls back | Without data, nobody knows that viewers are fine. |
| Rollback | One write, ignoring `max_step` | Viewers are seeing errors. Reverse steps would keep them there for several more soaks. The cost: the starting CDNs get the traffic back at once. |
| Rollback fails | Exit 3 and an `ACTION NEEDED` block with owner and starting weights | |
| Someone edits the record before a rollback | Leaves their edit alone, exit 3 | Health is bad and the live weights are theirs, so a person must decide. |
| A step cannot be written | Reads the record. Later steps: rolls back. First step: `FAILED` if the API refused it outright, exit 3 if it may still go live. Record unreadable: exit 3 | A slow server may apply the write after we looked. If our own late step blocks the rollback, it is retried from there. |
| Someone edits during the last soak | Reads the record once more and reports a conflict | No later write would notice it. |
| Ctrl-C, SIGTERM or a lost terminal (SIGHUP, unless run with `nohup`) | Starts nothing new and leaves weights where they are. Running requests and rollbacks get 5 s. `plan` writes nothing and stops when its current request ends, at most about `timeout_seconds` later | A half-finished shift passed its last check or was about to be checked. Going back is a decision for the person who pressed Ctrl-C. |
| Weights not read, or a write cut off | Marks them `LAST KNOWN, may be out of date` | |
| Every hostname failed before any write | Exit 1, not 2 | Matches "a pre-check failed, no writes". |
| Wrong command-line usage | Exit 1, not the `argparse` default 2 | 2 means rolled back or conflict. |
| Unknown or duplicate keys in desired state | Rejected | `max_steps: 5` would otherwise silently mean 25. |

A failed `plan` leaves an older plan file in place. If it is out of date, `apply` reports conflicts.

**Draining a broken CDN.** The brief says the gate covers every CDN with weight above 0. That
includes the CDN being drained. If it is already failing, a drain in several steps fails its first
check and rolls back onto it. For an incident, set `max_step: 100` so that the drain is one step.

## Before production use

- Set `soak_seconds` to at least twice the TTL, as the brief says. The default of 3 s suits the mock.
- Make an explicit incident mode for the drain case above.
- Compare error ratios with a baseline from before the change, and check latency as well as 5xx.
- Decide per hostname whether an unverified step may continue.
- Sign plans, or run `apply` only in CI on a plan artifact that was approved.
- Share the rate limit between runs. Today each process has its own.
- Send the metrics somewhere, for example through the node_exporter textfile collector.
- Use an HTTP client with a total deadline. The timeout here covers each socket read.

## Left out

- Resuming a crashed `apply`. Make a new plan instead, which starts from the live weights.
- A property-testing library. A seeded loop checks the step rules on 5,000 random changes.

## What the AI got wrong

I used Claude Code for this project.

1. **A security test that could not fail.** The test that the token never appears in the logs read
   the captured output twice. The second read is always empty, so the assertion about the token
   checked an empty string. Reading the test again showed it. It now reads the output once.
2. **A setting that ignored changes.** The request rate was a default argument,
   `requests_per_second=REQUESTS_PER_SECOND`. Python evaluates that once, at import, so tests that
   lowered the limit changed nothing. It is now read when the client is created.

3. **A lost log reader cancelled rollbacks.** `log()` let `BrokenPipeError` escape, which killed the
   rollout thread just before its rollback write. `apply 2>&1 | tee run.log` plus Ctrl-C is enough.
   A separate AI review found it by closing stderr during a run. Output errors are now ignored.
4. **Too much trust in one read.** After a failed write, an unchanged record was reported as proof
   that the write was not live. A slow server can still apply it later. The same review showed this
   with a write delayed by 7 s. The weights are now marked uncertain.

5. **A signal handler that could hang.** The handler called `Event.set()`. A second signal at the
   wrong moment ran it again inside its own lock, and `apply` hung in 8 of 100 runs. The review
   found this by sending two signals 0.2 ms apart. A thread now waits for signals instead.

## Time spent

TODO(Martin): fill in.
