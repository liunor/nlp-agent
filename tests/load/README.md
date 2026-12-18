# T07 classroom load test

This runner targets only an already provisioned test/staging deployment. It
refuses production or unknown environments, requires a controlled fake-model
endpoint, and never creates accounts or databases. Each virtual student gets a
separate HTTP cookie jar, WebSocket, and conversation. Provision the accounts
named by `username_format` before running it; use the same test-only password
for them via the profile's password environment variable.

## Resident Runner classroom capacity

For local simulation, run the classroom task, Runner client and load harness
tests together. The task lifecycle test uses the production task routes, Worker
and HTTP client with SQLite and an in-process Runner simulator. The simulator
returns predefined events and results and can drop start and acknowledgement
responses after recording the operation. The load harness tests exercise the
staged workload, stop conditions and reporting with synthetic responses.

```powershell
uv run pytest -q tests/test_sandbox_classroom_tasks.py tests/test_sandbox_runner_client.py tests/test_classroom_sandbox_load.py
```

Linux process isolation, MySQL concurrency, Runner generation replacement and
real capacity measurements remain deployment verification items.

Run the sandbox-specific profile against a provisioned test or staging
deployment with the Runner configured for the test workspace. Use distinct
synthetic accounts whose login sessions select that workspace. The command
starts at two students, then proceeds to eight, forty and optionally fifty
if the previous stage completes. Use `--max-students 2` for a smoke run.

```powershell
$env:T07_TEST_PASSWORD = 'a-test-only-password'
uv run python -m tests.load.classroom_sandbox --base-url https://classroom-test.example --profile tests/load/profiles/t07-50-users.json --max-students 40 --waves 2
```

For the dual Runner comparison, use `--max-students 50 --waves 1` twice,
first with `--workload light` and then with `--workload wait1`. Compare
the 40 and 50 student stages at the same polling interval. Each wave
reports elapsed seconds, completed tasks per second and latency percentiles.
The HTTP harness does not exercise browser WebSocket refresh behavior.

Match request `task_id` to `task=` in Web and Runner INFO logs. Use
`attempt=` to distinguish attempts. The submit timer starts in the handler
after authentication. Checkout includes connection acquisition and setup.
Queue lookup includes SQL execution and transport as well as lock waits.
The lock processing interval ends before transaction commit. Queue wait
runs from creation to scheduling. Refill measures local result commit to
the next claim on the same Worker, without identifying a physical slot.
Execution is measured from the jail start marker to observed process exit.
Do not add overlapping timers or percentiles across stages.

By default each wave rotates light, Matplotlib and scikit-learn scripts. Reports include
admissions, rejections, terminal outcomes, P50/P95 by stage and workload,
sample counts, and any reported task peak memory. The start, output and
cleanup times measure when the polling client first observes each milestone.
A missing marker, required plot artifact, or cleanup confirmation fails the
stage. The command emits JSON and exits nonzero on a failed stage.

Each stage samples the home page and the signed-in session list for five
seconds before submitting tasks, then samples them again during execution.
Use `--baseline-seconds` to extend the baseline. The `site_baseline` and
`site_under_load` reports include HTTP status counts, transport errors and
latency percentiles for successful responses. Short waves can yield few
samples, so report the sample counts alongside the percentiles.

Collect Runner cgroup, container lifecycle and host resource measurements
on the test node during each run. Use those measurements with the JSON report
to determine capacity and check resource cleanup over repeated waves.

Use `--endurance-tasks 1000` to run the light script in batches of two after
the selected classroom stages pass. The report includes a checkpoint every
50 submissions and stops on the first failed batch. It reports accepted tasks
whose cleanup was not observed and task peak memory per checkpoint.

On the test node, add `--runner-container-id <full-id>` to capture the same
Runner container's Docker memory and PID counts before the endurance run
and at each checkpoint. Run with the Docker context that owns that container.
These snapshots do not cover cgroup residue, open file descriptors or transient
container lifecycle events. Record those separately when accepting the deployment.

Run the fake OpenAI-compatible model on loopback and point the test deployment's
model endpoint at it. Do not configure real Provider credentials for the large
load profile. The fake server's mode-control API is loopback-only and requires
a separate test token.

```powershell
$env:T07_TEST_PASSWORD = 'a-test-only-password'
$env:T07_FAKE_PROVIDER_CONTROL_URL = 'http://127.0.0.1:8767'
$env:T07_FAKE_PROVIDER_CONTROL_TOKEN = 'a-different-test-only-token'
uv run python tests\load\fake_model_provider.py --port 8767
```

