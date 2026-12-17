# Sandbox Phase 5 extension boundary

Phase 5 is deliberately opt-in. The Phase 3 gVisor `runsc` backend remains the
default and the only backend enabled by the production examples.

## Runtime adapters

- `KataRuntimeAdapter` uses the same hardened Docker command contract with
  `kata-qemu` and an immutable image digest.
- `FirecrackerRuntimeAdapter` exposes pinned guest inputs and a jailer launch
  command, but guest-agent lifecycle operations fail closed until a Linux
  deployment provides the integration and its security tests.
- `runtime_factory.create_runtime_adapter()` selects a backend explicitly;
  unknown backends are rejected. The Kubernetes option requires
  `NLP_AGENT_SANDBOX_KUBERNETES_CLIENT_FACTORY` in the isolated Manager
  environment. The value is a `module:function` factory that returns an
  implementation of `KubernetesRuntimeClient`; it is loaded only by the
  Manager and fails closed when absent or incomplete.

The test and production publish workflows build the `sandbox-runtime` image,
promote its manifest digest alongside the application image, pull that exact
digest on the deployment host, and start `nova-sandbox-manager` with the
Docker socket. The deployment `.env` must set
`NLP_AGENT_SANDBOX_DOCKER_IMAGE_DIGEST` to the promoted runtime digest.
The Linux validation workflow records stage P50/P95 measurements and, on the
dedicated sandbox branch, commits the measured compatibility row back to
`configs/sandbox_preload_matrix.json`.

## Multi-node scheduling

`SandboxNodeScheduler` filters labels, taints, and available slots before
choosing a deterministic least-loaded node. `KubernetesRuntimeManifest`
produces a reviewable non-root Pod manifest with no service-account token and
all Linux capabilities dropped. Kubernetes API ownership remains with the
isolated Manager when a cluster deployment is introduced.

## Project Storage

Persistent project code is not enabled by default. `DisabledProjectStorage`
is the configured implementation unless the product explicitly sets both
`NLP_AGENT_SANDBOX_PROJECT_STORAGE_ENABLED=true` and a storage root. The local
opt-in implementation validates project-relative paths, rejects symlinks, and
writes files atomically.

## Classroom task admission

The classroom task endpoints use the authenticated user and active workspace
from the sandbox request scope. Submission requires a ready classroom worker
and uses a client-generated request key to recover a previously accepted task.

| Request | Result |
| --- | --- |
| `GET /api/v1/sandbox/classroom-mode` | Whether classroom task mode is configured and can accept new work |
| `POST /api/v1/sandbox/tasks` with `source` and `request_key` | `202` with the task ID, status, creation time, and queue deadline |
| `GET /api/v1/sandbox/tasks/{task_id}` | Current status for a task owned by the request scope |
| `POST /api/v1/sandbox/tasks/{task_id}/cancel` | Cancel a waiting task or request cancellation of an active execution |

Task responses include bounded stdout and stderr snapshots, a truncation flag,
and IDs for published artifacts. The browser uses the existing signed artifact
access endpoint to open previews.

Reusing a key with different source or submitting another task while one is
active returns `409`. A full queue returns `429`. When the worker is unavailable,
new submissions return `503` and previously accepted tasks can still be queried
or cancelled. Queries and cancellations outside the caller's user and workspace
return `404`.

An embedded deployment can pass `classroom_worker_factory` to `create_app()`
to bind a Worker to an authenticated `ResidentRunner` implementation. The
application starts and stops the poller with its lifespan. The Worker reuses
the sandbox authorization, execution audit, and artifact services. Apply the
classroom task migration and configure the existing artifact store before
enabling a deployment that publishes artifacts.

Submission and cancellation wake the local Worker after commit. Reconciliation
runs concurrently up to the configured slot count, with one in-flight operation
per attempt in that Worker. Starts trigger an early check after 80 ms. A final
result commit wakes the queue and releases execution capacity before ACK.
Acknowledgements have a separate concurrency limit equal to the slot count.
The Worker retains the pending flag until the ACK succeeds and keeps a 400 ms
fallback interval.

The local WebSocket hub sends `classroom.task.updated` with only `task_id` to
the owner in the authorized workspace. The student panel refreshes through
the same authenticated GET on changes and reconnect, coalesces overlapping
refreshes and polls every two seconds while connected to catch updates
from other Web replicas. Disconnected sockets fall back to 400 ms polling.
Both paths back off on errors. The elapsed time shown for a new
submission includes upload, queueing and delivery to the current page.

For the HTTPS Runner connection, set the following variables on the Web
service. Mount the token file only in that service.

