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

const (
	contextBefore = 2
	contextAfter  = 1
)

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
// Each match includes surrounding context lines (2 before, 1 after)
// so the output is self-contained without needing the full log.
func ParseReader(r io.Reader, keywords []string) (*types.ParseLogResult, error) {
	if len(keywords) == 0 {
		keywords = DefaultKeywords
	}

	matcher := NewMatcher(keywords)
	scanner := bufio.NewScanner(r)
	scanner.Buffer(make([]byte, 0, 1024*1024), 10*1024*1024)

	result := &types.ParseLogResult{}
	lineNum := 0

	// Ring buffer for context-before lines
	ring := make([]string, contextBefore)
	ringIdx := 0

	// Track how many after-context lines we still owe
	afterRemaining := 0
	var lastMatch *types.LogMatch

	for scanner.Scan() {
		lineNum++
		line := scanner.Text()
		result.BytesRead += int64(len(line)) + 1

		hits := matcher.Match(line)

		// If we owe after-context lines to the previous match, append
		if afterRemaining > 0 && lastMatch != nil {
			lastMatch.Context = append(lastMatch.Context, truncateLine(line))
			afterRemaining--
		}

		if len(hits) == 0 {
			// Store in ring buffer for future context-before
			ring[ringIdx%contextBefore] = line
			ringIdx++
			continue
		}

		keyword := matcher.Keyword(hits[0])

		confidence := "low"
		if len(hits) >= 3 {
			confidence = "high"
		} else if len(hits) >= 2 {
			confidence = "medium"
		}

		text := truncateLine(line)

		// Gather context-before from ring buffer
		var ctx []string
		for i := contextBefore; i > 0; i-- {
			idx := ringIdx - i
			if idx >= 0 {
				ctx = append(ctx, truncateLine(ring[idx%contextBefore]))
			}
		}

		match := types.LogMatch{
			Line:       lineNum,
			Text:       text,
			Keyword:    keyword,
			Confidence: confidence,
			Context:    ctx,
		}

		result.Matches = append(result.Matches, match)
		lastMatch = &result.Matches[len(result.Matches)-1]
		afterRemaining = contextAfter

		// Reset ring for next stretch
		ring[ringIdx%contextBefore] = line
		ringIdx++
	}

	if err := scanner.Err(); err != nil {
		return nil, err
	}

	result.TotalLines = lineNum
	result.MatchCount = len(result.Matches)
	return result, nil
}

func truncateLine(line string) string {
	if len(line) > 1000 {
		return line[:1000] + "..."
	}
	return line
}
