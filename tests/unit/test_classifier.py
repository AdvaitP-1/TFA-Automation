"""Tests for failure classifier against signature library."""

from pathlib import Path

from tfa.analyzers.classifier import FailureClassifier

SIGNATURES_DIR = Path(__file__).parent.parent.parent / "src" / "tfa" / "signatures"


def _classifier():
    return FailureClassifier(signatures_dir=SIGNATURES_DIR)


def test_fips_bash_detected():
    c = _classifier()
    result = c.classify(["bash: which: syntax error: unexpected end of file"])
    assert len(result.matched) == 1
    assert result.matched[0].signature.id == "fips-bash-which"
    assert result.matched[0].signature.action == "ignore"


def test_stale_configmaps_detected():
    c = _classifier()
    error = (
        "configmaps [configmap-48010-dev-1784647075, "
        "configmap-48010-prod-1784648406] found but not as specified"
    )
    result = c.classify([error])
    assert len(result.matched) == 1
    assert result.matched[0].signature.id == "stale-configmaps"
    assert result.matched[0].signature.action == "cleanup"


def test_go_template_error_detected():
    c = _classifier()
    result = c.classify(["invalid string operand in template"])
    assert len(result.matched) == 1
    assert result.matched[0].signature.id == "go-template-invalid-string"
    assert result.matched[0].signature.category == "code_bug"


def test_namespace_too_long_detected():
    c = _classifier()
    result = c.classify(["Too long: may not be more than 0 bytes"])
    assert len(result.matched) == 1
    assert result.matched[0].signature.id == "namespace-too-long"


def test_expired_creds_detected():
    c = _classifier()
    result = c.classify(["error: You must be logged in to the server"])
    assert len(result.matched) == 1
    assert result.matched[0].signature.id == "expired-credentials"


def test_unmatched_error():
    c = _classifier()
    result = c.classify(["some completely novel error that matches nothing"])
    assert len(result.matched) == 0
    assert len(result.unmatched) == 1
    assert result.unmatched[0] == "some completely novel error that matches nothing"


def test_mixed_errors():
    c = _classifier()
    errors = [
        "bash: which: syntax error: unexpected end of file",
        "some novel error",
        "Too long: may not be more than 0 bytes",
    ]
    result = c.classify(errors)
    assert len(result.matched) == 2
    assert len(result.unmatched) == 1


def test_list_signatures():
    c = _classifier()
    all_sigs = c.list_signatures()
    assert len(all_sigs) > 0

    env_sigs = c.list_signatures(category="environment")
    assert all(s["category"] == "environment" for s in env_sigs)
    assert len(env_sigs) < len(all_sigs)


def test_classify_single():
    c = _classifier()
    match = c.classify_single("Unable to connect to the server")
    assert match is not None
    assert match.signature.id == "cluster-unreachable"

    no_match = c.classify_single("everything is fine")
    assert no_match is None


def test_cypress_timeout_detected():
    c = _classifier()
    result = c.classify(["Timed out retrying after 30000ms: expected something"])
    assert len(result.matched) == 1
    assert result.matched[0].signature.id == "cypress-timeout"
