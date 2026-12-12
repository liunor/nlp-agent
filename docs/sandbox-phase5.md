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

### Runner HTTPS protocol

Web sends JSON with bearer authentication to `POST /v1/runner/{operation}`.
Every request includes `runner_id` and `runner_epoch`. Attempt operations
also include `task_id`, `attempt_id` and `claim_epoch`. The Runner must
validate the service token and generation before processing each operation.

| Operation | Extra request fields | Successful response |
| --- | --- | --- |
| `health` | None | `200` with `runner_id`, `runner_epoch` and `ready` |
| `reserve` | `profile_version`, `expires_at` | `200` with `token` and `expires_at` |
| `start` | `reservation_token`, `source`, `inputs` | `204` |
| `status` | None | `200` with `state` and `cleanup_confirmed`, or `404` if unknown |
| `renew` | `reservation_token`, `expires_at` | `200` with `token` and `expires_at` |
| `cancel` | None | `204` |
| `events` | `after`, `limit` | `200` with an `events` array containing `sequence`, `kind` and optional `content_b64` |
| `result` | None | `200` with `last_event_sequence`, `exit_code`, `reason`, `artifacts` and optional `peak_memory_bytes`, or `404` while unavailable |
| `acknowledge-result` | None | `204` |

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
