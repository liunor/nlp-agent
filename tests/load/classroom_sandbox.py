"""Measure 2, 8, 40 and 50 student submission waves on a test or staging deployment."""

from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from contextlib import AsyncExitStack
import json
from math import ceil
from pathlib import Path
import re
from time import monotonic, perf_counter
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx

from .t07_classroom_load import LoadTestError, _check_target, _profile_users, validate_base_url


STAGES = (2, 8, 40, 50)
WAIT_ONE = ("wait1", "import time; time.sleep(1); print(499500, flush=True)", "499500", False)
TERMINAL = {"completed", "failed", "cancelled", "expired", "timed_out"}
SITE_PATHS = ("/", "/api/v1/sessions")
WORKLOADS = (
    ("light", "print(sum(range(1000)), flush=True)", "499500", False),
    ("plot", """from pathlib import Path
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
Path("artifacts").mkdir(exist_ok=True)
plt.plot([1, 2, 3], [1, 4, 9])
plt.savefig("artifacts/classroom-benchmark.png")
print("plot-ready", flush=True)
""", "plot-ready", True),
    ("model", """from sklearn.linear_model import LogisticRegression
model = LogisticRegression().fit([[0], [1], [3], [4]], [0, 0, 1, 1])
assert model.predict([[4]]).tolist() == [1]
print("model-ready", flush=True)
""", "model-ready", False),
)


def _percentiles(values: list[float]) -> dict:
    values = sorted(values)
    return {
        "samples": len(values),
        "p50": values[ceil(len(values) * 0.50) - 1] if values else None,
        "p95": values[ceil(len(values) * 0.95) - 1] if values else None,
    }


def summarize(rows: list[dict]) -> dict:
    fields = (
        "submit_ms", "observed_start_ms", "observed_output_ms", "terminal_ms",
        "observed_cleanup_ms", "peak_memory_bytes",
    )
    outcomes = Counter(row["outcome"] for row in rows)
    return {
        "attempted": len(rows),
        "accepted": sum(row.get("http_status") == 202 for row in rows),
        "outcomes": dict(outcomes),
        "completion_rate": round(outcomes["completed"] / len(rows), 4),
        "rejection_rate": round(outcomes["rejected"] / len(rows), 4),
        "metrics": {field: _percentiles([row[field] for row in rows if row.get(field) is not None]) for field in fields},
    }


async def _probe_site(client: httpx.AsyncClient, path: str) -> dict:
    started = monotonic()
    try:
        response = await client.get(path, timeout=5)
    except httpx.HTTPError as error:
        return {"path": path, "transport_error": type(error).__name__}
    return {"path": path, "status": response.status_code, "ms": round((monotonic() - started) * 1000, 3)}


async def sample_site(
    page: httpx.AsyncClient, authenticated: httpx.AsyncClient, stop: asyncio.Event,
) -> list[dict]:
    samples = []
    while True:
        samples.extend(await asyncio.gather(
            _probe_site(page, SITE_PATHS[0]), _probe_site(authenticated, SITE_PATHS[1]),
        ))
        try:
            await asyncio.wait_for(stop.wait(), timeout=1)
            return samples
        except TimeoutError:
            continue


def summarize_site(samples: list[dict]) -> dict:
    summary = {}
    for path in SITE_PATHS:
        matching = [sample for sample in samples if sample["path"] == path]
        status_counts = Counter(str(sample["status"]) for sample in matching if "status" in sample)
        transport_errors = Counter(sample["transport_error"] for sample in matching if "transport_error" in sample)
        errors = len(matching) - status_counts["200"]
        summary[path] = {
            "requests": len(matching), "http_statuses": dict(status_counts), "transport_errors": dict(transport_errors),
            "error_rate": round(errors / len(matching), 4) if matching else None,
            "latency_ms": _percentiles([sample["ms"] for sample in matching if sample.get("status") == 200]),
        }
    return summary


async def sample_runner_container(container_id: str) -> dict:
    """Read a Docker sample from the test node using a full immutable ID."""
    if not re.fullmatch(r"[0-9a-f]{64}", container_id):
        raise ValueError("Runner container observation requires a full lowercase Docker ID.")
    try:
        process = await asyncio.create_subprocess_exec(
            "docker", "stats", "--no-stream", "--no-trunc", "--format", "{{json .}}", container_id,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError:
        return {"status": "docker_unavailable"}
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout=8)
    except TimeoutError:
        if process.returncode is None:
            process.kill()
        await process.wait()
        return {"status": "observation_timeout"}
    if process.returncode:
        return {"status": "container_unavailable"}
    try:
        sample = json.loads(stdout)
        if sample["ID"] != container_id:
            return {"status": "container_identity_mismatch"}
        memory = sample["MemUsage"].split(" / ", 1)[0]
        match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(B|KiB|MiB|GiB|TiB)", memory)
        if not match:
            return {"status": "observation_error"}
        amount, unit = match.groups()
        unit_size = 1024 ** ("B", "KiB", "MiB", "GiB", "TiB").index(unit)
        return {"status": "observed", "memory_bytes": round(float(amount) * unit_size), "pids": int(sample["PIDs"])}
    except (KeyError, TypeError, ValueError):
        return {"status": "observation_error"}


