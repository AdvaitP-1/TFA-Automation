package types

import "encoding/json"

// Request is the JSON-RPC request from Python to Go over stdin.
type Request struct {
	Method string          `json:"method"`
	ID     int             `json:"id"`
	Params json.RawMessage `json:"params,omitempty"`
}

// Response is the JSON-RPC response from Go to Python over stdout.
type Response struct {
	ID     int    `json:"id"`
	Result any    `json:"result,omitempty"`
	Error  string `json:"error,omitempty"`
}

// ClusterResource represents a Kubernetes resource found on the cluster.
type ClusterResource struct {
	Kind      string            `json:"kind"`
	Name      string            `json:"name"`
	Namespace string            `json:"namespace"`
	Labels    map[string]string `json:"labels,omitempty"`
	Age       string            `json:"age"`
}

// ScanParams are parameters for the cluster.scan method.
type ScanParams struct {
	ResourceID string   `json:"resource_id"`
	Namespaces []string `json:"namespaces,omitempty"`
	Kinds      []string `json:"kinds,omitempty"`
}

// ScanResult is the response from cluster.scan.
type ScanResult struct {
	StaleResources []ClusterResource `json:"stale_resources"`
	StaleCount     int               `json:"stale_count"`
	Server         string            `json:"server"`
	User           string            `json:"user"`
}

// CleanupParams are parameters for the cluster.cleanup method.
type CleanupParams struct {
	Resources []ClusterResource `json:"resources"`
	Confirm   bool              `json:"confirm"`
}

// CleanupResult is the response from cluster.cleanup.
type CleanupResult struct {
	Deleted int               `json:"deleted"`
	Failed  int               `json:"failed"`
	Details map[string]string `json:"details"`
}

// ParseLogParams are parameters for the logparser.parse method.
type ParseLogParams struct {
	LogPath  string   `json:"log_path"`
	Keywords []string `json:"keywords"`
}

// LogMatch represents a single matched line from log parsing.
type LogMatch struct {
	Line       int      `json:"line"`
	Text       string   `json:"text"`
	Keyword    string   `json:"keyword"`
	Confidence string   `json:"confidence"`
	Context    []string `json:"context,omitempty"`
}

// ParseLogResult is the response from logparser.parse.
type ParseLogResult struct {
	Matches    []LogMatch `json:"matches"`
	TotalLines int        `json:"total_lines"`
	MatchCount int        `json:"match_count"`
	BytesRead  int64      `json:"bytes_read"`
}

// HealthResult is the response from core.health.
type HealthResult struct {
	Status  string `json:"status"`
	Version string `json:"version"`
	Cluster bool   `json:"cluster_available"`
}
