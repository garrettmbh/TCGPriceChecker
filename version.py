# version: 2026-12-13 | f61c22e6
"""
version.py

What this deployment is running: the VERSION file, the git commit, and the
"version: DATE | HASH" header of every source file (see stamp.py). Shown in the
page footer and at /version.

The commit comes from the GIT_COMMIT environment variable (set it at build time
on Northflank, see README), falling back to `git rev-parse` for local runs.
"""
import os
import re
import subprocess

HERE = os.path.dirname(os.path.abspath(__file__))
_SKIP = {".git", "venv", ".venv", "env", "__pycache__", "node_modules"}
_STAMP = re.compile(r"version: (\d{4}-\d{2}-\d{2}) \| ([0-9a-f]{8})")
_info = None


def _read_version():
    try:
        with open(os.path.join(HERE, "VERSION"), encoding="utf-8") as f:
            return f.read().strip() or "unknown"
    except OSError:
        return "unknown"


def _git_commit():
    env = (os.environ.get("GIT_COMMIT") or os.environ.get("NF_DEPLOYMENT_SHA") or "").strip()
    if env:
        return env[:7]
    try:
        out = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=HERE,
                             capture_output=True, text=True, timeout=3)
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip()
    except Exception:
        pass
    return "unknown"


def info():
    """{"version": "2026.12.11-1", "commit": "a1b2c3d"}; computed once per process."""
    global _info
    if _info is None:
        _info = {"version": _read_version(), "commit": _git_commit()}
    return dict(_info)


def file_stamps():
    """{relative path: {"date", "hash"}} read from each file's header line."""
    out = {}
    for dirpath, dirnames, filenames in os.walk(HERE):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP)
        for name in sorted(filenames):
            path = os.path.join(dirpath, name)
            try:
                with open(path, encoding="utf-8") as f:
                    head = [f.readline() for _ in range(2)]
            except (OSError, UnicodeDecodeError):
                continue
            m = next((_STAMP.search(line) for line in head if _STAMP.search(line)), None)
            if m:
                out[os.path.relpath(path, HERE).replace(os.sep, "/")] = {"date": m.group(1), "hash": m.group(2)}
    return out
