<p align="center">
  <br>
  <strong>TFA Automation</strong>
  <br>
  <em>Lightweight Test Failure Analysis for teams that ship fast and break things on purpose.</em>
  <br><br>
  <a href="#quick-start">Quick Start</a> &middot;
  <a href="#how-it-works">How It Works</a> &middot;
  <a href="#mcp-tools">MCP Tools</a> &middot;
  <a href="#cli">CLI Reference</a> &middot;
  <a href="#signatures">Signatures</a>
</p>

---

<br>

**TFA Automation** is an MCP server + CLI that automates the tedious parts of test failure analysis. It connects Jenkins, Slack, your OpenShift cluster, and Jira into a single workflow — then lets your LLM (Claude Code, Cursor, or anything that speaks MCP) do the reasoning.

No databases. No daemons. No bundled AI. Just **6 runtime dependencies** and a Go sidecar that makes cluster access and log parsing fast.

<br>

## At a Glance

```
 "analyze build 230 and tell me what's wrong"
                    |
                    v
     ┌──────────────────────────────┐
     │        Your LLM              │
     │   (Claude Code / Cursor)     │
     └──────┬──────────────┬────────┘
            │ MCP (stdio)  │ Terminal
            v              v
    ┌────────────┐  ┌────────────┐
    │ MCP Server │  │    CLI     │
    └─────┬──────┘  └─────┬──────┘
          │    siblings    │
          └───────┬───────┘
                  v
    ┌─────────────────────────────────────────┐
    │             Core Logic                  │
    │                                         │
    │  connectors/    analyzers/   report/    │
    │  ├ jenkins      ├ classifier  ├ jinja2  │
    │  ├ slack        └ mochawesome └ .md.j2  │
    │  ├ cluster                              │
    │  └ jira         signatures/             │
    │                 └ *.yaml                │
    │  core/                                  │
    │  ├ config       ┌───────────────────┐   │
    │  ├ credentials  │    Go Sidecar     │   │
    │  ├ cache        │  ├ client-go      │   │
    │  └ bridge ─────>│  └ aho-corasick   │   │
    │                 └───────────────────┘   │
    └─────────────────────────────────────────┘
```

The MCP server and CLI are **siblings** — both call into core logic, neither wraps the other. The calling LLM is the intelligence layer. TFA just gives it tools and data.

<br>

## Quick Start

### Install

```bash
pip install -e ".[dev]"
```

### Set up credentials

```bash
tfa init
```

This walks you through Jenkins, Slack, and Jira tokens (all stored in your system keychain, never plaintext) and generates the MCP config snippet.

### Connect to your LLM

**Claude Code** — add to `~/.claude/settings.json`:

```json
{
  "mcpServers": {
    "tfa": {
      "command": "tfa",
      "args": ["serve"]
    }
  }
}
```

**Cursor** — add to `.cursor/mcp.json` with the same shape.

That's it. Ask your LLM *"analyze build 230 and tell me what's wrong"* and it will call TFA tools automatically.

<br>

## How It Works

A typical analysis flows through four stages:

```
  Slack message               Jenkins build URL
       │                             │
       v                             v
 ┌───────────┐              ┌────────────────┐
 │  Extract   │              │  Fetch build   │
 │  URLs from │              │  info, console │
 │  message   │              │  log, artifacts│
 └─────┬─────┘              └───────┬────────┘
       │                            │
       └────────────┬───────────────┘
                    v
            ┌───────────────┐
            │  Parse test   │
            │  results from │
            │  mochawesome  │
            └──────┬────────┘
                   v
            ┌───────────────┐     ┌──────────────┐
            │  Classify     │────>│  12 YAML     │
            │  failures     │     │  signatures  │
            └──────┬────────┘     └──────────────┘
                   │
          ┌────────┴────────┐
          v                 v
   ┌────────────┐   ┌──────────────┐
   │  Matched   │   │  Unmatched   │
   │  (known    │   │  (raw text   │
   │  patterns) │   │  → LLM does  │
   │            │   │  reasoning)  │
   └────────────┘   └──────────────┘
```

