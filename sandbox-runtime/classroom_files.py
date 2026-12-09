"""Transfer bounded files inside the disposable classroom container."""

import base64
import json
import mimetypes
import os
from pathlib import Path
import stat
import sys

MAX_FILES = 16
MAX_BYTES = 1024 * 1024


def prepare(files):
    inputs = Path("/workspace/inputs")
    inputs.mkdir(mode=0o700)
    Path("/workspace/artifacts").mkdir(mode=0o700)
    total = 0
    for item in files:
        name = item["name"]
        if not name or name in {".", ".."} or "/" in name or "\\" in name:
            raise ValueError("Invalid classroom input name")
        data = base64.b64decode(item["data"], validate=True)
        total += len(data)
        if len(files) > MAX_FILES or total > MAX_BYTES:
            raise ValueError("Classroom input limit exceeded")
        with (inputs / name).open("xb") as file:
            file.write(data)


def collect():
    items = []
    remaining = MAX_BYTES
    flags = os.O_NOFOLLOW | os.O_RDONLY
    root = os.open("/workspace/artifacts", flags | os.O_DIRECTORY)
    try:
        # Traverse by directory descriptor. A background process cannot swap
        # a checked parent for a symlink between validation and opening.
        for parent, _, names, directory in os.fwalk(".", dir_fd=root, follow_symlinks=False):
            for name in names:
                if not stat.S_ISREG(os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode):
                    continue
                descriptor = os.open(name, flags | os.O_NONBLOCK, dir_fd=directory)
                with os.fdopen(descriptor, "rb") as file:
                    if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                        continue
                    data = file.read(remaining + 1)
                if len(data) > remaining or len(items) >= MAX_FILES:
                    raise ValueError("Classroom artifact limit exceeded")
                remaining -= len(data)
                relative = str(Path(parent) / name)
                items.append({"name": relative, "mime_type": mimetypes.guess_type(name)[0] or "application/octet-stream",
                              "content_b64": base64.b64encode(data).decode("ascii")})
    finally:
        os.close(root)
    return items


if __name__ == "__main__":
    if sys.argv[1] == "prepare":
        prepare(json.load(sys.stdin))
    elif sys.argv[1] == "collect":
        json.dump(collect(), sys.stdout)
    elif sys.argv[1] == "run":
        # Signal interpreter readiness before the Manager sends untrusted input.
        print("nova-classroom-ready", flush=True)
        source = sys.stdin.buffer.read().decode("utf-8")
        script = Path("/workspace/main.py")
        script.write_text(source, encoding="utf-8")
        sys.argv[:] = [str(script)]
        sys.path.insert(0, str(script.parent))
        namespace = {"__name__": "__main__", "__file__": str(script), "__package__": None}
        exec(compile(source, str(script), "exec"), namespace)