| Variable | Value |
| --- | --- |
| `NLP_AGENT_CLASSROOM_RUNNER_URL` | Runner HTTPS origin reachable from Web |
| `NLP_AGENT_CLASSROOM_RUNNER_TOKEN_FILE` | Path to the mounted bearer token file |
| `NLP_AGENT_CLASSROOM_RUNNER_ID` | Stable Runner identity |
| `NLP_AGENT_CLASSROOM_RUNNER_EPOCH` | Expected generation of that Runner |
| `NLP_AGENT_CLASSROOM_RUNNER_WORKSPACE_ID` | ID of the pilot workspace |

Leave these variables unset to keep the existing Kernel flow. Web validates
the endpoint and credentials at startup. A configured pilot stays in classroom
mode while the Runner is unhealthy, and only admits submissions when the worker
reports readiness.

### Classroom inputs and capacity

Apply Alembic revision `20261213_classroom_inputs` before deploying the new
Worker. The optional `inputs` field on a task contains up to 16 objects with
`path` (one filename), `sha256` and `content_b64`. The decoded total is at most
1 MiB. Use HTTPS for browser file hashing. Only files chosen in the browser
are submitted. Changing a filename or its content requires a new request key.
Terminal transitions erase snapshots and source. The audit code hash remains
the SHA-256 of the source alone. Compose defaults Web artifact storage to
`/app/.data/classroom-artifacts` on the existing data volume.

| Web setting | Default | Meaning |
| --- | --- | --- |
| `NLP_AGENT_CLASSROOM_PROFILE` | `python-base` | Snapshot at submission. Base reserves 500 millicores, 256 MiB and 32 PIDs. `python-heavy` reserves 1000, 1024 and 64. |
| `NLP_AGENT_CLASSROOM_SLOTS` | 2 | Maximum active tasks per Runner generation |
| `NLP_AGENT_CLASSROOM_CPU_MILLI` | 1000 | Scheduling budget in millicores |
| `NLP_AGENT_CLASSROOM_MEMORY_MIB` | 1024 | Scheduling budget in MiB |
| `NLP_AGENT_CLASSROOM_PIDS` | 64 | Scheduling budget in processes |
| `NLP_AGENT_CLASSROOM_DRAIN` | false | Refuse new tasks while completing queued work and pending acknowledgements |

These are admission estimates for one Runner. The execution node must independently
enforce limits. The local fixture accepts only the base profile. Do not change
budgets, workspace or generation while work remains. Before reverting to Kernel
mode, set drain on every Web replica, restart Web with the same Runner settings,
then check the following query for the pilot workspace using a bound parameter:

```sql
SELECT status, COUNT(*) FROM nlp_sandbox_classroom_tasks
WHERE workspace_id = :workspace_id AND
  (status IN ('queued','preparing','running','collecting','recovering','cancelling')
   OR result_ack_pending = 1)
GROUP BY status;
```

Wait for zero rows and verify the Runner has no pending results before removing
the connection settings and restarting Web. The Kernel has different capacity
requirements. Keep the forward migration. A replacement generation blocks
dispatch while the previous generation has unfinished work. Restore the original
generation for reconciliation where possible. If cleanup cannot be confirmed,
keep admission closed and investigate on the execution node. Never clear an
assignment based solely on a lost connection.

### Linux task resource checks

`server/sandbox/runner_cgroup.py` provides the task cgroup lifecycle used by
the experimental `NsJailExecutor` in `server/sandbox/runner_nsjail.py`.
Neither the local fixture nor the Web service enables this adapter.
The Runner must live outside the delegated task subtree. The operator supplies
an empty, writable directory below `/sys/fs/cgroup` with CPU, memory and PID
controllers enabled for children. Do not give student processes access to
this directory. The component does not enable controllers or modify parent limits.

On a dedicated Linux test node, set `NOVA_TEST_CGROUP_ROOT` to that directory
for the test process and run
`python -m pytest -q -rs tests/test_sandbox_runner_cgroup.py`.
The Linux test places two trusted fixtures in separate groups, forks a child
in each and checks that draining one leaves the other running. A skip means
the kernel behavior is unverified. The other tests exercise control file
handling only.

The trusted helper waits for confirmed cgroup placement before executing
NsJail. The adapter drains the group before collecting flat regular files
and records memory peak and OOM events. Cleanup exceptions propagate to
the supervisor and block admission.
CPU quota limits processing rate, not total CPU time. The task group alone
does not isolate files, network, processes or system calls.

### Experimental NsJail acceptance test

