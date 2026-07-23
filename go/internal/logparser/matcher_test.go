package logparser

import (
	"testing"
)

func TestMatcherSingleKeyword(t *testing.T) {
	m := NewMatcher([]string{"error"})
	hits := m.Match("this is an error line")
	if len(hits) != 1 {
		t.Fatalf("expected 1 hit, got %d", len(hits))
	}
	if m.Keyword(hits[0]) != "error" {
		t.Fatalf("expected keyword 'error', got '%s'", m.Keyword(hits[0]))
	}
}

func TestMatcherMultipleKeywords(t *testing.T) {
	m := NewMatcher([]string{"error", "fatal", "warning"})
	hits := m.Match("fatal error occurred with warning")
	if len(hits) != 3 {
		t.Fatalf("expected 3 hits, got %d", len(hits))
	}
}

func TestMatcherCaseInsensitive(t *testing.T) {
	m := NewMatcher([]string{"error"})
	hits := m.Match("This is an ERROR line")
	if len(hits) != 1 {
		t.Fatalf("expected 1 hit, got %d", len(hits))
	}
}

func TestMatcherNoMatch(t *testing.T) {
	m := NewMatcher([]string{"error", "fatal"})
	hits := m.Match("everything is fine")
	if len(hits) != 0 {
		t.Fatalf("expected 0 hits, got %d", len(hits))
	}
}

func TestMatchAnyShortCircuits(t *testing.T) {
	m := NewMatcher([]string{"error", "fatal", "warning"})
	if !m.MatchAny("this has an error") {
		t.Fatal("expected MatchAny to return true")
	}
	if m.MatchAny("everything is fine") {
		t.Fatal("expected MatchAny to return false")
	}
}

func TestMatcherOverlappingKeywords(t *testing.T) {
	m := NewMatcher([]string{"syntax error", "error"})
	hits := m.Match("bash: which: syntax error: unexpected end of file")
	if len(hits) < 1 {
		t.Fatal("expected at least 1 hit")
	}
}

func TestMatcherGRCPatterns(t *testing.T) {
	m := NewMatcher([]string{
		"violation", "timed out", "not found",
		"syntax error", "unauthorized", "too long",
	})

	tests := []struct {
		input string
		want  bool
	}{
		{"configmaps [test] found but not as specified - violation", true},
		{"Timed out retrying after 30000ms", true},
		{"Too long: may not be more than 0 bytes", true},
		{"bash: which: syntax error: unexpected end of file", true},
		{"error: You must be logged in to the server (Unauthorized)", true},
		{"Successfully applied policy", false},
		{"notification - configmaps found as specified", false},
	}

	for _, tt := range tests {
		got := m.MatchAny(tt.input)
		if got != tt.want {
			t.Errorf("MatchAny(%q) = %v, want %v", tt.input, got, tt.want)
		}
	}
}

func BenchmarkMatcher(b *testing.B) {
	keywords := []string{
		"error", "fatal", "panic", "warning", "violation",
		"timeout", "refused", "unauthorized", "not found",
		"syntax error", "too long", "timed out",
	}
	m := NewMatcher(keywords)
	line := "violation - configmaps [configmap-48010-dev-1784647075] found but not as specified in namespace grc-qe"

	b.ResetTimer()
	for i := 0; i < b.N; i++ {
		m.Match(line)
	}
}
