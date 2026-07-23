// tfa-core is the Go sidecar binary for TFA Automation.
//
// It runs as a long-lived subprocess spawned by the Python MCP server/CLI.
// Communication is JSON-RPC over stdin/stdout (NDJSON).
// The sidecar maintains a client-go connection pool and Aho-Corasick
// automaton across all calls within a session.
//
// Supported methods:
//   - core.health        — check sidecar and cluster status
//   - cluster.scan       — find stale test resources
//   - cluster.cleanup    — delete stale resources (requires confirm)
//   - logparser.parse    — stream-parse a log file for error lines
package main

import (
	"fmt"
	"os"

	"github.com/AdvaitP-1/TFA-Automation/go/internal/bridge"
)

func main() {
	if len(os.Args) > 1 && os.Args[1] == "--version" {
		fmt.Println("tfa-core", bridge.Version)
		os.Exit(0)
	}

	handler := bridge.NewHandler(os.Stderr)
	if err := handler.Run(); err != nil {
		fmt.Fprintf(os.Stderr, "fatal: %v\n", err)
		os.Exit(1)
	}
}
