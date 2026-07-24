"""Build cache — stores immutable Jenkins build data under ~/.cache/tfa/.

Supports build_ref pointers for token-efficient MCP responses:
follow-up tools resolve a short ref (e.g. "b-230-a3f2") back to
cached analysis data without re-fetching or re-sending the full URL.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any

from tfa.core.config import CACHE_DIR

_ref_registry: dict[str, str] = {}


def _cache_key(build_url: str) -> str:
    return hashlib.sha256(build_url.encode()).hexdigest()[:16]


def _cache_dir(build_url: str) -> Path:
    return CACHE_DIR / _cache_key(build_url)


def get_cached(build_url: str, artifact: str, ttl_hours: int = 168) -> Any | None:
    path = _cache_dir(build_url) / artifact
    if not path.exists():
        return None

    meta_path = _cache_dir(build_url) / "meta.json"
    if meta_path.exists():
        meta = json.loads(meta_path.read_text())
        if not meta.get("complete", False):
            return None
        cached_at = meta.get("cached_at", 0)
        if time.time() - cached_at > ttl_hours * 3600:
            return None

    if artifact.endswith(".json"):
        return json.loads(path.read_text())
    return path.read_text()


def store(build_url: str, artifact: str, data: Any, complete: bool = True) -> Path:
    cache_dir = _cache_dir(build_url)
    cache_dir.mkdir(parents=True, exist_ok=True)

    path = cache_dir / artifact
    if isinstance(data, (dict, list)):
        path.write_text(json.dumps(data, indent=2))
    else:
        path.write_text(str(data))

    meta_path = cache_dir / "meta.json"
    meta: dict[str, Any] = {}
    if meta_path.exists():
        meta = json.loads(meta_path.read_text())
    meta["cached_at"] = time.time()
    meta["complete"] = complete
    meta["build_url"] = build_url
    meta_path.write_text(json.dumps(meta, indent=2))

    return path


def clear(build_url: str) -> None:
    import shutil

    cache_dir = _cache_dir(build_url)
    if cache_dir.exists():
        shutil.rmtree(cache_dir)


def clear_all() -> None:
    import shutil

    if CACHE_DIR.exists():
        shutil.rmtree(CACHE_DIR)
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
    _ref_registry.clear()


def create_ref(build_url: str, build_number: int | None = None) -> str:
    sha = hashlib.sha256(build_url.encode()).hexdigest()[:4]
    if build_number is not None:
        ref = f"b-{build_number}-{sha}"
    else:
        num_match = re.search(r"/(\d+)/?$", build_url)
        num = num_match.group(1) if num_match else sha[:6]
        ref = f"b-{num}-{sha}"
    _ref_registry[ref] = build_url
    return ref


def resolve_ref(build_ref: str) -> str | None:
    return _ref_registry.get(build_ref)


def store_analysis(build_url: str, analysis: dict[str, Any]) -> Path:
    return store(build_url, "analysis.json", analysis)
