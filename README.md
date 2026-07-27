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

**TFA Automation** is an MCP server + CLI that automates the tedious parts of test failure analysis. It connects Jenkins, Slack, your OpenShift cluster, and Jira into a single workflow which lets your LLM (Claude Code, Cursor, or anything that speaks MCP) do the reasoning.

No daemons. No bundled AI. Just **6 runtime dependencies**, a local SQLite history database, and a Go sidecar that makes cluster access and log parsing fast.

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
    │  ├ slack        ├ mochawesome └ .md.j2  │
    │  ├ cluster      └ regression            │
    │  └ jira                                 │
    │                 signatures/             │
    │  core/          └ 7 YAML files          │
    │  ├ config                               │
    │  ├ credentials  ┌───────────────────┐   │
    │  ├ cache        │    Go Sidecar     │   │
    │  ├ history(db)  │  ├ client-go      │   │
    │  └ bridge ─────>│  └ aho-corasick   │   │
    │                 └───────────────────┘   │
    │  webhook/                               │
    │  └ server (starlette)                   │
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
            │  Classify     │────>│  39 YAML     │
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

## Token-Saving Architecture

TFA reduces per-analysis token cost by **99.9%+** compared to sending raw build data to the LLM. A typical analysis uses ~2,400 tokens in MCP responses instead of ~900,000+ tokens of raw console logs, test reports, and metadata. Four independent, composable layers make this possible.

### Tiered Classification

```
  ┌─────────────────────────────────────────────────┐
  │ Tier 1: YAML Signature Match                    │  0 LLM tokens
  │ 143 regex patterns, compiled once at startup    │  60-80% of errors
  │ Returns: signature ID, action, resolution       │
  └──────────────────────┬──────────────────────────┘
                         │ unmatched
  ┌──────────────────────v──────────────────────────┐
  │ Tier 2: Aho-Corasick Pre-Filtered Context       │  ~3,000 tokens
  │ Go sidecar extracts error lines + 3-line context│  15-30% of errors
  │ From 30K lines → 100-200 matched lines          │
  └──────────────────────┬──────────────────────────┘
                         │ still unknown
  ┌──────────────────────v──────────────────────────┐
  │ Tier 3: Full LLM Reasoning                      │  ~300 tokens
  │ Error message + stack trace for one test         │  5-10% of errors
  └─────────────────────────────────────────────────┘
```

For a build with 10 failures: 7 match Tier 1 (classified inside `fetch_build` — 0 extra tokens), 2 need log context via `get_log_lines` (~3,000 tokens), 1 needs full detail via `get_failure_detail` (~160 tokens). Total MCP response: ~200 (fetch_build) + ~3,000 (log lines) + ~160 (detail) = **~3,360 tokens**. Sending the raw console log alone would be ~800,000 tokens.

### Pre-Aggregation (99.97% reduction)

`fetch_build` fetches three data sources (console log, mochawesome report, build metadata) but returns a compact ~200-token summary instead of raw data:

| Data Source | Raw Size | Raw Tokens (est.) | TFA Summary | Reduction |
|:------------|:---------|:-------------------|:------------|:----------|
| Console log (30K lines) | ~2.4 MB | ~800,000 | ~50 | 99.99% |
| Mochawesome report (50 tests) | ~300 KB | ~85,000 | ~80 | 99.9% |
| Build metadata | ~2 KB | ~570 | ~70 | 87.7% |
| **Total per fetch** | | **~885,000** | **~200** | **99.97%** |

### Progressive Disclosure (build_ref)

`fetch_build` returns a short reference like `b-230-a3f2` instead of the full Jenkins URL (~100 chars). Follow-up tools accept this reference:

- `get_failure_detail(build_ref, test_name)` — full error + stack for one test (~300 tokens)
- `get_log_lines(build_ref, keyword)` — filtered console log lines (~2,000 tokens)

The LLM requests detail only for the tests it wants to investigate, never receives the full report upfront.

### Memory Pointers

Console logs (often 500KB-5MB) are cached at `~/.cache/tfa/<hash>/console.log`. The LLM never receives the raw log — it accesses filtered subsets via `get_log_lines`:

