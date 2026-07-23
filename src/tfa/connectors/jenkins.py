"""Jenkins REST API connector using httpx."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

from tfa.core import cache, credentials
from tfa.core.config import TFAConfig


@dataclass
class BuildInfo:
    url: str
    number: int
    result: str | None
    building: bool
    duration_ms: int
    console_log: str
    artifacts: list[str]


@dataclass
class TestResult:
    spec: str
    title: str
    passed: bool
    duration_ms: int
    error: str | None


def _auth(config: TFAConfig) -> tuple[str, str] | None:
    token = credentials.get_credential("jenkins_token")
    if token and config.jenkins.username:
        return (config.jenkins.username, token)
    return None


def _client(config: TFAConfig, verify: bool = True) -> httpx.Client:
    auth = _auth(config)
    return httpx.Client(auth=auth, verify=verify, timeout=60.0, follow_redirects=True)


def _normalize_url(build_url: str) -> str:
    return build_url.rstrip("/")


async def fetch_build_info(build_url: str, config: TFAConfig) -> BuildInfo:
    url = _normalize_url(build_url)

    cached_info = cache.get_cached(url, "build_info.json", config.cache.ttl_hours)
    if cached_info:
        return BuildInfo(**cached_info)

    with _client(config) as client:
        resp = client.get(f"{url}/api/json")
        resp.raise_for_status()
        data = resp.json()

    info = BuildInfo(
        url=url,
        number=data.get("number", 0),
        result=data.get("result"),
        building=data.get("building", False),
        duration_ms=data.get("duration", 0),
        console_log="",
        artifacts=[a["relativePath"] for a in data.get("artifacts", [])],
    )

    if not info.building:
        cache.store(url, "build_info.json", {
            "url": info.url,
            "number": info.number,
            "result": info.result,
            "building": info.building,
            "duration_ms": info.duration_ms,
            "console_log": "",
            "artifacts": info.artifacts,
        })

    return info


async def fetch_console_log(
    build_url: str, config: TFAConfig, tail_bytes: int = 500_000
) -> str:
    url = _normalize_url(build_url)

    cached_log = cache.get_cached(url, "console.log", config.cache.ttl_hours)
    if cached_log:
        return str(cached_log)

    with _client(config) as client:
        resp = client.get(
            f"{url}/consoleText",
            headers={"Range": f"bytes=-{tail_bytes}"} if tail_bytes else {},
        )
        resp.raise_for_status()
        log_text = resp.text

    cache.store(url, "console.log", log_text)
    return log_text


async def fetch_artifact(
    build_url: str, artifact_path: str, config: TFAConfig
) -> Any:
    url = _normalize_url(build_url)
    cache_name = artifact_path.replace("/", "_")

    cached = cache.get_cached(url, cache_name, config.cache.ttl_hours)
    if cached:
        return cached

    with _client(config) as client:
        resp = client.get(f"{url}/artifact/{artifact_path}")
        resp.raise_for_status()

        data = resp.json() if artifact_path.endswith(".json") else resp.text

    cache.store(url, cache_name, data)
    return data


async def trigger_build(
    job_url: str,
    config: TFAConfig,
    parameters: dict[str, str] | None = None,
) -> str:
    with _client(config) as client:
        if parameters:
            resp = client.post(f"{job_url}/buildWithParameters", params=parameters)
        else:
            resp = client.post(f"{job_url}/build")
        resp.raise_for_status()

    location = resp.headers.get("Location", "")
    return location
