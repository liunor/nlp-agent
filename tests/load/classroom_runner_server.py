import json
import ssl
import time
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import httpx

from server.sandbox.runner_contracts import RunnerEvent, RunnerFile, RunnerResult
from tests.load.fake_classroom_runner import FakeClassroomRunner


def serve():

    runner = FakeClassroomRunner(
        Path("token").read_text(), runner_id="local-sim", runner_epoch="demo-1"
    )
    deadlines = {}
    for name, source, marker, artifact in json.loads(
        Path("workloads.json").read_text()
    ) + [
        ("demo", "print(42)", "42", False),
        ("cancel", "print('wait')", "waiting", False),
    ]:
        content = b"simulated classroom result"
        files = (
            (RunnerFile("simulation.txt", sha256(content).hexdigest(), content),)
            if artifact
            else ()
        )
        runner.scenarios[source] = (
            (
                RunnerEvent(1, "started"),
                RunnerEvent(2, "stdout", (marker + "\n").encode()),
            ),
            RunnerResult(2, 0, "exited", files),
        )

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 2_000_000:
                    return self.send_error(413)
                data = self.rfile.read(length)
                request = httpx.Request(
                    "POST",
                    "https://localhost" + self.path,
                    content=data,
                    headers={"Authorization": self.headers.get("Authorization", "")},
                )
                payload = json.loads(data)
                attempt = payload.get("attempt_id")
                runner.finished = time.monotonic() >= deadlines.get(
                    attempt, float("inf")
                )
                response = runner.handle(request)
                if self.path == "/v1/runner/start" and response.status_code == 204:
                    delay = 30 if payload["source"] == "print('wait')" else 0.7
                    deadlines.setdefault(attempt, time.monotonic() + delay)
            except (KeyError, TypeError, ValueError, AttributeError):
                return self.send_error(400)
            self.send_response(response.status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response.content)))
            self.end_headers()
            self.wfile.write(response.content)

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain("cert.pem", "key.pem")
    server = HTTPServer(("0.0.0.0", 8443), Handler)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    server.serve_forever()


if __name__ == "__main__":
    serve()