async def run_script(
    client: httpx.AsyncClient, workload: tuple[str, str, str, bool], *,
    poll_interval: float, observation_timeout: float,
) -> dict:
    name, source, marker, expect_artifact = workload
    start = monotonic()
    row: dict = {"workload": name}

    def elapsed() -> float:
        return round((monotonic() - start) * 1000, 3)

    try:
        async with asyncio.timeout(observation_timeout):
            response = await client.post("/api/v1/sandbox/tasks", json={"request_key": uuid4().hex, "source": source})
            row.update(http_status=response.status_code, submit_ms=elapsed())
            if response.status_code != 202:
                return row | {"outcome": "rejected"}
            task_id = response.json()["task_id"]
            if not isinstance(task_id, str) or str(UUID(task_id)) != task_id:
                raise ValueError("Invalid classroom task ID.")

            row["task_id"] = task_id
            while True:
                response = await client.get(f"/api/v1/sandbox/tasks/{task_id}")
                response.raise_for_status()
                task = response.json()
                if task.get("started_at"):
                    row.setdefault("observed_start_ms", elapsed())
                if task.get("stdout") or task.get("stderr"):
                    row.setdefault("observed_output_ms", elapsed())
                if task.get("cleanup_confirmed"):
                    row.setdefault("observed_cleanup_ms", elapsed())
                status = task["status"]
                if status in TERMINAL:
                    if status == "completed" and (
                        marker not in task.get("stdout", "")
                        or (expect_artifact and not task.get("artifact_ids"))
                        or "observed_start_ms" not in row
                        or "observed_cleanup_ms" not in row
                    ):
                        status = "invalid_result"
                    return row | {
                        "outcome": status, "terminal_ms": elapsed(), "peak_memory_bytes": task.get("peak_memory_bytes"),
                    }
                await asyncio.sleep(poll_interval)
    except TimeoutError:
        return row | {"outcome": "observation_timeout"}
    except (httpx.HTTPError, KeyError, TypeError, ValueError):
        return row | {"outcome": "observation_error"}


async def _open_student(
    stack: AsyncExitStack, base_url: str, credentials: dict, timeout: float,
) -> httpx.AsyncClient:
    client = await stack.enter_async_context(
        httpx.AsyncClient(base_url=base_url, headers={"Origin": base_url}, follow_redirects=False, timeout=min(timeout, 10))
    )
    login = await client.post("/api/v1/auth/login", json=credentials)
    login.raise_for_status()
    session = await client.get("/api/v1/auth/session")
    session.raise_for_status()
    csrf = session.json().get("csrf_token") or login.json().get("csrf_token")
    if not csrf:
        raise LoadTestError("No CSRF token for a test account.")
    client.headers["X-CSRF-Token"] = csrf
    mode = await client.get("/api/v1/sandbox/classroom-mode")
    mode.raise_for_status()
    if not (mode.json().get("enabled") and mode.json().get("accepting_tasks")):
        raise LoadTestError("Classroom Runner is unavailable for a test account.")
    return client


async def run_endurance(clients: list[httpx.AsyncClient], args: argparse.Namespace) -> dict:
    rows = []
    checkpoints = []
    container_samples = []
    passed = True
    concurrency = min(2, len(clients))
    if args.runner_container_id:
        container_samples.append({"attempted": 0, **await sample_runner_container(args.runner_container_id)})
    for count in range(0, args.endurance_tasks, 50):
        checkpoint_rows = []
        checkpoint_size = min(args.endurance_tasks - count, 50)
        for batch in range(0, checkpoint_size, concurrency):
            results = await asyncio.gather(*(
                run_script(
                    client, WORKLOADS[0],
                    poll_interval=args.poll_interval, observation_timeout=args.observation_timeout,
                )
                for client in clients[:min(concurrency, checkpoint_size - batch)]
            ))
            checkpoint_rows.extend(results)
            if any(row["outcome"] != "completed" for row in results):
                passed = False
                break
        rows.extend(checkpoint_rows)
        checkpoints.append({
            "attempted_total": len(rows),
            "cleanup_unconfirmed": sum(
                row.get("http_status") == 202 and "observed_cleanup_ms" not in row for row in checkpoint_rows
            ),
            "summary": summarize(checkpoint_rows),
        })
        if args.runner_container_id:
            container_samples.append({"attempted": len(rows), **await sample_runner_container(args.runner_container_id)})
        if not passed:
            break
    return {
        "requested": args.endurance_tasks, "concurrency": concurrency,
        "passed": passed and all(sample["status"] == "observed" for sample in container_samples),
        "summary": summarize(rows), "checkpoints": checkpoints,
        "runner_container_id": args.runner_container_id,
        "runner_container_samples": container_samples,
    }


