"""Tests for Jenkins connector URL normalization and data structures."""

from tfa.connectors.jenkins import _normalize_url, BuildInfo


def test_normalize_url_strips_trailing_slash():
    assert _normalize_url("https://jenkins.example.com/job/test/123/") == \
        "https://jenkins.example.com/job/test/123"


def test_normalize_url_no_trailing_slash():
    assert _normalize_url("https://jenkins.example.com/job/test/123") == \
        "https://jenkins.example.com/job/test/123"


def test_build_info_dataclass():
    info = BuildInfo(
        url="https://jenkins.example.com/job/test/123",
        number=123,
        result="UNSTABLE",
        building=False,
        duration_ms=45000,
        console_log="test log",
        artifacts=["mochawesome.json"],
    )
    assert info.number == 123
    assert info.result == "UNSTABLE"
    assert not info.building
    assert len(info.artifacts) == 1