- Keyword search: `get_log_lines(build_ref, keyword="timeout")` → up to 100 matching lines
- Line range: `get_log_lines(build_ref, start=1000, end=1050)` → specific section

Each line is truncated to 500 characters. Without memory pointers, each log query would force the entire log (~390,000 tokens) into the context window.

### Aho-Corasick Pre-Filtering

The Go sidecar implements a trie-based Aho-Corasick automaton that scans logs in O(n+z) time with 19 error keywords. Performance on Apple M1 Pro:

- **2.5 &mu;s per line** — ~400,000 lines/sec
- **1 allocation per match** — pre-allocated result slice
- **Context lines** — 2 before + 1 after each match via ring buffer

A 50,000-line log is processed in ~125ms, yielding 150-300 error-relevant lines (99.4-99.7% reduction) before any data reaches the model.

<br>

## MCP Tools

17 tools exposed over stdio transport. The LLM picks which to call based on the conversation. They're organized into five groups:

### Analysis pipeline (the core flow)

These four tools handle the main analysis workflow. A typical conversation uses `fetch_build` first, then drills into individual failures as needed.

| Tool | What it does | Tokens |
|:-----|:-------------|:-------|
| `fetch_build` | Fetches build info + mochawesome report, classifies all failures, returns compact summary with `build_ref` pointer for follow-up | ~200 |
| `get_failure_detail` | Gets full error, stack trace, and matched signature for **one** specific test (by `build_ref` + test name) | ~160 |
| `get_log_lines` | Returns filtered console log lines from cached log — keyword search or line range (by `build_ref`) | ~3,000 |
| `classify_failures` | Matches a list of error strings against the signature library — standalone, no build context needed | ~100 |

```
fetch_build ──→ compact summary (build_ref)
                    │
        ┌───────────┼───────────┐
        v           v           v
 get_failure_    get_log_    classify_
 detail          lines       failures
 (one test)    (filtered)   (standalone)
```

### History and regression (understanding patterns over time)

These tools answer "is this new?" and "when did it break?" — powered by the SQLite history database and Jenkins build history API.

| Tool | What it does | Side effects |
|:-----|:-------------|:-------------|
| `get_trends` | Top failures, flaky tests, build stats from SQLite history (filterable by job, time range) | None |
| `find_regression` | Walks backward through Jenkins builds to find the pass→fail transition for a specific test, returns suspect commits | None |
| `compare_builds` | Diffs two builds: new failures, resolved, and persistent | None |

### Cluster operations (check and fix the environment)

| Tool | What it does | Side effects |
|:-----|:-------------|:-------------|
| `check_cluster` | Checks `oc` login status and counts stale test resources by kind | None |
| `cleanup_cluster` | Deletes stale resources from the cluster | **Destructive** — requires `confirm: true` |

### Integrations (Slack, Jira, and resolution tracking)

| Tool | What it does | Side effects |
|:-----|:-------------|:-------------|
| `fetch_slack_message` | Extracts Jenkins build URLs and cluster URLs from a Slack permalink | None |
| `resolve_ticket` | Records a Jira ticket key, team, and solution against a build analysis. Auto-assigns team from signature category via `team_map` if not specified | Writes to SQLite |
| `get_team_stats` | Returns team resolution stats (total resolutions, unique tickets) and recent resolutions | None |
| `draft_jira` | Generates a formatted Jira issue body from classification results (text only, does not create) | None |
| `trigger_rerun` | Triggers a Jenkins build with specific failing specs | **Creates a build** |

### Signature management (evolving the pattern library)

| Tool | What it does | Side effects |
|:-----|:-------------|:-------------|
| `list_signatures` | Lists known failure patterns, optionally filtered by category | None |
| `propose_signature` | Proposes a new signature from an unclassified error — runs 8 guardrail checks before saving | Writes to `~/.config/tfa/signatures/` |
| `manage_signatures` | Lists user signatures, tests a regex pattern against sample strings, or deletes a user signature | May delete user signature files |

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

# Analyze a local console log (no Jenkins access needed)
tfa analyze-local /path/to/console.log
tfa analyze-local /path/to/console.log --mochawesome /path/to/report.json
tfa analyze-local /path/to/console.log --no-save  # don't persist errors

