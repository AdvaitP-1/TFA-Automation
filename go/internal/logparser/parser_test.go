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

func TestContextLinesBefore(t *testing.T) {
	log := "line one\nline two\nline three\nthis is an error line\nline five\n"
	result, err := ParseReader(strings.NewReader(log), []string{"error"})
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}

	if result.MatchCount != 1 {
		t.Fatalf("expected 1 match, got %d", result.MatchCount)
	}

	m := result.Matches[0]
	if m.Line != 4 {
		t.Fatalf("expected match on line 4, got %d", m.Line)
	}

	// Should have 2 context-before lines (line two, line three)
	if len(m.Context) < 2 {
		t.Fatalf("expected at least 2 context lines, got %d", len(m.Context))
	}
	if m.Context[0] != "line two" {
		t.Errorf("context[0] = %q, want %q", m.Context[0], "line two")
	}
	if m.Context[1] != "line three" {
		t.Errorf("context[1] = %q, want %q", m.Context[1], "line three")
	}
}

func TestContextLinesAfter(t *testing.T) {
	log := "line one\nthis has error\nline after\nline four\n"
	result, err := ParseReader(strings.NewReader(log), []string{"error"})
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}

	if result.MatchCount != 1 {
		t.Fatalf("expected 1 match, got %d", result.MatchCount)
	}

	m := result.Matches[0]

	// Should have 1 context-before (line one) + 1 context-after (line after)
	hasAfter := false
	for _, c := range m.Context {
		if c == "line after" {
			hasAfter = true
		}
	}
	if !hasAfter {
		t.Errorf("expected 'line after' in context, got %v", m.Context)
	}
}

func TestContextAtStartOfFile(t *testing.T) {
	log := "error on first line\nline two\n"
	result, err := ParseReader(strings.NewReader(log), []string{"error"})
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}

	if result.MatchCount != 1 {
		t.Fatalf("expected 1 match, got %d", result.MatchCount)
	}

	m := result.Matches[0]
	// No context-before lines at start of file — should not panic
	// Context will include after-context only
	if m.Line != 1 {
		t.Errorf("expected match on line 1, got %d", m.Line)
	}
}
