"""OpenShift cluster connector.

Uses the Go sidecar (client-go) when available for native K8s API access
with connection pooling and server-side filtering. Falls back to oc CLI
via subprocess (shell=False) when the Go binary is not installed.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from dataclasses import dataclass

from tfa.core import bridge
from tfa.core.config import AUDIT_LOG, DATA_DIR


@dataclass
class ClusterResource:
    kind: str
    name: str
    namespace: str
    labels: dict[str, str]
    age: str


@dataclass
class ClusterStatus:
    logged_in: bool
    server: str | None
    user: str | None
    error: str | None


def _run_oc(args: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["oc", *args],
        capture_output=True,
        text=True,
        timeout=30,
        check=check,
    )


def _audit(action: str, details: str) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    timestamp = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    with open(AUDIT_LOG, "a") as f:
        f.write(f"{timestamp} | {action} | {details}\n")


def check_login() -> ClusterStatus:
    result = _run_oc(["whoami"], check=False)
    if result.returncode != 0:
        return ClusterStatus(
            logged_in=False, server=None, user=None,
            error="Not logged in — run: oc login <cluster-url>",
        )

    user = result.stdout.strip()
    server_result = _run_oc(["whoami", "--show-server"], check=False)
    server = server_result.stdout.strip() if server_result.returncode == 0 else None

    return ClusterStatus(logged_in=True, server=server, user=user, error=None)


def login(server: str, token: str | None = None, password: str | None = None,
          username: str = "kubeadmin", insecure: bool = False) -> ClusterStatus:
    args = ["login", server]
    if token:
        args.extend(["--token", token])
    elif password:
        args.extend(["-u", username, "-p", password])
    if insecure:
        args.append("--insecure-skip-tls-verify=true")
        print("Warning: TLS verification disabled", file=sys.stderr)

    result = _run_oc(args, check=False)
    _audit("login", f"server={server} result={result.returncode}")

    if result.returncode != 0:
        return ClusterStatus(
            logged_in=False, server=server, user=None,
            error=result.stderr.strip(),
        )
    return check_login()


def get_resources(
    kind: str,
    namespace: str = "",
    label_selector: str = "",
    name_pattern: str = "",
) -> list[ClusterResource]:
    args = ["get", kind, "-o", "json"]
    if namespace:
        args.extend(["-n", namespace])
    else:
        args.append("--all-namespaces")
    if label_selector:
        args.extend(["-l", label_selector])

    result = _run_oc(args, check=False)
    if result.returncode != 0:
        return []

    data = json.loads(result.stdout)
    resources = []
    for item in data.get("items", []):
        meta = item.get("metadata", {})
        name = meta.get("name", "")
        if name_pattern and name_pattern not in name:
            continue
        resources.append(ClusterResource(
            kind=kind,
            name=name,
            namespace=meta.get("namespace", ""),
            labels=meta.get("labels", {}),
            age=meta.get("creationTimestamp", ""),
        ))
    return resources


def find_stale_resources(current_resource_id: str) -> list[ClusterResource]:
    if bridge.is_available():
        result = bridge.scan_cluster(current_resource_id)
        if "error" not in result:
            return [
                ClusterResource(
                    kind=r["kind"], name=r["name"], namespace=r["namespace"],
                    labels=r.get("labels", {}), age=r.get("age", ""),
                )
                for r in result.get("stale_resources", [])
            ]

    return _find_stale_resources_oc(current_resource_id)


def _find_stale_resources_oc(current_resource_id: str) -> list[ClusterResource]:
    stale: list[ClusterResource] = []
    test_namespaces = ["default", "grc-qe"]

    for ns in test_namespaces:
        for kind in ["configmap", "policy.policy.open-cluster-management.io",
                      "placement.cluster.open-cluster-management.io",
                      "placementbinding.policy.open-cluster-management.io"]:
            resources = get_resources(kind, namespace=ns)
            for r in resources:
                is_test_resource = any(
                    digit_seq in r.name
                    for digit_seq in _extract_digit_sequences(r.name)
                    if len(digit_seq) >= 8
                )
                if is_test_resource and current_resource_id not in r.name:
                    stale.append(r)

    return stale


def _extract_digit_sequences(name: str) -> list[str]:
    sequences = []
    current = ""
    for ch in name:
        if ch.isdigit():
            current += ch
        else:
            if current:
                sequences.append(current)
            current = ""
    if current:
        sequences.append(current)
    return sequences


def delete_resources(resources: list[ClusterResource]) -> dict[str, str]:
    results: dict[str, str] = {}
    for r in resources:
        args = ["delete", r.kind, r.name]
        if r.namespace:
            args.extend(["-n", r.namespace])
        result = _run_oc(args, check=False)
        key = f"{r.kind}/{r.namespace}/{r.name}"
        if result.returncode == 0:
            results[key] = "deleted"
            _audit("delete", key)
        else:
            results[key] = f"failed: {result.stderr.strip()}"
            _audit("delete_failed", f"{key}: {result.stderr.strip()}")
    return results