The adapter targets the [NsJail 3.6 configuration schema](https://github.com/google/nsjail/blob/3.6/config.proto).
Schema review alone does not establish runtime compatibility. Use only a
dedicated test node. Do not grant extra privileges to Web or Docker Desktop.
The base profile requires operator-provisioned assets outside the repository:

- Set `NOVA_TEST_NSJAIL_DIR` to a trusted directory containing a reviewed
  root-owned `nsjail` executable, a nonempty reviewed `python.policy` seccomp
  allowlist and a separate read-only `rootfs` with Python at `/usr/bin/python3`.
  Include empty mount targets for `/workspace/main.py`, `/workspace/inputs`,
  `/workspace/artifacts`, `/tmp` and `/dev/shm`. Exclude host mounts, credentials,
  platform code and device nodes. Keep all control paths outside the rootfs.
- Provision `slot` under that directory as an empty private tmpfs owned by the
  launcher, at most 64 MiB and 4096 inodes. Set `NOVA_TEST_NSJAIL_UID` to a
  dedicated unused host UID/GID pair with the same numeric value, at least
  10000. Each concurrent slot needs its own identity and filesystem.
- With `NOVA_TEST_CGROUP_ROOT` configured as above, run
  `python -m pytest -q -rs tests/test_sandbox_runner_nsjail.py`. The opt-in
  smoke test checks Python startup, mapped identity, input, output and cleanup.

The opt-in suite also covers wall timeout, OOM and output truncation. For
parallel acceptance, provision a second bounded tmpfs named `slot-b` and set
`NOVA_TEST_NSJAIL_UID_SECOND` to its distinct unused host UID/GID. The parallel
test checks filesystem separation, read-only source, socket denial and
cancellation while the other task completes. These tests remain unverified
on Docker Desktop. Run them only on the dedicated provisioned node.

The supervisor can accept an executor instance as its execution callback.
Keep the student endpoint disabled pending validation of the binary, policy,
permissions, parallel task isolation, cancellation, resource pressure and recovery.
The [experimental image build](../sandbox-runtime/README.md#experimental-resident-runner)
packages a standard-library rootfs and candidate policy. It does not start
a production service or provision a delegated cgroup subtree.

Local Linux/amd64 build records (2026-12-14, Docker Desktop, no registry push):

| Image | Local manifest digest |
| --- | --- |
| `nova-classroom-rootfs:base` | `sha256:ce993b555347e8d93a1342799ffbae6973fc783bc62a22f1e2172f40fd3b83c6` |
| `nova-classroom-runner:3.6` | `sha256:68823be19aee7d1896621e458ec1d1ff61350b175dca3a515f22ce12756c4583` |

The rootfs ran Python 3.12.16 as UID 1000 with a read-only workspace and
inputs. A fixed CSV calculation wrote 42 to a writable artifact tmpfs.
The filter test ran independently in the build stage. Neither check verifies
the combined NsJail and cgroup execution path.

After packaging the TLS service and adding fork denial verification, the local
Runner manifest is `sha256:dd8574196d3313cce41b333da2399612dd27dae9bb4ac074a441879a52c25c8d`.
The rootfs digest is unchanged. The build and self-check succeeded with no
network or additional container capabilities at runtime.

### Private Runner service

The image includes `server.sandbox.runner_service`. Its default command still
performs packaging checks and exits. On a provisioned Linux execution node,
start the service explicitly with
`python -B -m server.sandbox.runner_service --config /run/nova/runner.json`.
Example settings, with paths resolved by the operator:

```json
{
  "runner_id": "classroom-test-1",
  "runner_epoch": "acceptance-1",
  "host": "127.0.0.1",
  "port": 8443,
  "binary": "/opt/nova/nsjail",
  "rootfs": "/opt/nova/rootfs",
  "policy": "/opt/nova/python.policy",
  "cgroups": "/sys/fs/cgroup/nova-tasks",
  "slots": [
    {"root": "/run/nova/slot-a", "uid": 12001},
    {"root": "/run/nova/slot-b", "uid": 12002}
  ],
  "journal_dir": "/var/lib/nova-runner",
  "token_file": "/run/nova/token",
  "certificate": "/run/nova/server.pem",
  "private_key": "/run/nova/server.key"
}
```

The rootfs filesystem must be read-only. Each slot is a separate bounded tmpfs
with a private launcher-owned root. The current launcher needs permission to
map task identities, change ownership and create namespaces. The image's
default unprivileged packaging check does not provide these permissions.
Establish the permission matrix on the dedicated node before enabling execution.
Create the persistent journal directory with mode 0700, owned by the launcher,
and keep secrets outside the rootfs and slot mounts. The listener uses TLS and
a shared service token. Configure Web with a certificate hostname and CA chain
that its HTTPS client trusts. Open only the execution-node connection required
by Web. The configuration has no student-supplied executable, mount or policy.

The service validates protocol fields, duplicate HTTP headers, identity, token,
input snapshots and request size before dispatch. It caps connections at 32
and authenticates each request independently. Web reuses HTTP/1.1 connections
for up to 100 sequential requests, with a 10 second deadline per request
including idle time. Invalid frames and explicit close requests end the connection.
A process lock prevents two services from opening the same SQLite journal.
Graceful shutdown stops admission, signals active attempts and waits for cleanup.
An interrupted running journal entry blocks admission after restart.

Reservations, starts, results and ACKs are journalled before successful replies.
A failed result commit leaves cleanup unconfirmed and quarantines the generation.
The service currently exposes the base profile only. No Piston comparison,
parallel namespace acceptance or classroom rollout is implied by protocol tests.

### Disposable MySQL verification

Run `python -B -m tests.load.classroom_mysql` from the project root with the
development environment active and Docker running. The command creates a random
`classroom_test_` database in a pinned MySQL 8.4 container, binds a random loopback
port, applies the complete migration chain and runs foundation and classroom
concurrency tests. It removes only its own container on exit. Passwords are
random and redacted from output. No existing database is used.

The 2026-12-14 run passed 14 tests, including actual MySQL table comments,
concurrent idempotent submissions, two Worker instances sharing a constrained
budget and single publication of completed results. The executor in this test
is simulated. Add `--full` to run all tests with the disposable database and
write a redacted report to `.artifacts/classroom-mysql-full.log`.

### Local validation status

On 2026-12-14 the focused Windows suite passed 105 tests with 8 platform or
service-dependent skips. A non-root, disconnected Linux container passed 20
component tests, including advisory journal locking and artifact descriptor
checks. Four opt-in tests require delegated cgroups and a provisioned jail node.
Ruff checks passed across `configs core gateway server tests scripts migrations`.

The complete `tests` run used a freshly migrated disposable MySQL service and
reported 2511 passed, 177 skipped and 2 failures. Both failures were in unchanged
`tests/test_vision_execution.py`. An isolated rerun passed the batch concurrency
case and reproduced the deadline assertion `240.0 < 240` (13 passed, 1 failed).
These failures have not been fixed by the classroom changes. Retain the complete
redacted log and verify them in the Linux CI environment before merging.

Remaining release gates are the combined NsJail/cgroup permission matrix,
parallel namespace and resource-pressure acceptance, durable node replacement
cleanup, dependency-rich course profiles, browser-to-Runner 2/8/40-user tests
and a pilot rollout with rollback rehearsal. The current base rootfs and local
microbenchmark do not establish those results.

### Runner HTTPS protocol

Web sends JSON with bearer authentication to `POST /v1/runner/{operation}`.
Every request includes `runner_id` and `runner_epoch`. Attempt operations
also include `task_id`, `attempt_id` and `claim_epoch`. The Runner must
validate the service token and generation before processing each operation.

| Operation | Extra request fields | Successful response |
| --- | --- | --- |
| `health` | Optional `supports_sync` | `200` with `runner_id`, `runner_epoch`, `ready` and negotiated `supports_sync` |
| `reserve` | `profile_version`, `expires_at` | `200` with `token` and `expires_at` |
| `start` | `reservation_token`, `source`, `inputs` | `204` |
| `status` | None | `200` with `state` and `cleanup_confirmed`, or `404` if unknown |
| `renew` | `reservation_token`, `expires_at` | `200` with `token` and `expires_at` |
| `cancel` | None | `204` |
| `sync` | `after`, `limit` | `200` with `status`, one page of `events` and nullable `result` |
| `events` | `after`, `limit` | `200` with an `events` array containing `sequence`, `kind` and optional `content_b64` |
| `result` | None | `200` with `last_event_sequence`, `exit_code`, `reason`, `artifacts` and optional `peak_memory_bytes`, or `404` while unavailable |
| `acknowledge-result` | None | `204` |

Use `sync` only when both sides advertise `supports_sync: true` at health
check time. Otherwise use the separate reads. A missing attempt returns
a null status, empty events and no result. An HTTP error is not proof
of a missing attempt. Only the final page after cleanup carries a result.
The Worker validates contiguous sequences and commits the final event and
result before sending a separate ACK. Allow the new POST path on each
Runner proxy before enabling the updated service.

Timestamps include a UTC offset. File entries carry `path`, `sha256` and
`content_b64`. Return identity-encoded JSON. The Python contract defines valid
states, event kinds and exit reasons. Reserve, start, cancel and result
acknowledgement must tolerate repeated requests for the same attempt.

The isolated Linux service must implement this protocol. A Worker reconnecting
to the same Runner generation reconciles existing attempts. Attempts belonging
to an unavailable generation retain their assignment pending confirmed cleanup.

## Runtime snapshots

Snapshots remain disabled by default. `RuntimeSnapshotPolicy` requires an
explicit enablement flag, a recognized backend, clean runtime state, and
entropy re-seeding. No snapshot command is issued until the backend-specific
guest lifecycle and restore tests satisfy that gate.
