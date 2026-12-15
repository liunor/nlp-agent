"""Verify the packaged adapter without launching a student task or opening a port."""

from hashlib import sha256
from pathlib import Path
import subprocess
import sys

from server.sandbox.runner_nsjail import _config


def main():
    base = Path(__file__).resolve().parent
    root = base / "rootfs"
    binary = base / "nsjail"
    policy = base / "python.policy"
    if "--config-only" in sys.argv:
        print(_config(root, policy, Path("/run/fixture"), 12001))
        return
    for name in ("usr/bin/python3", "workspace/main.py", "workspace/inputs", "workspace/artifacts", "tmp", "dev/shm"):
        if not (root / name).exists():
            raise RuntimeError(f"Missing runtime path: {name}")
    for name in ("server", "nsjail", "python.policy", "proc", "sys", "etc", "run"):
        if (root / name).exists():
            raise RuntimeError(f"Unexpected runtime path: {name}")
    probe = subprocess.run([str(binary), "--help"], capture_output=True, timeout=5)
    if b"--config" not in probe.stdout + probe.stderr:
        raise RuntimeError("NsJail configuration interface unavailable")
    for path in (binary, policy, root / "usr/bin/python3"):
        print(path.name, sha256(path.read_bytes()).hexdigest())
    print("Packaging checks only. No execution service is enabled.")


if __name__ == "__main__":
    main()
