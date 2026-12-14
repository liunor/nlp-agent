"""Build the standard-library-only classroom filesystem inside the Docker build."""

from pathlib import Path
import shutil
import subprocess
import sys
import sysconfig


def main():
    root = Path("/rootfs")
    root.mkdir()
    for name in ("usr/bin", "workspace/inputs", "workspace/artifacts", "tmp", "dev/shm"):
        (root / name).mkdir(parents=True)
    (root / "workspace/main.py").touch()
    python = Path(sys.executable).resolve()
    shutil.copy2(python, root / "usr/bin/python3")
    stdlib = Path(sysconfig.get_path("stdlib"))
    target = root / "usr/lib" / stdlib.name
    shutil.copytree(
        stdlib, target,
        ignore=shutil.ignore_patterns(
            "site-packages", "__pycache__", "ensurepip", "idlelib", "tkinter", "_tkinter*.so",
            "test", "_test*.so", "_ctypes*.so", "_curses*.so", "_dbm*.so", "_gdbm*.so", "readline*.so",
        ),
    )
    # Include the dynamic loader as well as the shared libraries of extension modules.
    dependencies = set()
    for binary in [python, *target.rglob("*.so")]:
        output = subprocess.check_output(["ldd", str(binary)], text=True)
        for line in output.splitlines():
            if "not found" in line:
                raise RuntimeError(line)
            for field in line.split():
                if field.startswith("/"):
                    dependencies.add(Path(field))
    for library in dependencies:
        destination = root / library.relative_to("/")
        if library.name.startswith("libpython"):
            destination = root / "usr/lib" / library.name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(library, destination)
    if any(path.is_symlink() for path in root.rglob("*")):
        raise RuntimeError("Unexpected symlink in classroom filesystem")


if __name__ == "__main__":
    main()
