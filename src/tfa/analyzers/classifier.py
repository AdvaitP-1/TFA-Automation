"""Failure classifier — matches errors against YAML signature library."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

SIGNATURES_DIR = Path(__file__).parent.parent / "signatures"


@dataclass
class Signature:
    id: str
    name: str
    category: str
    severity: str
    patterns: list[re.Pattern[str]]
    description: str
    action: str
    resolution: str


@dataclass
class ClassifiedFailure:
    error: str
    signature: Signature
    matched_pattern: str


@dataclass
class ClassificationResult:
    matched: list[ClassifiedFailure] = field(default_factory=list)
    unmatched: list[str] = field(default_factory=list)


def _load_signatures(signatures_dir: Path | None = None) -> list[Signature]:
    sig_dir = signatures_dir or SIGNATURES_DIR
    signatures: list[Signature] = []

    if not sig_dir.exists():
        return signatures

    for yaml_file in sorted(sig_dir.glob("*.yaml")):
        with open(yaml_file) as f:
            data = yaml.safe_load(f)

        if not isinstance(data, list):
            continue

        for entry in data:
            compiled_patterns = []
            for p in entry.get("patterns", []):
                try:
                    compiled_patterns.append(re.compile(p, re.IGNORECASE))
                except re.error:
                    continue

            signatures.append(Signature(
                id=entry.get("id", ""),
                name=entry.get("name", ""),
                category=entry.get("category", "unknown"),
                severity=entry.get("severity", "medium"),
                patterns=compiled_patterns,
                description=entry.get("description", ""),
                action=entry.get("action", "investigate"),
                resolution=entry.get("resolution", ""),
            ))

    return signatures


class FailureClassifier:
    def __init__(self, signatures_dir: Path | None = None) -> None:
        self._signatures = _load_signatures(signatures_dir)

    @property
    def signatures(self) -> list[Signature]:
        return self._signatures

    def classify(self, errors: list[str]) -> ClassificationResult:
        result = ClassificationResult()

        for error in errors:
            match = self._match_error(error)
            if match:
                result.matched.append(match)
            else:
                result.unmatched.append(error)

        return result

    def classify_single(self, error: str) -> ClassifiedFailure | None:
        return self._match_error(error)

    def _match_error(self, error: str) -> ClassifiedFailure | None:
        for sig in self._signatures:
            for pattern in sig.patterns:
                if pattern.search(error):
                    return ClassifiedFailure(
                        error=error,
                        signature=sig,
                        matched_pattern=pattern.pattern,
                    )
        return None

    def list_signatures(self, category: str | None = None) -> list[dict[str, Any]]:
        sigs = self._signatures
        if category:
            sigs = [s for s in sigs if s.category == category]
        return [
            {
                "id": s.id,
                "name": s.name,
                "category": s.category,
                "severity": s.severity,
                "description": s.description,
                "action": s.action,
                "pattern_count": len(s.patterns),
            }
            for s in sigs
        ]