Known failure patterns (stale resources, FIPS errors, Go template bugs) are classified instantly by the signature library. Everything else is returned as-is for the LLM to reason about — no local model needed.

<br>

## MCP Tools

Nine tools exposed over stdio transport. The LLM picks which to call based on the conversation.

| Tool | What it does | Side effects |
|:-----|:-------------|:-------------|
| `fetch_build` | Fetches Jenkins build info, console log tail, and mochawesome test results | None |
| `classify_failures` | Matches error strings against the YAML signature library | None |
| `check_cluster` | Checks `oc` login status and scans for stale test resources | None |
| `cleanup_cluster` | Deletes stale resources from the cluster | **Destructive** — requires `confirm: true` |
| `fetch_slack_message` | Extracts build/cluster URLs from a Slack permalink | None |
| `trigger_rerun` | Triggers a Jenkins build with specific failing specs | **Creates a build** |
| `draft_jira` | Generates a formatted Jira issue body from classification results | None (text only) |
| `list_signatures` | Lists known failure patterns, optionally filtered by category | None |
| `compare_builds` | Diffs two builds: new failures, resolved, persistent | None |

<br>

## CLI

The CLI wraps the same core logic for terminal use without an LLM.

```bash
# Full analysis pipeline
tfa analyze https://jenkins.example.com/job/grc-ui/230

# Compare against a known-good build
tfa analyze <failing-url> --compare <passing-url>

# Include cluster investigation
tfa analyze <url> --cluster

# Classify only, no side effects
tfa analyze <url> --dry-run

# Clean stale resources (interactive confirmation)
tfa clean --resource-id 1784648406

# Skip confirmation
tfa clean --resource-id 1784648406 --yes

# Browse the signature library
tfa signatures list
tfa signatures list --category environment

# Check credential status
tfa auth

# Generate a report
tfa report <url> --format md
tfa report <url> --format json

# Start MCP server directly
tfa serve
```

<br>

## Go Sidecar

Performance-critical operations run in a Go binary (`tfa-core`) that communicates with Python over stdin/stdout JSON-RPC — the same transport pattern MCP uses.

### What runs in Go

| Component | Why Go | Performance |
|:----------|:-------|:------------|
| **Cluster access** | `client-go` with connection pooling, paginated listing via continue tokens, server-side filtering | Native K8s API, no `oc` subprocess overhead |
| **Log parsing** | Aho-Corasick automaton (trie + failure links) for multi-pattern matching in O(n+z) | **2.5 &mu;s/line**, 1 alloc/match, ~400K lines/sec |

### Graceful fallback

The Go binary is optional. If it's not compiled or not on `PATH`, every operation falls back to the Python implementation:

- Cluster access falls back to `oc` subprocess calls (`shell=False`)
- Log parsing falls back to Python keyword scanning

```python
# This is all a caller needs to do
if bridge.is_available():
    result = bridge.scan_cluster(resource_id)
else:
    result = _find_stale_resources_oc(resource_id)
```

### Building

```bash
# Build for current platform
make build-go

# Cross-compile
cd go && make build-all
```

<br>

## Signatures

The signature library is a set of YAML files that encode known failure patterns from real test runs. The classifier loads them at startup, compiles regex patterns once, and matches in microseconds.

**12 signatures** ship by default across three categories:

| Category | Signatures | Action |
|:---------|:-----------|:-------|
| **Environment** | FIPS bash errors, expired credentials, DNS resolution, cluster unreachable | `ignore` / `investigate` |
| **Stale resources** | Leftover configmaps, policies, placements from prior runs | `cleanup` |
| **Template bugs** | Go template errors, namespace too long, Rego parse errors, heredoc escaping, Cypress timeouts | `code_fix` / `investigate` |