async def benchmark(args: argparse.Namespace) -> dict:
    base_url = validate_base_url(args.base_url)
    parsed = urlsplit(base_url)
    if parsed.path or parsed.query or parsed.fragment:
        raise LoadTestError("--base-url must be an origin without a path or query")
    if parsed.scheme != "https" and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise LoadTestError("test credentials require HTTPS unless the target is loopback")
    users = _profile_users(json.loads(args.profile.read_text(encoding="utf-8")))[:args.max_students]
    if len(users) != args.max_students or len({user["username"].casefold() for user in users}) != len(users):
        raise LoadTestError("The selected stage requires distinct provisioned test accounts.")

    mode = getattr(args, "workload", "mixed")
    workloads = {"mixed": WORKLOADS, "light": WORKLOADS[:1], "wait1": (WAIT_ONE,)}[mode]
    clients = []
    stages = []
    endurance = None
    async with AsyncExitStack() as stack:
        control = await stack.enter_async_context(httpx.AsyncClient(base_url=base_url, follow_redirects=False))
        deployment = await _check_target(control)
        for size in STAGES:
            if size > args.max_students:
                break
            try:
                for user in users[len(clients):size]:
                    clients.append(await _open_student(stack, base_url, user, args.observation_timeout))
                    await asyncio.sleep(args.login_spacing)
            except (LoadTestError, httpx.HTTPError, ValueError) as error:
                stages.append({"students": size, "passed": False, "preflight_error": str(error)})
                break
            rows = []
            stop_baseline = asyncio.Event()
            idle_probe = asyncio.create_task(sample_site(control, clients[0], stop_baseline))
            try:
                await asyncio.sleep(args.baseline_seconds)
            finally:
                stop_baseline.set()
                idle_samples = await idle_probe
            stop_load = asyncio.Event()
            load_probe = asyncio.create_task(sample_site(control, clients[0], stop_load))
            wave_metrics = []
            try:
                for wave in range(args.waves):
                    started = perf_counter()
                    results = await asyncio.gather(*(
                        run_script(client, workloads[(index + wave) % len(workloads)],
                                   poll_interval=args.poll_interval, observation_timeout=args.observation_timeout)
                        for index, client in enumerate(clients)
                    ))
                    seconds = perf_counter() - started
                    completed = sum(row["outcome"] == "completed" for row in results)
                    wave_metrics.append({
                        "seconds": seconds, "completed_per_second": completed / seconds if seconds else None, "summary": summarize(results),
                    })
                    rows.extend(row | {"wave": wave + 1} for row in results)
                    if any(row["outcome"] != "completed" for row in results):
                        break
            finally:
                stop_load.set()
                load_samples = await load_probe
            passed = all(row["outcome"] == "completed" for row in rows)
            stages.append({
                "students": size, "passed": passed, "summary": summarize(rows), "waves": wave_metrics,
                "site_baseline": summarize_site(idle_samples), "site_under_load": summarize_site(load_samples),
                "workloads": {
                    name: summarize([row for row in rows if row["workload"] == name])
                    for name, *_ in workloads if any(row["workload"] == name for row in rows)
                },
                "requests": rows,
            })
            if not passed:
                break
        if args.endurance_tasks and all(stage["passed"] for stage in stages):
            endurance = await run_endurance(clients, args)
    return {
        "deployment_environment": deployment["deployment_environment"],
        "poll_interval_ms": args.poll_interval * 1000, "observation_timeout_seconds": args.observation_timeout,
        "baseline_seconds": args.baseline_seconds,
        "requested_max_students": args.max_students, "waves_per_stage": args.waves,
        "stages": stages, "endurance": endurance,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--profile", type=Path, required=True)
    parser.add_argument("--workload", choices=("mixed", "light", "wait1"), default="mixed")
    parser.add_argument("--max-students", type=int, choices=STAGES, default=2)
    parser.add_argument("--waves", type=int, choices=range(1, 21), default=2)
    parser.add_argument("--poll-interval", type=float, default=0.4)
    parser.add_argument("--observation-timeout", type=float, default=120)
    parser.add_argument("--login-spacing", type=float, default=1)
    parser.add_argument("--baseline-seconds", type=int, choices=range(1, 61), default=5, metavar="1-60")
    parser.add_argument("--endurance-tasks", type=int, default=0, metavar="0-1000")
    parser.add_argument("--runner-container-id", help="Full Runner container ID for local test-node Docker sampling")
    args = parser.parse_args()
    if not (0.25 <= args.poll_interval <= 5 and 5 <= args.observation_timeout <= 300 and 0.5 <= args.login_spacing <= 30):
        parser.error("invalid polling interval, observation timeout or login spacing")
    if not 0 <= args.endurance_tasks <= 1000:
        parser.error("--endurance-tasks must be between 0 and 1000")
    if args.runner_container_id and (not args.endurance_tasks or not re.fullmatch(r"[0-9a-f]{64}", args.runner_container_id)):
        parser.error("--runner-container-id requires endurance mode and a full lowercase Docker ID")
    try:
        report = asyncio.run(benchmark(args))
    except (LoadTestError, OSError, ValueError, httpx.HTTPError) as error:
        parser.exit(2, f"{error}\n")
    print(json.dumps(report, indent=2))
    endurance = report["endurance"]
    return 0 if all(stage["passed"] for stage in report["stages"]) and (endurance is None or endurance["passed"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
