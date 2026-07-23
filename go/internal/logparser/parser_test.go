package logparser

import (
	"strings"
	"testing"
)

func TestParseReaderSampleLog(t *testing.T) {
	log := `Started by user admin
Running as SYSTEM
Cypress tests starting...
Using RESOURCE_ID: 1784648406

bash: which: syntax error: unexpected end of file
error importing function definition for 'which'

  RHACM4K-54216: Verify resource selector behaviour
    AssertionError: Timed out retrying after 30000ms
    violation - configmaps [configmap-48010-dev-1784647075] found but not as specified
    FAILED

  RHACM4K-54217: match single resource
    PASSED

  RHACM4K-20356: Verify hub template
    Error: command failed: oc apply policy
    invalid string operand
    FAILED

  3 passing (33s)
  2 failing

Finished: UNSTABLE`

	result, err := ParseReader(strings.NewReader(log), nil)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}

	if result.TotalLines == 0 {
		t.Fatal("expected non-zero total lines")
	}

	if result.MatchCount == 0 {
		t.Fatal("expected at least some matches")
	}

	// Check that known error lines were caught
	foundSyntaxError := false
	foundViolation := false
	foundTimeout := false
	for _, m := range result.Matches {
		if strings.Contains(m.Text, "syntax error") {
			foundSyntaxError = true
		}
		if strings.Contains(m.Text, "violation") {
			foundViolation = true
		}
		if strings.Contains(m.Text, "Timed out") {
			foundTimeout = true
		}
	}

	if !foundSyntaxError {
		t.Error("expected to find 'syntax error' match")
	}
	if !foundViolation {
		t.Error("expected to find 'violation' match")
	}
	if !foundTimeout {
		t.Error("expected to find 'Timed out' match")
	}
}

func TestParseReaderCustomKeywords(t *testing.T) {
	log := "line one\nfoo bar\nline three baz\n"
	result, err := ParseReader(strings.NewReader(log), []string{"foo", "baz"})
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}

	if result.MatchCount != 2 {
		t.Fatalf("expected 2 matches, got %d", result.MatchCount)
	}
}

func TestParseReaderEmpty(t *testing.T) {
	result, err := ParseReader(strings.NewReader(""), nil)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if result.MatchCount != 0 {
		t.Fatalf("expected 0 matches, got %d", result.MatchCount)
	}
}
