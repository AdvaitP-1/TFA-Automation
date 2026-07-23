"""Tests for mochawesome report parser."""

import json
from pathlib import Path

from tfa.analyzers.mochawesome import parse, parse_from_json

FIXTURES = Path(__file__).parent.parent / "fixtures"


def test_parse_sample_report():
    with open(FIXTURES / "sample_mochawesome.json") as f:
        data = json.load(f)

    report = parse(data)

    assert report.total == 5
    assert report.passed == 3
    assert report.failed == 2
    assert report.skipped == 0
    assert report.pass_rate == 60.0
    assert len(report.failures) == 2


def test_failure_details():
    with open(FIXTURES / "sample_mochawesome.json") as f:
        data = json.load(f)

    report = parse(data)

    stale_failure = report.failures[0]
    assert "configmaps" in stale_failure.error_message
    assert "1784647075" in stale_failure.error_message
    assert "1784648406" in stale_failure.error_message
    assert stale_failure.spec_file == "tests/cypress/tests/e2e/configuration_policy_resourceselector.cy.js"

    fips_failure = report.failures[1]
    assert "which" in fips_failure.error_message


def test_parse_empty_report():
    report = parse({"stats": {"tests": 0, "passes": 0, "failures": 0, "pending": 0}, "results": []})
    assert report.total == 0
    assert report.pass_rate == 0.0
    assert len(report.failures) == 0


def test_parse_from_json_dict():
    data = {"stats": {"tests": 1, "passes": 1, "failures": 0, "pending": 0, "duration": 100}, "results": []}
    report = parse_from_json(data)
    assert report.total == 1
    assert report.passed == 1


def test_parse_from_json_invalid():
    try:
        parse_from_json("not a dict")
        assert False, "Should have raised ValueError"
    except ValueError:
        pass
