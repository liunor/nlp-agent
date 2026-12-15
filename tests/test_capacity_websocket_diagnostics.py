"""Do not hide ticket transport failures or leak connections before ready."""
import asyncio
import time
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from tests.load import t07_classroom_load as load


@pytest.mark.parametrize("phase", ["ticket", "upgrade", "ready", "cancel", "success"])
def test_setup_reports_actual_stage_and_closes_only_failed_owned_socket(monkeypatch, phase):
    response = httpx.Response(200, json={"ticket": "private-ticket"})
    client = AsyncMock()
    client.post.return_value = response
    client.cookies = Mock()
    client.cookies.get.return_value = "private-cookie"
    socket = AsyncMock()
    socket.recv.return_value = '{"type":"connection.ready"}'
    upgrade = AsyncMock(return_value=socket)
    monkeypatch.setattr(load, "connect", upgrade)
    if phase == "ticket":
        client.post.side_effect = httpx.RemoteProtocolError("private-server-message")
    elif phase == "upgrade":
        upgrade.side_effect = OSError("private-server-message")
    elif phase == "ready":
        socket.recv.side_effect = TimeoutError("private-server-message")
    elif phase == "cancel":
        socket.recv.side_effect = asyncio.CancelledError()
    user = {"username": "fixture", "client": client, "csrf": "private-csrf"}
    call = load._open_websocket(user, base_url="http://127.0.0.1:1", origin="http://127.0.0.1:1")
    if phase == "cancel":
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(call)
    else:
        result, metrics = asyncio.run(call)
        if phase == "success":
            assert result is socket and metrics["status"] == "ready"
        else:
            assert result is None and metrics["status"] == "error"
            assert metrics["stage"] == {"ticket": "ticket_request", "upgrade": "websocket_upgrade", "ready": "connection_ready"}[phase]
            assert "private-" not in str(metrics)
    assert client.post.await_count == 1  # No automatic retry conceals the failure.
    assert socket.close.await_count == int(phase in {"ready", "cancel"})


def test_ticket_trace_retains_no_http_headers_or_exception_details(monkeypatch):
    client = AsyncMock()
    async def fail_ticket(*args, **kwargs):
        observe = kwargs["extensions"]["trace"]
        await observe("http11.receive_response_headers.failed", {"exception": "private-server-message"})
        await observe("private-event", {"Cookie": "private-cookie"})
        raise httpx.RemoteProtocolError("private-exception")
    client.post.side_effect = fail_ticket
    upgrade = AsyncMock()
    monkeypatch.setattr(load, "connect", upgrade)
    result, metrics = asyncio.run(load._open_websocket(
        {"username": "fixture", "client": client, "csrf": "private-csrf",
         "last_http_completed_at": time.monotonic() - 5.1},
        base_url="http://127.0.0.1:1", origin="http://127.0.0.1:1"))
    assert result is None and metrics["stage"] == "ticket_request"
    assert metrics["ticket_trace"] == ["http11.receive_response_headers.failed"]
    assert metrics["ticket_connection_reused"] and metrics["idle_before_ticket_ms"] >= 5100
    assert "private-" not in str(metrics)
    upgrade.assert_not_awaited()


@pytest.mark.asyncio
async def test_idle_login_connection_is_retired_before_ticket_without_retry(monkeypatch):
    """The login ramp must not race Uvicorn's five-second idle disconnect."""
    requests = []
    writers = set()
    handlers = set()

    async def serve(reader, writer):
        handler = asyncio.current_task()
        handlers.add(handler)
        writers.add(writer)
        try:
            while True:
                header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
                lines = header.decode("ascii").split("\r\n")
                path = lines[0].split()[1]
                fields = dict(line.lower().split(":", 1) for line in lines[1:] if line)
                await reader.readexactly(int(fields.get("content-length", "0")))
                requests.append((path, writer.get_extra_info("peername")))
                payload = {
                    "/api/v1/auth/login": '{"csrf_token":"fixture-csrf","workspace_ids":["workspace"]}',
                    "/api/v1/auth/session": '{"csrf_token":"fixture-csrf","workspace_ids":["workspace"],"user_id":"user"}',
                    "/api/v1/sessions": '{"session_id":"conversation"}',
                    "/api/v1/auth/ws-ticket": '{"ticket":"fixture-ticket"}',
                }[path].encode()
                status = "201 Created" if path == "/api/v1/sessions" else "200 OK"
                writer.write(
                    f"HTTP/1.1 {status}\r\nContent-Type: application/json\r\n"
                    f"Content-Length: {len(payload)}\r\nSet-Cookie: nlp_session=fixture; Path=/\r\n\r\n".encode()
                    + payload
                )
                await writer.drain()
        except (asyncio.IncompleteReadError, TimeoutError, ConnectionError):
            pass
        finally:
            writers.discard(writer)
            writer.close()
            try:
                await writer.wait_closed()
            except ConnectionError:
                pass
            handlers.discard(handler)

    socket = AsyncMock()
    socket.recv.return_value = '{"type":"connection.ready"}'
    monkeypatch.setattr(load, "connect", AsyncMock(return_value=socket))
    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    origin = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    user = None
    try:
        user = await load._login_user(
            origin, origin, {"username": "fixture", "password": "fixture"}, 0, 0, time.monotonic()
        )
        assert user["client"] is not None
        # Keep reuse within a burst, but retire before the server's five-second edge.
        assert len({peer for _, peer in requests}) == 1
        await asyncio.sleep(2.5)
        result, metrics = await load._open_websocket(user, base_url=origin, origin=origin)
        assert result is socket and metrics["status"] == "ready"
        assert [path for path, _ in requests].count("/api/v1/auth/ws-ticket") == 1
        assert requests[-1][1] != requests[0][1], "ticket reused an aging login connection"
        assert user["client"].cookies.get("nlp_session") == "fixture"
    finally:
        if user and user["client"]:
            await user["client"].aclose()
        server.close()
        await server.wait_closed()
        for writer in tuple(writers):
            writer.close()
        await asyncio.wait_for(asyncio.gather(*handlers), 2)
