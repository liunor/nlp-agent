"""Measure submission, observed start/output, completion and release on a staging deployment."""

import argparse
import asyncio
from collections import Counter
from contextlib import AsyncExitStack
import json
import math
from pathlib import Path
import re
from time import monotonic
from uuid import uuid4

import httpx

from t07_classroom_load import _check_target, _profile_users


def percentiles(values):
    values = sorted(values)
    return {"count": len(values), **{
        f"p{percent}": values[math.ceil(len(values) * percent / 100) - 1]
        for percent in (50, 95) if values}}


async def docker_inventory(namespace):
    if namespace is None:
        return None
    process = await asyncio.create_subprocess_exec(
        "docker", "ps", "--all", "--no-trunc", "--format", "{{.ID}} {{.Status}}",
        "--filter", f"label=nova.sandbox.namespace={namespace}",
        "--filter", "label=nova.sandbox.managed",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout=5)
    except TimeoutError:
        process.kill()
        await process.wait()
        raise
    if process.returncode:
        raise RuntimeError("Cannot read sandbox inventory from the selected Docker context")
    return dict(line.split(" ", 1) for line in stdout.decode().splitlines())


async def sample_site(page_client, session_client, stop):
    samples = []
    for _ in range(360):
        for client, path in ((page_client, "/"), (session_client, "/api/v1/sessions")):
            start = monotonic()
            try:
                code = (await client.get(path, timeout=5)).status_code
            except httpx.HTTPError:
                code = None
            samples.append({"path": path, "status": code, "ms": round((monotonic() - start) * 1000, 1)})
        try:
            await asyncio.wait_for(stop.wait(), timeout=1)
            break
        except TimeoutError:
            continue
    return samples


def site_summary(samples):
    return {path: {"ms": percentiles(row["ms"] for row in samples if row["path"] == path and row["status"] == 200),
                   "errors": sum(row["path"] == path and row["status"] != 200 for row in samples)}
            for path in ("/", "/api/v1/sessions")}


async def run_script(client, source):
    started = monotonic()
    elapsed = lambda: round((monotonic() - started) * 1000, 1)
    response = await client.post("/api/v1/sandbox/tasks", json={"request_key": uuid4().hex, "source": source})
    row = {"http_status": response.status_code, "submit_ms": elapsed()}
    if response.status_code != 202:
        return row
    task_id = response.json()["task_id"]
    cursor = None
    while monotonic() - started < 360:
        response = await client.get(f"/api/v1/sandbox/tasks/{task_id}", params={"after_event_id": cursor} if cursor else {})
        response.raise_for_status()
        view = response.json()
        for event in view["events"]:
            cursor = event["event_id"]
            if event["type"] == "execution.started":
                row.setdefault("observed_start_ms", elapsed())
            if event["type"] == "execution.output":
                row.setdefault("observed_output_ms", elapsed())
        if view["status"] in {"completed", "failed", "expired", "cancelled", "timed_out"}:
            row.setdefault("terminal_ms", elapsed())
            row.update(status=view["status"], peak_memory_bytes=view.get("peak_memory_bytes"))
            if not view["cleanup_pending"]:
                row["released_ms"] = elapsed()
                return row
        await asyncio.sleep(0.25)
    return row | {"status": "observation_timeout"}


async def benchmark(args):
    users = _profile_users(json.loads(args.profile.read_text(encoding="utf-8")))[:args.users]
    if not 1 <= len(users) == args.users <= 40:
        raise ValueError("The profile must provide the requested 1–40 distinct test accounts")
    if len({user["username"] for user in users}) != len(users):
        raise ValueError("Each student needs a distinct account")
    scripts = [path.read_text(encoding="utf-8") for path in args.script] or ["print('ready', flush=True)"]
    rows = []
    async with AsyncExitStack() as stack:
        control = await stack.enter_async_context(httpx.AsyncClient(base_url=args.base_url))
        await _check_target(control)
        clients = []
        for user in users:
            client = await stack.enter_async_context(httpx.AsyncClient(base_url=args.base_url, headers={"Origin": args.base_url}))
            login = await client.post("/api/v1/auth/login", json=user)
            login.raise_for_status()
            session = await client.get("/api/v1/auth/session")
            session.raise_for_status()
            client.headers["X-CSRF-Token"] = session.json().get("csrf_token") or login.json()["csrf_token"]
            clients.append(client)
        before = await docker_inventory(args.docker_namespace)
        modes = await asyncio.gather(*(client.get("/api/v1/sandbox/classroom-mode") for client in clients))
        if not all(response.is_success and response.json()["enabled"] for response in modes):
            raise RuntimeError("Classroom mode must be enabled for all test accounts")
        stop = asyncio.Event()
        baseline = asyncio.create_task(sample_site(control, clients[0], stop))
        await asyncio.sleep(args.baseline_seconds)
        stop.set()
        baseline_samples = await baseline
        after_browse = await docker_inventory(args.docker_namespace)
        stop = asyncio.Event()
        sampler = asyncio.create_task(sample_site(control, clients[0], stop))
        try:
            for wave in range(args.waves):
                results = await asyncio.gather(*(run_script(client, scripts[i % len(scripts)])
                                                 for i, client in enumerate(clients)), return_exceptions=True)
                rows.extend(({"error": type(item).__name__} if isinstance(item, Exception) else item)
                            | {"wave": wave + 1} for item in results)
        finally:
            stop.set()
            load_samples = await sampler
        after_load = await docker_inventory(args.docker_namespace)
    summary = {}
    for metric in ("submit_ms", "observed_start_ms", "observed_output_ms", "terminal_ms", "released_ms", "peak_memory_bytes"):
        summary[metric] = percentiles(row[metric] for row in rows if row.get(metric) is not None)
    return {"users": len(users), "waves": args.waves, "metrics": summary,
            "outcomes": dict(Counter(row.get("status", str(row.get("http_status", "error"))) for row in rows)),
            "cleanup_unconfirmed": sum(row.get("http_status") == 202 and "released_ms" not in row for row in rows),
            "browse_mode_requests": len(modes),
            "docker_inventory": None if before is None else {
                "before": len(before), "after_browse": len(after_browse), "after_load": len(after_load),
                "new_after_browse": len(after_browse.keys() - before.keys()),
            },
            "site_baseline": site_summary(baseline_samples), "site_under_load": site_summary(load_samples),
            "requests": rows}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--profile", type=Path, required=True)
    parser.add_argument("--users", type=int, choices=range(1, 41), default=40)
    parser.add_argument("--waves", type=int, choices=range(1, 21), default=2)
    parser.add_argument("--script", type=Path, action="append", default=[])
    parser.add_argument("--baseline-seconds", type=int, choices=range(1, 61), default=10)
    parser.add_argument("--docker-namespace", help="Use only when Docker points to the same test deployment")
    args = parser.parse_args()
    if args.docker_namespace and not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,62}", args.docker_namespace):
        parser.error("invalid Docker namespace")
    print(json.dumps(asyncio.run(benchmark(args)), indent=2))