In another PowerShell session, after the isolated deployment reports
`test`/`staging` from `/health/ready`:

```powershell
uv run python tests\load\t07_classroom_load.py `
  --base-url http://127.0.0.1:8765 `
  --profile tests\load\profiles\t07-50-users.json `
  --run-kind regression `
  --output artifacts\load-tests\t07\regression.json
```

The output path must be new and stay under `artifacts/load-tests/t07`; existing
reports are never overwritten. `baseline-summary.md` is intentionally generated
only after an actual run, with the command output and environment metadata.
For a pre-fix baseline, use a separate checkout at frozen product commit
`8e83a7296a534504f6f5ef4320046d734412142b`, place the load tooling there,
and pass `--run-kind baseline --baseline-ref 8e83a7296a534504f6f5ef4320046d734412142b`
with `--output artifacts/load-tests/t07/baseline.json`. The runner rejects a
different HEAD or any modified/untracked product code. Use a profile recording
the actual old deployment configuration (initially 1×1), then repeat the same
workload at 1×4 and 2×4 with separate regression reports. Results from this
changed worktree cannot be labelled a pre-fix baseline.
The old product does not expose an environment label in its health response.
In that frozen checkout only, start Web with the test-only adapter:

```powershell
$env:NLP_AGENT_DEPLOYMENT_ENV = 'test'
# Supply the managed disposable MySQL/Redis settings first; never production.
uv run uvicorn tests.load.baseline_entrypoint:app --host 127.0.0.1 --port 8765
```

The adapter refuses a modified product checkout or a database other than a
loopback `mysql+aiomysql` database named `nlp_agent_api_http_*`. It only adds
health metadata; the product modules remain unchanged. Copy test tooling, not
the repaired product code, to the baseline checkout. No pre-fix measurements
have been generated by this patch.
The worker replica/concurrency and DB-pool values in the profile are declarations
for the deployment under test; verify they match the isolated deployment before
running. `/health/ready` currently verifies only that the target identifies as
test/staging and is ready, not those topology values.

### Current-source isolated capacity comparison

`python -m tests.load.run_isolated --run-kind regression --replicas 2 --concurrency 2
--output artifacts/load-tests/t07/capacity-2x2.json` provisions only disposable
loopback services and synthetic accounts. Current-source regression runs explicitly
set Web async/sync pools to 5+5, Worker async pools to 2+1 per engine, Worker sync
pools to 4+2, and the pool wait timeout to 5 seconds. The profile is derived from
the environment actually supplied to those processes. Live Redis heartbeats must
show the requested Worker count and concurrency before and after the workload.
No deployment, real roster, real model credentials or live Worker change is involved.

The CI comparison measures 1x1, 1x2, 2x2 and 2x4 against the same 50-user,
30-task, 20-second fake-model workload. Its measurement job permits only the
existing latency-SLO failures to finish as measurements; those failures remain in
each JSON report and emit a CI warning. A green measurement job does not mean
the workload SLO passed. Authentication, task completion, event integrity,
Provider-error handling or topology failures still fail the job. This is a
configuration comparison on hosted CI, not an accepted VPS or multi-class capacity.

The separately flagged `--comparison-users 120` mode provisions three disposable
40-student classrooms. It retains 30 fake-model tasks and the same latency SLOs;
it represents 120 online users with 30 task submissions, not 120 simultaneous AI
tasks. The load runner requires `--isolated-three-class-comparison`, an HTTP IPv4
loopback target and regression mode for this size. The original 50-user release
profile and frozen baseline gate remain fixed. The fake-Provider control and
test/staging health checks still run before any login workload.

To test Provider 401/429/503/timeout handling, the runner asks the fake server
to switch modes and verifies the switch response. Each case must receive 202,
reach `failed` with the matching `upstream_*` error kind, have exactly one terminal
event, and preserve the browser session. A missing terminal event or a timeout
fails the run even when `/auth/session` remains 200.

Current-source isolated comparisons also record bounded Gateway submission
timings, including conversation resolution/touch, repository admission and SQL
named-lock/row-lock waits. This observer is imported only by the disposable
regression Web entrypoint and independently refuses non-loopback/business DBs
or baseline mode. It does not bypass or change transactions, quotas or locks.
Only fixed stage names and numeric aggregates are logged; payloads, SQL text,
parameters, identities and exception messages are not recorded. At most 4096
durations per stage are kept. The final report includes the four Provider-fault
submissions; nested stage times overlap and must not be added together.

WebSocket setup diagnostics distinguish the HTTP ticket request/response,
protocol upgrade and application-ready stages. Failures remain failures and are
not retried automatically. If upgrade succeeded but ready failed or was cancelled,
the fixture closes that owned connection before returning or propagating cancellation.

Each student's HTTP client retires idle pooled connections after two seconds,
before the isolated Uvicorn server's default five-second keep-alive timeout.
The login ramp can otherwise place a ticket POST exactly at the server's idle
disconnect boundary. Cookies and CSRF state stay on the same client, and requests
within a burst still reuse connections. Ticket POSTs are never retried to hide
transport failures; the full login, WebSocket and workload assertions stay unchanged.

## Classroom Runner Docker smoke test

From the repository root, activate the project environment with test dependencies
and run `python -m tests.load.classroom_docker` with Docker running in Linux container mode.
The test uses `python:3.12-slim`, a temporary read-only bind mount and a random
loopback port. It generates disposable TLS credentials and stops its own container
on exit. The worker uses in-memory SQLite, mock authorization and publication.
The HTTPS simulator returns canned output for completion, cancellation and
artifact checks. It never executes submitted code or verifies production isolation.

### Trusted local execution

Run `python -m tests.load.classroom_docker --local` to exercise the Worker and
HTTPS protocol with fixed repository fixtures in fresh Python processes.
The test rejects unknown scripts, repeats start, times out a sleeping process,
cancels another and reads a CSV to produce an artifact. The supervisor journals
attempts and unacknowledged results in SQLite on temporary storage. It survives
a process restart with the same journal, but removing the container loses it.
An interrupted running attempt requires cleanup verification and blocks admission.
Never expose this test endpoint to students. It shares the container kernel,
filesystem, UID and network with the supervisor. There is no per-task jail.

Run `python -m tests.load.classroom_docker --benchmark` for an offline microbenchmark
with two slots, one CPU, 256 MiB and 64 PIDs. The process fixture runs without
HTTP, Worker, database, browser or per-task isolation. Times are milliseconds
from wave submission to process launch, first pipe output and completed cleanup.
Each pair reports P50 / P95. The 1,000-task run uses 25 waves of 40.

| Local Docker Desktop, 2026-12-13 | Launch | Output | Cleanup complete |
| --- | --- | --- | --- |
| 2 | 1.72 / 1.83 | 12.25 / 13.91 | 14.56 / 16.17 |
| 8 | 20.15 / 89.61 | 29.83 / 98.12 | 32.13 / 99.95 |
| 40 | 220.86 / 492.28 | 285.97 / 501.46 | 288.22 / 503.37 |
| 1,000 | 220.89 / 473.48 | 262.18 / 485.17 | 269.23 / 486.95 |

Container `fdef4b2dfb68` started and ended with 7 supervisor FDs, 1 PID,
zero temporary entries and no OOM kills. Cgroup memory rose from 19,193,856
to 23,642,112 bytes. Further runs are needed to establish steady state.
The host used Docker Desktop on WSL2 with a read-only cgroup v2 mount.
Dedicated Linux isolation, cross-task checks, real course dependencies,
browser latency, production rollout and comparison with gVisor remain unverified.

### Repeated local fixture runs

On 2026-12-14 a repeat run exposed a benchmark assertion that assumed a whole
stdout line arrived in one pipe read. The benchmark now combines all stdout
chunks before checking the result and reports the fixed fixture's exit code
and events on failure. Three fresh containers then each completed the 2/8/40
waves and 1,000 lightweight tasks.

| Trial | Container | Memory before / after (bytes) | 1,000-task completion P95 (ms) |
| --- | --- | --- | --- |
| 1 | `6980f8466b45` | 19,349,504 / 22,532,096 | 492.63 |
| 2 | `096ad541ce06` | 19,668,992 / 23,511,040 | 494.76 |
| 3 | `3accd52836b7` | 18,866,176 / 23,248,896 | 495.22 |

Each trial ended with 7 supervisor FDs, 1 PID, zero temporary entries and
zero OOM kills. This is three independent container microbenchmarks. Memory
growth within each run still requires longer idle and trend measurements.
The logs are in `.artifacts/classroom-benchmark-repeat-fixed.log`; the failed
pre-fix run is retained in `.artifacts/classroom-benchmark-repeat.log`.
