// Package bridge implements the stdin/stdout JSON-RPC protocol
// used for Go ↔ Python sidecar communication.
//
// Protocol: newline-delimited JSON (NDJSON) over stdin/stdout.
// Python writes a Request, Go writes a Response. One pair per call.
// The sidecar stays alive until stdin closes (Python exits).
//
// This is the same transport pattern MCP uses — battle-tested,
// no network ports, no daemon management.
package bridge

import (
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"os"

	"github.com/AdvaitP-1/TFA-Automation/go/internal/cluster"
	"github.com/AdvaitP-1/TFA-Automation/go/internal/logparser"
	"github.com/AdvaitP-1/TFA-Automation/go/internal/types"
)

const Version = "0.1.0"

// Handler processes JSON-RPC requests from stdin, writes responses to stdout.
type Handler struct {
	cluster *cluster.Client
	encoder *json.Encoder
	logger  *log.Logger
}

// NewHandler creates a handler, lazily initializing the cluster client.
func NewHandler(stderr io.Writer) *Handler {
	h := &Handler{
		encoder: json.NewEncoder(os.Stdout),
		logger:  log.New(stderr, "[tfa-core] ", log.LstdFlags),
	}

	// Lazy cluster init — don't fail if no kubeconfig
	client, err := cluster.New()
	if err != nil {
		h.logger.Printf("cluster client unavailable: %v", err)
	} else {
		h.cluster = client
		server, user := client.ServerInfo()
		h.logger.Printf("cluster connected: %s as %s", server, user)
	}

	return h
}

// Run reads requests from stdin until EOF, dispatching each to the
// appropriate handler. This is the main loop of the sidecar process.
func (h *Handler) Run() error {
	scanner := bufio.NewScanner(os.Stdin)
	scanner.Buffer(make([]byte, 0, 1024*1024), 10*1024*1024)

	h.logger.Println("ready")

	for scanner.Scan() {
		line := scanner.Bytes()
		if len(line) == 0 {
			continue
		}

		var req types.Request
		if err := json.Unmarshal(line, &req); err != nil {
			h.respond(0, nil, fmt.Sprintf("invalid request: %v", err))
			continue
		}

		h.dispatch(req)
	}

	h.logger.Println("stdin closed, shutting down")
	return scanner.Err()
}

func (h *Handler) dispatch(req types.Request) {
	ctx := context.Background()

	switch req.Method {
	case "core.health":
		h.handleHealth(req, ctx)
	case "cluster.scan":
		h.handleClusterScan(req, ctx)
	case "cluster.cleanup":
		h.handleClusterCleanup(req, ctx)
	case "logparser.parse":
		h.handleLogParse(req)
	default:
		h.respond(req.ID, nil, fmt.Sprintf("unknown method: %s", req.Method))
	}
}

func (h *Handler) handleHealth(req types.Request, ctx context.Context) {
	result := types.HealthResult{
		Status:  "ok",
		Version: Version,
	}
	if h.cluster != nil {
		result.Cluster = h.cluster.IsAvailable(ctx)
	}
	h.respond(req.ID, result, "")
}

func (h *Handler) handleClusterScan(req types.Request, ctx context.Context) {
	if h.cluster == nil {
		h.respond(req.ID, nil, "cluster client not available — check kubeconfig")
		return
	}

	var params types.ScanParams
	if err := json.Unmarshal(req.Params, &params); err != nil {
		h.respond(req.ID, nil, fmt.Sprintf("invalid params: %v", err))
		return
	}

	stale, err := h.cluster.ScanForStaleResources(ctx, params.ResourceID, params.Namespaces, nil)
	if err != nil {
		h.respond(req.ID, nil, fmt.Sprintf("scan failed: %v", err))
		return
	}

	server, user := h.cluster.ServerInfo()
	h.respond(req.ID, types.ScanResult{
		StaleResources: stale,
		StaleCount:     len(stale),
		Server:         server,
		User:           user,
	}, "")
}

func (h *Handler) handleClusterCleanup(req types.Request, ctx context.Context) {
	if h.cluster == nil {
		h.respond(req.ID, nil, "cluster client not available — check kubeconfig")
		return
	}

	var params types.CleanupParams
	if err := json.Unmarshal(req.Params, &params); err != nil {
		h.respond(req.ID, nil, fmt.Sprintf("invalid params: %v", err))
		return
	}

	if !params.Confirm {
		h.respond(req.ID, nil, "destructive operation — set confirm=true to proceed")
		return
	}

	results := h.cluster.DeleteResources(ctx, params.Resources)

	deleted := 0
	failed := 0
	for _, v := range results {
		if v == "deleted" {
			deleted++
		} else {
			failed++
		}
	}

	h.respond(req.ID, types.CleanupResult{
		Deleted: deleted,
		Failed:  failed,
		Details: results,
	}, "")
}

func (h *Handler) handleLogParse(req types.Request) {
	var params types.ParseLogParams
	if err := json.Unmarshal(req.Params, &params); err != nil {
		h.respond(req.ID, nil, fmt.Sprintf("invalid params: %v", err))
		return
	}

	result, err := logparser.ParseFile(params.LogPath, params.Keywords)
	if err != nil {
		h.respond(req.ID, nil, fmt.Sprintf("parse failed: %v", err))
		return
	}

	h.respond(req.ID, result, "")
}

func (h *Handler) respond(id int, result any, errMsg string) {
	resp := types.Response{ID: id}
	if errMsg != "" {
		resp.Error = errMsg
	} else {
		resp.Result = result
	}
	if err := h.encoder.Encode(resp); err != nil {
		h.logger.Printf("failed to write response: %v", err)
	}
}
