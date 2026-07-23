"""Go sidecar bridge — spawns tfa-core once, communicates via JSON-RPC over stdin/stdout.

The Go binary maintains a client-go connection pool and Aho-Corasick
automaton across all calls within a session. Python sends one JSON
request per line, reads one JSON response per line.

Falls back gracefully if the Go binary is not available — callers
should check `is_available()` and use the pure-Python fallback.
"""

from __future__ import annotations

import atexit
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

_BINARY_NAMES = ["tfa-core", "tfa-core.exe"]
_process: subprocess.Popen[str] | None = None
_request_id = 0


def _find_binary() -> str | None:
    for name in _BINARY_NAMES:
        # Check in project bin/ first
        project_bin = Path(__file__).parent.parent.parent.parent / "bin" / name
        if project_bin.exists():
            return str(project_bin)
        # Check PATH
        found = shutil.which(name)
        if found:
            return found
    return None


def _ensure_process() -> subprocess.Popen[str] | None:
    global _process
    if _process is not None and _process.poll() is None:
        return _process

    binary = _find_binary()
    if not binary:
        return None

    try:
        _process = subprocess.Popen(
            [binary],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        return _process
    except OSError:
        return None


def is_available() -> bool:
    return _find_binary() is not None


def call(method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    global _request_id
    proc = _ensure_process()
    if proc is None or proc.stdin is None or proc.stdout is None:
        return {"error": "Go sidecar not available — install tfa-core or run: make build-go"}

    _request_id += 1
    request = {"method": method, "id": _request_id}
    if params:
        request["params"] = params

    try:
        proc.stdin.write(json.dumps(request) + "\n")
        proc.stdin.flush()

        line = proc.stdout.readline()
        if not line:
            _shutdown()
            return {"error": "Go sidecar process terminated unexpectedly"}

        response = json.loads(line)
        if response.get("error"):
            return {"error": response["error"]}
        return response.get("result", {})

    except (BrokenPipeError, OSError) as e:
        _shutdown()
        return {"error": f"Go sidecar communication failed: {e}"}


def health() -> dict[str, Any]:
    return call("core.health")


def scan_cluster(resource_id: str, namespaces: list[str] | None = None) -> dict[str, Any]:
    params: dict[str, Any] = {"resource_id": resource_id}
    if namespaces:
        params["namespaces"] = namespaces
    return call("cluster.scan", params)


def cleanup_cluster(resources: list[dict[str, Any]], confirm: bool = False) -> dict[str, Any]:
    return call("cluster.cleanup", {"resources": resources, "confirm": confirm})


def parse_log(log_path: str, keywords: list[str] | None = None) -> dict[str, Any]:
    params: dict[str, Any] = {"log_path": log_path}
    if keywords:
        params["keywords"] = keywords
    return call("logparser.parse", params)


def _shutdown() -> None:
    global _process
    if _process is not None:
        try:
            if _process.stdin:
                _process.stdin.close()
            _process.terminate()
            _process.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            _process.kill()
        _process = None


atexit.register(_shutdown)
