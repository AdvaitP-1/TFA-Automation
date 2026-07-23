"""Parse mochawesome JSON reports into structured test results."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class TestFailure:
    spec_file: str
    suite: str
    title: str
    full_title: str
    duration_ms: int
    error_message: str
    stack_trace: str


@dataclass
class MochawesomeReport:
    total: int
    passed: int
    failed: int
    skipped: int
    duration_ms: int
    failures: list[TestFailure] = field(default_factory=list)
    pass_rate: float = 0.0


def _extract_tests(suite: dict[str, Any], spec_file: str) -> list[TestFailure]:
    failures: list[TestFailure] = []

    for test in suite.get("tests", []):
        if test.get("pass", False) or test.get("skipped", False) or test.get("pending", False):
            continue
        if not test.get("fail", False):
            continue

        err = test.get("err", {})
        failures.append(TestFailure(
            spec_file=spec_file,
            suite=suite.get("title", ""),
            title=test.get("title", ""),
            full_title=test.get("fullTitle", ""),
            duration_ms=test.get("duration", 0),
            error_message=err.get("message", ""),
            stack_trace=err.get("estack", ""),
        ))

    for child_suite in suite.get("suites", []):
        failures.extend(_extract_tests(child_suite, spec_file))

    return failures


def parse(report_data: dict[str, Any]) -> MochawesomeReport:
    stats = report_data.get("stats", {})
    results = report_data.get("results", [])

    failures: list[TestFailure] = []
    for result in results:
        spec_file = result.get("file", result.get("fullFile", "unknown"))
        for suite in result.get("suites", []):
            failures.extend(_extract_tests(suite, spec_file))

    total = stats.get("tests", 0)
    passed = stats.get("passes", 0)
    failed = stats.get("failures", 0)
    skipped = stats.get("pending", 0) + stats.get("skipped", 0)

    return MochawesomeReport(
        total=total,
        passed=passed,
        failed=failed,
        skipped=skipped,
        duration_ms=stats.get("duration", 0),
        failures=failures,
        pass_rate=round(passed / total * 100, 1) if total > 0 else 0.0,
    )


def parse_from_json(json_data: Any) -> MochawesomeReport:
    if isinstance(json_data, dict):
        return parse(json_data)
    raise ValueError("Expected a dict for mochawesome report data")
