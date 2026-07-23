// Package logparser implements streaming log analysis with a trie-based
// multi-pattern matcher inspired by the Aho-Corasick algorithm (1975).
//
// The two-pass approach mirrors what ripgrep does internally:
//   1. Fast keyword scan via trie automaton — O(n) regardless of pattern count
//   2. Full regex confirmation only on lines that had a keyword hit
//
// This avoids running k regexes against every line of a 50MB log.
// For GB-scale throughput, the trie can be replaced with a DAFSA or
// a library like coregx/ahocorasick (7 GB/s, zero allocations).
package logparser

import "strings"

type trieNode struct {
	children map[byte]*trieNode
	fail     *trieNode
	output   []int // indices of keywords that end here
	depth    int
}

// Matcher is a multi-pattern string matcher built on an Aho-Corasick automaton.
// It compiles a set of keywords into a trie with failure links, then scans
// input text in a single pass — O(n + z) where n is text length and z is
// the number of matches, regardless of how many patterns are loaded.
type Matcher struct {
	root     *trieNode
	keywords []string
}

// NewMatcher builds an Aho-Corasick automaton from the given keywords.
// Keywords are lowercased for case-insensitive matching.
func NewMatcher(keywords []string) *Matcher {
	m := &Matcher{
		root:     &trieNode{children: make(map[byte]*trieNode)},
		keywords: make([]string, len(keywords)),
	}

	for i, kw := range keywords {
		m.keywords[i] = strings.ToLower(kw)
	}

	// Build trie
	for i, kw := range m.keywords {
		node := m.root
		for j := 0; j < len(kw); j++ {
			b := kw[j]
			if node.children[b] == nil {
				node.children[b] = &trieNode{
					children: make(map[byte]*trieNode),
					depth:    node.depth + 1,
				}
			}
			node = node.children[b]
		}
		node.output = append(node.output, i)
	}

	// Build failure links (BFS)
	queue := make([]*trieNode, 0)
	for _, child := range m.root.children {
		child.fail = m.root
		queue = append(queue, child)
	}

	for len(queue) > 0 {
		current := queue[0]
		queue = queue[1:]

		for b, child := range current.children {
			queue = append(queue, child)

			fail := current.fail
			for fail != nil && fail.children[b] == nil {
				fail = fail.fail
			}
			if fail == nil {
				child.fail = m.root
			} else {
				child.fail = fail.children[b]
				if child.fail == current {
					child.fail = m.root
				}
			}

			// Merge output from failure chain
			if child.fail != nil {
				child.output = append(child.output, child.fail.output...)
			}
		}
	}

	return m
}

// Match scans text and returns indices of all keywords found.
// The scan is O(n) in the length of text, regardless of pattern count.
func (m *Matcher) Match(text string) []int {
	lower := strings.ToLower(text)
	var hits []int
	seen := make(map[int]bool)

	node := m.root
	for i := 0; i < len(lower); i++ {
		b := lower[i]

		for node != m.root && node.children[b] == nil {
			node = node.fail
		}
		if node.children[b] != nil {
			node = node.children[b]
		}

		for _, idx := range node.output {
			if !seen[idx] {
				seen[idx] = true
				hits = append(hits, idx)
			}
		}
	}

	return hits
}

// MatchAny returns true if any keyword is found in text.
// Short-circuits on first hit for maximum speed.
func (m *Matcher) MatchAny(text string) bool {
	lower := strings.ToLower(text)
	node := m.root

	for i := 0; i < len(lower); i++ {
		b := lower[i]
		for node != m.root && node.children[b] == nil {
			node = node.fail
		}
		if node.children[b] != nil {
			node = node.children[b]
		}
		if len(node.output) > 0 {
			return true
		}
	}
	return false
}

// Keyword returns the keyword at the given index.
func (m *Matcher) Keyword(idx int) string {
	if idx >= 0 && idx < len(m.keywords) {
		return m.keywords[idx]
	}
	return ""
}