# Browse and manage the signature library
tfa signatures list
tfa signatures list --category environment
tfa signatures add --id my-error --name "My Error" --category infra \
  --action investigate --pattern "specific error pattern here"
tfa signatures test --pattern "my pattern" --test "should match" --test "should not"
tfa signatures remove my-error
tfa signatures export --output ./contributed.yaml

# View build analysis history
tfa history --job grc-ui --days 7

# Show top failures and flaky tests
tfa trends --top 10 --flaky

# Find when a test started failing
tfa bisect https://jenkins.example.com/job/grc-ui --test "Suite > test name"

# Record a Jira ticket resolution against a build
tfa resolve <build-url> --ticket GRC-456 --solution "Cleaned stale configmaps"
tfa resolve <build-url> --ticket GRC-456 --team qe-infra  # manual team override

# View resolution stats by team
tfa team-stats --days 30

# Manage cache and database
tfa cache                    # show size
tfa cache --evict            # remove expired entries
tfa cache --prune-db         # prune SQLite history older than 90 days
tfa cache --clear-all        # wipe everything

# Start webhook server for Jenkins build notifications
tfa webhook --port 8765 --secret my-hmac-key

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

**39 signatures** (143 regex patterns) ship by default across seven YAML files and five categories:

| Category | Count | Examples | Action |
|:---------|:------|:---------|:-------|
| **environment** | 11 | FIPS bash, expired creds, DNS, cluster unreachable, stale resources, Go/Node version mismatch, npm peer deps, Cypress runner crash | `ignore` / `investigate` / `cleanup` |
| **code_bug** | 4 | Go template errors, namespace too long, Rego parse, heredoc escaping | `code_fix` |
| **infra** | 9 | Node not ready, image pull failure, etcd timeout, pod evicted, quota exceeded, Cypress timeout | `investigate` |
| **version** | 10 | API removed, deprecated API, operator skew, OLM install failure, image manifest mismatch, OCP version gate, Helm chart, ACM policy framework skew | `code_fix` / `investigate` |
| **config** | 5 | RBAC forbidden, missing secret/namespace, invalid config | `investigate` / `code_fix` |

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

### User signatures

Add your own signatures via CLI (`tfa signatures add`) or let the LLM propose them via the `propose_signature` MCP tool. User signatures are stored at `~/.config/tfa/signatures/` and loaded alongside built-in signatures (user signatures match first for override priority).

All proposed signatures pass through **8 guardrail checks**: required fields, allowed values, regex validity, pattern-matches-error, minimum specificity (15+ literal chars), breadth check (must not match known-good strings), duplicate detection, and ID uniqueness.

Export validated signatures for contribution with `tfa signatures export`.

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

[team_map]
environment = "qe-infra"
infra = "qe-infra"
code_bug = "dev"
version = "dev"
config = "qe"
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
│   ├── core/           # config, credentials, cache, Go bridge, error store
│   ├── connectors/     # jenkins, slack, cluster, jira
│   ├── analyzers/      # classifier, guardrails, mochawesome, console parser
│   ├── signatures/     # 39 signatures (143 patterns) across 7 YAML files
│   ├── report/         # jinja2 markdown renderer + templates
│   ├── mcp/            # MCP server (17 tools, stdio transport)
│   ├── webhook/        # Starlette webhook server for Jenkins notifications
│   └── cli/            # typer CLI (analyze, history, trends, bisect, cache, etc.)
├── go/
│   ├── cmd/tfa-core/   # sidecar entry point
│   └── internal/
│       ├── bridge/     # stdin/stdout JSON-RPC dispatcher
│       ├── cluster/    # client-go with paginated listing
│       ├── logparser/  # aho-corasick matcher + streaming parser
│       └── types/      # shared request/response types
├── tests/
│   ├── unit/           # 111 Python tests + 13 Go tests
│   └── fixtures/       # sample logs, mochawesome JSON
├── appendix/           # LaTeX token economics analysis
├── .claude/agents/     # analyze-failures + review-signatures agents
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