### Signature format

```yaml
- id: stale-configmaps
  name: Stale ConfigMaps
  category: environment
  severity: medium
  patterns:
    - 'configmaps \[.*\d{10}.*\] found but not as specified'
  description: >
    Leftover configmaps from a previous test run are interfering
    with assertions.
  action: cleanup
  resolution: >
    Clean the cluster with: tfa clean --resource-id <current-id>
    Then re-run the failing build.
```

Add your own signatures by dropping a `.yaml` file in `src/tfa/signatures/`.

<br>

## Configuration

Config lives at `~/.config/tfa/config.toml`. Precedence: **CLI flags > env vars > config file > defaults**.

```toml
[jenkins]
base_url = "https://jenkins.example.com"
username = "your-username"

[slack]
# token stored in system keychain via `tfa init`

[jira]
base_url = "https://jira.example.com"

[cluster]
insecure_skip_tls = false

[cache]
enabled = true
ttl_hours = 168  # 7 days
```

### Credentials

All secrets are stored in your **system keychain** (macOS Keychain / GNOME Keyring / Windows Credential Manager) via the `keyring` library. Never in config files.

For CI environments, env vars are supported as a fallback with a warning:

```bash
export TFA_JENKINS_TOKEN="..."
export TFA_SLACK_TOKEN="..."
export TFA_JIRA_TOKEN="..."
```

### Cache

Build data is cached at `~/.cache/tfa/<sha256(build_url)>/`. Completed builds are cached for `ttl_hours`. In-progress builds are never cached.

<br>

## Security

- **No shell injection** — all subprocess calls use `shell=False` with list arguments
- **TLS by default** — `--insecure` flag available, prints a warning to stderr
- **Audit log** — every cluster-mutating operation is logged to `~/.local/share/tfa/audit.log`
- **Destructive guards** — MCP tools that modify state require an explicit `confirm: true` parameter; CLI equivalents prompt interactively or require `--yes`
- **No plaintext secrets** — credentials stored in system keychain, env var fallback logged as warning

<br>

## Project Structure

```
TFA-Automation/
├── src/tfa/
│   ├── core/           # config, credentials, cache, Go bridge
│   ├── connectors/     # jenkins, slack, cluster, jira
│   ├── analyzers/      # mochawesome parser, failure classifier
│   ├── signatures/     # YAML pattern files (data, not code)
│   ├── report/         # jinja2 markdown renderer + templates
│   ├── mcp/            # MCP server (9 tools, stdio transport)
│   └── cli/            # typer CLI (thin wrapper over core)
├── go/
│   ├── cmd/tfa-core/   # sidecar entry point
│   └── internal/
│       ├── bridge/     # stdin/stdout JSON-RPC dispatcher
│       ├── cluster/    # client-go with paginated listing
│       ├── logparser/  # aho-corasick matcher + streaming parser
│       └── types/      # shared request/response types
├── tests/
│   ├── unit/           # 18 Python + 10 Go tests
│   └── fixtures/       # sample logs, mochawesome JSON
├── pyproject.toml      # single source of truth
├── Makefile            # build, test, lint across both languages
└── go/Makefile         # Go-specific targets
```

<br>

## Development

```bash
# Install with dev dependencies
pip install -e ".[dev]"

# Run all tests
make test

# Lint everything
make lint

# Build Go sidecar
make build-go

# Clean build artifacts
make clean
```

### Runtime dependencies

| Package | Purpose |
|:--------|:--------|
| `mcp` | MCP server SDK (stdio transport) |
| `typer[all]` | CLI framework (includes `rich` for tables and spinners) |
| `httpx` | Async HTTP client for Jenkins, Slack, Jira APIs |
| `keyring` | System keychain access for credential storage |
| `jinja2` | Markdown report template rendering |
| `pyyaml` | YAML signature file parsing |

<br>

## License

[Apache 2.0](LICENSE)
