package logparser

import (
	"bufio"
	"io"
	"os"

	"github.com/AdvaitP-1/TFA-Automation/go/internal/types"
)

// DefaultKeywords are error-indicating terms used for the first-pass
// trie scan. Only lines matching at least one keyword proceed to
// the more expensive classification stage in Python.
var DefaultKeywords = []string{
	"error", "fail", "assert", "timeout", "violation",
	"fatal", "panic", "exception", "refused", "unauthorized",
	"expired", "syntax error", "not found", "too long",
	"timed out", "crash", "segfault", "oom", "killed",
}

// ParseFile streams a log file line-by-line through the Aho-Corasick
// matcher, emitting only lines that contain error-related keywords.
// Memory usage is O(1) relative to file size — only one line buffer
// is live at any time.
func ParseFile(path string, keywords []string) (*types.ParseLogResult, error) {
	f, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer f.Close()

	return ParseReader(f, keywords)
}

// ParseReader streams from any io.Reader (file, network, stdin).
func ParseReader(r io.Reader, keywords []string) (*types.ParseLogResult, error) {
	if len(keywords) == 0 {
		keywords = DefaultKeywords
	}

	matcher := NewMatcher(keywords)
	scanner := bufio.NewScanner(r)
	scanner.Buffer(make([]byte, 0, 1024*1024), 10*1024*1024) // 10MB max line

	result := &types.ParseLogResult{}
	lineNum := 0

	for scanner.Scan() {
		lineNum++
		line := scanner.Text()
		result.BytesRead += int64(len(line)) + 1

		hits := matcher.Match(line)
		if len(hits) == 0 {
			continue
		}

		// Take the first keyword hit for labeling
		keyword := matcher.Keyword(hits[0])

		confidence := "low"
		if len(hits) >= 3 {
			confidence = "high"
		} else if len(hits) >= 2 {
			confidence = "medium"
		}

		// Truncate very long lines to avoid blowing up the response
		text := line
		if len(text) > 1000 {
			text = text[:1000] + "..."
		}

		result.Matches = append(result.Matches, types.LogMatch{
			Line:       lineNum,
			Text:       text,
			Keyword:    keyword,
			Confidence: confidence,
		})
	}

	if err := scanner.Err(); err != nil {
		return nil, err
	}

	result.TotalLines = lineNum
	result.MatchCount = len(result.Matches)
	return result, nil
}
