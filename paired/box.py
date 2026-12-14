"""Windows entry point for isolated untrusted solver runs. No native fallback."""
from __future__ import annotations

import json
import math
from pathlib import Path
import subprocess

LIB = "/home/gjd/aao-paired-lib"
LIMIT = 4 * 1024 * 1024


def evaluate(task, source, cases, seed):
    """Return unscored per-case records. Parent must verify all certificates."""
    if task not in ("tsp", "cvrp"):
        raise ValueError("unknown task")
    cases = list(cases)
    if not cases:
        return []
    budgets = [float(c[3]) for c in cases]
    if any(not math.isfinite(b) or b <= 0 for b in budgets):
        raise ValueError("bad deadline")

    def failed(why):
        return [dict(solution=None, elapsed=b + 1., error=why) for b in budgets]

    if not isinstance(source, str) or len(source) > 128000:
        return failed("bad source size")
    driver = Path(__file__).with_name("inside.py").read_text(encoding="utf8")
    request = dict(task=task, source=source, cases=cases, seed=int(seed))
    # Only the fixed launcher is on the command line. The candidate is a JSON
    # field consumed after the sandbox has started. Limit *all* output in Linux.
    payload = (json.dumps(driver) + "\n" + json.dumps(request, allow_nan=False) + "\n").encode()
    timeout = 55 + math.ceil(sum(budgets) + len(cases))
    cmd = [
        "wsl.exe", "-d", "Ubuntu", "--exec", "/usr/bin/env", "-i",
        "/bin/sh", "-c", '"$@" 2>&1 | /usr/bin/head -c 4194304', "runner",
        "/usr/bin/timeout", "-k", "2", str(timeout), "/usr/bin/bwrap",
        "--unshare-all", "--unshare-user", "--unshare-net", "--disable-userns",
        "--new-session", "--die-with-parent", "--clearenv", "--cap-drop", "ALL",
        "--ro-bind", "/usr", "/usr", "--ro-bind", LIB, "/deps",
        "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
        "--symlink", "usr/bin", "/bin", "--dev", "/dev", "--proc", "/proc",
        "--size", "33554432", "--tmpfs", "/tmp", "--chdir", "/tmp",
        "--setenv", "HOME", "/tmp", "--setenv", "PATH", "/usr/bin",
        "--setenv", "PYTHONPATH", "/deps", "--setenv", "PYTHONHASHSEED", "0",
        "--setenv", "OPENBLAS_NUM_THREADS", "1", "--setenv", "OMP_NUM_THREADS", "1",
        "--setenv", "NUMBA_NUM_THREADS", "1", "--setenv", "MKL_NUM_THREADS", "1",
        "--", "/usr/bin/prlimit", "--core=0", "--as=3221225472", "--nproc=256",
        "--nofile=64", "--fsize=1048576", "--cpu=" + str(timeout),
        "--", "/usr/bin/python3", "-B", "-s", "-c", "import json;exec(json.loads(input()))"
    ]
    try:
        result = subprocess.run(cmd, input=payload, capture_output=True, timeout=timeout+15)
    except subprocess.TimeoutExpired:
        return failed("sandbox watchdog expired")
    if result.returncode or len(result.stdout) >= LIMIT:
        return failed("sandbox failed or exceeded output limit")
    try:
        output = json.loads(result.stdout)
        if type(output) is not list or len(output) != len(cases):
            raise ValueError
        for row in output:
            if type(row) is not dict or not set(row) <= {"elapsed", "solution", "error"}:
                raise ValueError
            if type(row["elapsed"]) not in (int, float) or not math.isfinite(row["elapsed"]) or row["elapsed"] < 0:
                raise ValueError
            if "solution" not in row or not isinstance(row.get("error", ""), str):
                raise ValueError
    except (KeyError, ValueError, TypeError, OverflowError, RecursionError):
        return failed("sandbox did not return a complete JSON result")
    return output
