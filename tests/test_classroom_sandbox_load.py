from argparse import Namespace
import asyncio
import json
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from tests.load import classroom_sandbox as load


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_at_eight,mode", [(False, "mixed"), (True, "mixed"), (False, "light"), (False, "wait1")])
async def test_staged_classroom_benchmark(monkeypatch, fail_at_eight, mode):
    logged_in = 0
    posted = []
    site_windows = []
    workloads = {source: (name, marker, artifact) for name, source, marker, artifact in (*load.WORKLOADS, load.WAIT_ONE)}

    async def check_target(_client):
        return {"deployment_environment": "test"}

    async def sample_site(_page, _authenticated, stop):
        site_windows.append(len(posted))
        await stop.wait()
        return [{"path": "/", "status": 200, "ms": 12}]

    async def open_student(stack, base_url, credentials, _timeout):
        nonlocal logged_in
        logged_in += 1
        student_index = logged_in
        tasks = {}

        def handler(request):
            if request.method == "POST":
                workload = workloads[json.loads(request.content)["source"]]
                posted.append((student_index, workload[0]))
                if fail_at_eight and student_index == 8:
                    return httpx.Response(429)
                task_id = str(uuid4())
                tasks[task_id] = workload
                return httpx.Response(202, json={"task_id": task_id})
            _, marker, artifact = tasks[request.url.path.rsplit("/", 1)[-1]]
            return httpx.Response(200, json={
                "status": "completed", "stdout": marker, "started_at": "2026-12-11T00:00:00Z",
                "cleanup_confirmed": True, "peak_memory_bytes": 1024,
                "artifact_ids": ["plot"] if artifact else [],
            })

        return await stack.enter_async_context(httpx.AsyncClient(
            base_url=base_url, transport=httpx.MockTransport(handler)
        ))

    monkeypatch.setenv("T07_TEST_PASSWORD", "synthetic-test-password")
    monkeypatch.setattr(load, "_check_target", check_target)
    monkeypatch.setattr(load, "_open_student", open_student)
    monkeypatch.setattr(load, "sample_site", sample_site)
    report = await load.benchmark(Namespace(
        base_url="https://classroom-test.example", profile=Path("tests/load/profiles/t07-50-users.json"),
        max_students=40 if mode == "mixed" else 50, workload=mode, waves=2, login_spacing=0, observation_timeout=5, poll_interval=0.4, baseline_seconds=0,
        endurance_tasks=0, runner_container_id=None,
    ))
    stages = report["stages"]
    if mode != "mixed":
        assert [stage["students"] for stage in stages] == [2, 8, 40, 50]
        assert all(stage["passed"] for stage in stages)
        assert {name for _, name in posted} == {mode}
        assert len(stages[-1]["requests"]) == 100
        return
    assert [stage["students"] for stage in stages] == ([2, 8] if fail_at_eight else [2, 8, 40])
    assert {name for _, name in posted[:4]} == {"light", "plot", "model"}
    assert site_windows == ([0, 0, 4, 4] if fail_at_eight else [0, 0, 4, 4, 20, 20])
    assert stages[-1]["site_baseline"]["/"]["error_rate"] == 0
    assert stages[-1]["site_under_load"]["/"]["latency_ms"]["p95"] == 12
    if fail_at_eight:
        assert stages[-1]["summary"]["rejection_rate"] == 0.125
        assert not stages[-1]["passed"]
        assert len(posted) == 12
        assert logged_in == 8
    else:
        assert all(stage["passed"] for stage in stages)
        assert len(posted) == 100
        assert logged_in == 40
        assert len(stages[-1]["waves"]) == 2
        assert stages[-1]["waves"][0]["completed_per_second"] > 0
        assert all(row["task_id"] for row in stages[-1]["requests"])
        assert stages[-1]["summary"]["metrics"]["peak_memory_bytes"] == {"samples": 80, "p50": 1024, "p95": 1024}


@pytest.mark.asyncio
async def test_site_probes_report_http_and_transport_errors_separately():
    async def healthy(_request):
        return httpx.Response(200)

    async def unavailable(_request):
        return httpx.Response(503)

    async def disconnected(request):
        raise httpx.ReadTimeout("test timeout", request=request)

    stop = asyncio.Event()
    stop.set()
    async with (
        httpx.AsyncClient(base_url="https://test.example", transport=httpx.MockTransport(healthy)) as page,
        httpx.AsyncClient(base_url="https://test.example", transport=httpx.MockTransport(unavailable)) as sessions,
        httpx.AsyncClient(base_url="https://test.example", transport=httpx.MockTransport(disconnected)) as failed,
    ):
        rows = await load.sample_site(page, sessions, stop)
        rows.extend(await load.sample_site(page, failed, stop))
    summary = load.summarize_site(rows)
    assert summary["/"]["latency_ms"]["samples"] == 2
    assert summary["/api/v1/sessions"] == {
        "requests": 2, "http_statuses": {"503": 1}, "transport_errors": {"ReadTimeout": 1},
        "error_rate": 1.0, "latency_ms": {"samples": 0, "p50": None, "p95": None},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_at", [None, 55])
async def test_endurance_checks_cleanup_and_records_container_trend(monkeypatch, fail_at):
    attempts = 0
    container_id = "a" * 64

    async def run_script(_client, workload, **_options):
        nonlocal attempts
        assert workload[0] == "light"
        attempts += 1
        if attempts == fail_at:
            return {"outcome": "observation_timeout", "http_status": 202}
        return {"outcome": "completed", "http_status": 202, "observed_cleanup_ms": 10, "peak_memory_bytes": 1024}

    async def sample_container(identifier):
        assert identifier == container_id
        return {"status": "observed", "memory_bytes": 1024 + attempts, "pids": 3}

    monkeypatch.setattr(load, "run_script", run_script)
    monkeypatch.setattr(load, "sample_runner_container", sample_container)
    report = await load.run_endurance([object(), object()], Namespace(
        endurance_tasks=1000, runner_container_id=container_id, poll_interval=0.4, observation_timeout=10,
    ))
    final_count = 56 if fail_at else 1000
    assert report["passed"] is (fail_at is None)
    assert report["summary"]["attempted"] == final_count
    assert report["checkpoints"][0]["attempted_total"] == 50
    assert report["checkpoints"][-1]["cleanup_unconfirmed"] == int(fail_at is not None)
    assert [sample["attempted"] for sample in report["runner_container_samples"][:2]] == [0, 50]
    assert report["runner_container_samples"][-1]["memory_bytes"] == 1024 + final_count
