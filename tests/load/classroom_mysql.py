"""Create a disposable MySQL container, migrate it, test concurrency and remove it."""

import asyncio
import os
from pathlib import Path
import secrets
import subprocess
import sys
import time
from uuid import uuid4

from sqlalchemy.ext.asyncio import create_async_engine


IMAGE = "mysql:8.4@sha256:32e5836cf9530d670b55a27114f647c7d6bca27efacb87b47f83b41e7362c378"


def docker(*args, env=None):
    return subprocess.check_output(["docker", *args], text=True, env=env).strip()


async def ready(url):
    engine = create_async_engine(url)
    try:
        async with engine.connect():
            return True
    except Exception:
        return False
    finally:
        await engine.dispose()


def main():
    sys.stdout.reconfigure(errors="backslashreplace")
    password = secrets.token_hex(32)
    database = "classroom_test_" + uuid4().hex[:16]
    env = dict(os.environ, MYSQL_ROOT_PASSWORD=password)
    container = docker(
        "run", "--rm", "-d", "--memory", "1g", "--cpus", "2", "--pids-limit", "256",
        "--tmpfs", "/var/lib/mysql:rw,nosuid,nodev,noexec,size=512m",
        "-e", "MYSQL_ROOT_PASSWORD", "-e", "MYSQL_ROOT_HOST=%", "-e", f"MYSQL_DATABASE={database}",
        "-p", "127.0.0.1::3306", IMAGE, env=env,
    )
    try:
        port = int(docker("port", container, "3306/tcp").rsplit(":", 1)[1])
        url = f"mysql+aiomysql://root:{password}@127.0.0.1:{port}/{database}"
        deadline = time.monotonic() + 120
        while not asyncio.run(ready(url)):
            if time.monotonic() > deadline:
                raise RuntimeError("Disposable MySQL did not become ready")
            time.sleep(1)
        env.update(NLP_AGENT_DATABASE_URL=url, NOVA_CLASSROOM_TEST_MYSQL_URL=url, PYTHONIOENCODING="utf-8")
        tests = ["tests/test_mysql_foundation.py", "tests/test_sandbox_classroom_mysql.py"]
        if "--full" in sys.argv:
            tests = ["tests"]
        for args in (
            ["-m", "alembic", "upgrade", "head"],
            ["-m", "pytest", "-q", "-p", "no:cacheprovider", "--tb=short",
             *tests],
        ):
            result = subprocess.run(
                [sys.executable, "-B", *args], env=env, capture_output=True, text=True,
                encoding="utf-8", errors="replace",
            )
            output = result.stdout + result.stderr
            output = output.replace(password, "[redacted]")
            if "--full" in sys.argv and "pytest" in args:
                report = Path(".artifacts/classroom-mysql-full.log")
                report.parent.mkdir(exist_ok=True)
                report.write_text(output, encoding="utf-8")
                print(output[-12000:], flush=True)
            else:
                print(output, flush=True)
            if result.returncode:
                raise RuntimeError("Disposable MySQL verification failed")
        print("Fresh migration, table comments and concurrent classroom tests passed")
    finally:
        docker("rm", "-f", container)


if __name__ == "__main__":
    main()
