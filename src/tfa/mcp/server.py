"""TFA MCP Server — token-efficient tool design.

Principles applied (research-backed):
  1. Pre-aggregation: strip responses to only what the model needs (94.6% reduction)
  2. Progressive disclosure: summary first, details on demand via build_ref
  3. Memory pointers: large data (logs) stored server-side, accessed by reference
  4. Aho-Corasick pre-filtering: Go parser extracts error lines before LLM sees them
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections import Counter
from typing import Any

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import TextContent, Tool

from tfa.analyzers.classifier import SIGNATURES_DIR, FailureClassifier
from tfa.analyzers.guardrails import validate_signature
from tfa.analyzers.mochawesome import MochawesomeReport, parse_from_json
from tfa.connectors import cluster, jenkins, jira, slack
from tfa.core import cache
from tfa.core.config import USER_SIGNATURES_DIR, load_config

logger = logging.getLogger(__name__)

server = Server("tfa-automation")
config = load_config()
classifier = FailureClassifier(signature_dirs=[USER_SIGNATURES_DIR, SIGNATURES_DIR])


def _text(data: Any) -> list[TextContent]:
    if isinstance(data, str):
        return [TextContent(type="text", text=data)]
    return [TextContent(type="text", text=json.dumps(data, indent=2, default=str))]


@server.list_tools()
async def list_tools() -> list[Tool]:
    return [
        Tool(
            name="fetch_build",
            description=(
                "Fetch and analyze a Jenkins build. Returns a compact summary with "
                "test counts, failing test names, classification counts, and a build_ref "
                "for follow-up detail requests. Does NOT return raw logs."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "build_url": {
                        "type": "string",
                        "description": "Full Jenkins build URL",
                    },
                },
                "required": ["build_url"],
            },
        ),
        Tool(
            name="get_failure_detail",
            description=(
                "Get full details for a specific failing test. Use after fetch_build "
                "to investigate individual failures. Returns error message, stack trace, "
                "matched signature, and surrounding log context."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "build_ref": {
                        "type": "string",
                        "description": "Build reference from fetch_build response",
                    },
                    "test_name": {
                        "type": "string",
                        "description": "Full test title from the failing_tests list",
                    },
                },
                "required": ["build_ref", "test_name"],
            },
        ),
        Tool(
            name="get_log_lines",
            description=(
                "Get filtered log lines from a build. Returns only lines matching "
                "a keyword filter, or a specific line range. Use when the summary "
                "from fetch_build isn't enough to diagnose the issue."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "build_ref": {
                        "type": "string",
                        "description": "Build reference from fetch_build response",
                    },
                    "filter": {
                        "type": "string",
                        "description": "Keyword to filter lines (e.g. 'error', 'timeout')",
                    },
                    "line_start": {
                        "type": "integer",
                        "description": "Start line number (1-indexed)",
                    },
                    "line_end": {
                        "type": "integer",
                        "description": "End line number (inclusive)",
                    },
                },
                "required": ["build_ref"],
            },
        ),
        Tool(
            name="classify_failures",
            description=(
                "Run the signature library against error strings. Returns classified "
                "(matched known patterns) and unclassified (for LLM reasoning)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "errors": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "List of error messages to classify",
                    },
                },
                "required": ["errors"],
            },
        ),
        Tool(
            name="check_cluster",
            description=(
                "Check oc login status and count stale test resources by kind. "
                "Returns a summary with counts, not full resource listings."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "resource_id": {
                        "type": "string",
                        "description": "Current RESOURCE_ID to exclude from stale detection",
                        "default": "",
                    },
                },
            },
        ),
        Tool(
            name="cleanup_cluster",
            description=(
                "Delete stale test resources from the cluster. "
                "DESTRUCTIVE — requires confirm=true."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "resource_id": {
                        "type": "string",
                        "description": "Current RESOURCE_ID — resources with this ID are preserved",
                    },
                    "confirm": {
                        "type": "boolean",
                        "description": "Must be true to proceed with deletion",
                    },
                },
                "required": ["resource_id", "confirm"],
            },
        ),
        Tool(
            name="fetch_slack_message",
            description=(
                "Extract Jenkins build URLs and cluster URLs from a Slack permalink."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "slack_link": {
                        "type": "string",
                        "description": "Slack message permalink",
                    },
                },
                "required": ["slack_link"],
            },
        ),
        Tool(
            name="trigger_rerun",
            description=(
                "Trigger a Jenkins build. CREATES A BUILD — use with intention."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "job_url": {
                        "type": "string",
                        "description": "Jenkins job URL (not build URL)",
                    },
                    "test_specs": {
                        "type": "string",
                        "description": "Comma-separated spec file paths to re-run",
                    },
                    "parameters": {
                        "type": "object",
                        "description": "Additional Jenkins build parameters",
                        "additionalProperties": {"type": "string"},
                    },
                },
                "required": ["job_url"],
            },
        ),
        Tool(
            name="draft_jira",
            description=(
                "Generate a Jira issue body from failure data. Returns formatted text only."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "summary": {
                        "type": "string",
                        "description": "Issue title/summary",
                    },
                    "build_url": {
                        "type": "string",
                        "description": "Jenkins build URL for reference",
                    },
                    "failing_specs": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "List of failing spec file names",
                    },
                    "description": {
                        "type": "string",
                        "description": "Additional context or error details",
                    },
                    "classification": {
                        "type": "string",
                        "description": "Failure category (environment, code_bug, etc.)",
                    },
                },
                "required": ["summary", "build_url", "failing_specs"],
            },
        ),
        Tool(
            name="list_signatures",
            description="List known failure signatures from the pattern library.",
            inputSchema={
                "type": "object",
                "properties": {
                    "category": {
                        "type": "string",
                        "description": "Filter by category (environment, code_bug, config, infra)",
                    },
                },
            },
        ),
        Tool(
            name="compare_builds",
            description=(
                "Compare two builds: new, resolved, and persistent failures."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "failing_build_url": {
                        "type": "string",
                        "description": "URL of the failing build",
                    },
                    "passing_build_url": {
                        "type": "string",
                        "description": "URL of the passing/reference build",
                    },
                },
                "required": ["failing_build_url", "passing_build_url"],
            },
        ),
        Tool(
            name="propose_signature",
            description=(
                "Propose a new failure signature from an unclassified error. "
                "Validates via guardrails (regex, breadth, specificity, duplicates) "
                "and saves to the user signature library if all checks pass."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "error": {
                        "type": "string",
                        "description": "The original unclassified error string",
                    },
                    "id": {
                        "type": "string",
                        "description": "Unique kebab-case ID (e.g. 'api-v1-removed')",
                    },
                    "name": {
                        "type": "string",
                        "description": "Human-readable signature name",
                    },
                    "category": {
                        "type": "string",
                        "description": "environment|code_bug|infra|version|config|flaky",
                    },
                    "severity": {
                        "type": "string",
                        "description": "One of: low, medium, high",
                    },
                    "action": {
                        "type": "string",
                        "description": "One of: ignore, investigate, cleanup, code_fix",
                    },
                    "pattern": {
                        "type": "string",
                        "description": "Regex pattern (case-insensitive, min 15 literal chars)",
                    },
                    "description": {
                        "type": "string",
                        "description": "What this failure means",
                    },
                    "resolution": {
                        "type": "string",
                        "description": "How to fix or investigate this failure",
                    },
                },
                "required": ["error", "id", "name", "category", "action", "pattern"],
            },
        ),
        Tool(
            name="manage_signatures",
            description=(
                "Manage user-created signatures: list, test a pattern, or delete."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "description": "One of: list, test, delete",
                    },
                    "id": {
                        "type": "string",
                        "description": "Signature ID (for delete)",
                    },
                    "pattern": {
                        "type": "string",
                        "description": "Regex pattern to test (for test action)",
                    },
                    "test_strings": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Strings to test the pattern against",
                    },
                },
                "required": ["action"],
            },
        ),
        Tool(
            name="resolve_ticket",
            description=(
                "Record a Jira ticket, owning team, and solution against "
                "a build. Links the analysis to a ticket for tracking."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "build_ref": {
                        "type": "string",
                        "description": "Build ref from fetch_build",
                    },
                    "jira_key": {
                        "type": "string",
                        "description": "Jira ticket key (e.g. GRC-1234)",
                    },
                    "team": {
                        "type": "string",
                        "description": (
                            "Owning team — auto-assigned from signature "
                            "category if omitted"
                        ),
                    },
                    "solution": {
                        "type": "string",
                        "description": "What was done to resolve (free text)",
                    },
                },
                "required": ["build_ref", "jira_key"],
            },
        ),
        Tool(
            name="get_team_stats",
            description=(
                "Get resolution stats by team: total resolutions, "
                "unique tickets, from the history database."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "days": {
                        "type": "integer",
                        "description": "Look back N days (default 30)",
                    },
                },
            },
        ),
        Tool(
            name="find_regression",
            description=(
                "Walk build history to find when a test started failing. "
                "Returns the transition build and suspect commits."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "job_url": {
                        "type": "string",
                        "description": "Jenkins job URL (not build URL)",
                    },
                    "test_name": {
                        "type": "string",
                        "description": "Full test title to trace",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Max builds to check (default 20)",
                    },
                },
                "required": ["job_url", "test_name"],
            },
        ),
        Tool(
            name="get_trends",
            description=(
                "Get failure trends from analysis history: "
                "top failures, flaky tests, build stats over time."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "job_name": {
                        "type": "string",
                        "description": "Filter by job name (optional)",
                    },
                    "days": {
                        "type": "integer",
                        "description": "Look back N days (default 30)",
                    },
                    "top": {
                        "type": "integer",
                        "description": "Top N failures (default 10)",
                    },
                    "include_flaky": {
                        "type": "boolean",
                        "description": "Include flaky test detection",
                    },
                },
            },
        ),
    ]


@server.call_tool()
async def call_tool(name: str, arguments: dict[str, Any]) -> list[TextContent]:
    try:
        match name:
            case "fetch_build":
                return await _handle_fetch_build(arguments)
            case "get_failure_detail":
                return _handle_get_failure_detail(arguments)
            case "get_log_lines":
                return _handle_get_log_lines(arguments)
            case "classify_failures":
                return _handle_classify(arguments)
            case "check_cluster":
                return await _handle_check_cluster(arguments)
            case "cleanup_cluster":
                return await _handle_cleanup_cluster(arguments)
            case "fetch_slack_message":
                return await _handle_fetch_slack(arguments)
            case "trigger_rerun":
                return await _handle_trigger_rerun(arguments)
            case "draft_jira":
                return _handle_draft_jira(arguments)
            case "list_signatures":
                return _handle_list_signatures(arguments)
            case "compare_builds":
                return await _handle_compare_builds(arguments)
            case "propose_signature":
                return _handle_propose_signature(arguments)
            case "manage_signatures":
                return _handle_manage_signatures(arguments)
            case "resolve_ticket":
                return await _handle_resolve_ticket(arguments)
            case "get_team_stats":
                return await _handle_get_team_stats(arguments)
            case "find_regression":
                return await _handle_find_regression(arguments)
            case "get_trends":
                return await _handle_get_trends(arguments)
            case _:
                return _text({"error": f"Unknown tool: {name}"})
    except Exception:
        logger.exception("Tool '%s' failed", name)
        return _text({"error": "Internal error — check server logs", "tool": name})


# ---------------------------------------------------------------------------
# fetch_build — compact summary with build_ref for follow-up
# ---------------------------------------------------------------------------

async def _handle_fetch_build(args: dict[str, Any]) -> list[TextContent]:
    build_url = args["build_url"]

    build_info = await asyncio.to_thread(jenkins.fetch_build_info, build_url, config)
    console_log = await asyncio.to_thread(jenkins.fetch_console_log, build_url, config)

    # Cache the console log for follow-up get_log_lines calls
    cache.store(build_url, "console.log", console_log, complete=not build_info.building)

    # Parse mochawesome if available
    mochawesome: MochawesomeReport | None = None
    for artifact in build_info.artifacts:
        if "mochawesome" in artifact and artifact.endswith(".json"):
            raw = await asyncio.to_thread(
                jenkins.fetch_artifact, build_url, artifact, config,
            )
            mochawesome = parse_from_json(raw)
            cache.store(build_url, "mochawesome.json", raw)
            break

    # Pre-classify failures
    errors: list[str] = []
    failing_tests: list[str] = []
    if mochawesome:
        errors = [f.error_message for f in mochawesome.failures]
        failing_tests = [f.full_title for f in mochawesome.failures]

    classification = classifier.classify(errors) if errors else None

    # Cache the full analysis for follow-up detail requests
    analysis: dict[str, Any] = {
        "build_url": build_url,
        "build_number": build_info.number,
        "result": build_info.result,
        "total_tests": mochawesome.total if mochawesome else 0,
        "passed": mochawesome.passed if mochawesome else 0,
        "failed": mochawesome.failed if mochawesome else 0,
        "console_log_lines": console_log.count("\n") + 1,
    }
    if mochawesome:
        analysis["failures"] = [
            {
                "full_title": f.full_title,
                "spec_file": f.spec_file,
                "error_message": f.error_message,
                "stack_trace": f.stack_trace or "",
            }
            for f in mochawesome.failures
        ]
    if classification:
        analysis["classification"] = {
            "matched": [
                {
                    "error": m.error[:500],
                    "signature_id": m.signature.id,
                    "signature_name": m.signature.name,
                    "category": m.signature.category,
                    "action": m.signature.action,
                    "resolution": m.signature.resolution,
                }
                for m in classification.matched
            ],
            "unmatched": classification.unmatched,
        }
    cache.store_analysis(build_url, analysis)

    # Create build_ref for follow-up
    build_ref = cache.create_ref(build_url, build_info.number)

    # Pre-aggregate: count error lines via Go parser or Python fallback
    log_error_count = _count_log_errors(console_log)

    # Build compact summary — ~200 tokens instead of ~5,000+
    result: dict[str, Any] = {
        "build_ref": build_ref,
        "build": {
            "number": build_info.number,
            "result": build_info.result,
            "duration_s": round((build_info.duration_ms or 0) / 1000, 1),
        },
        "log_errors": log_error_count,
    }

    if mochawesome:
        result["tests"] = {
            "total": mochawesome.total,
            "passed": mochawesome.passed,
            "failed": mochawesome.failed,
            "skipped": mochawesome.skipped,
            "pass_rate": mochawesome.pass_rate,
        }
        result["failing_tests"] = failing_tests

    if classification:
        action_counts = Counter(m.signature.action for m in classification.matched)
        result["classification"] = {
            "matched": len(classification.matched),
            "unmatched": len(classification.unmatched),
            "actions": dict(action_counts),
        }

    return _text(result)


# ---------------------------------------------------------------------------
# get_failure_detail — progressive disclosure for individual failures
# ---------------------------------------------------------------------------

def _handle_get_failure_detail(args: dict[str, Any]) -> list[TextContent]:
    build_ref = args["build_ref"]
    test_name = args["test_name"]

    build_url = cache.resolve_ref(build_ref)
    if not build_url:
        return _text({"error": f"Unknown build_ref: {build_ref}"})

    analysis = cache.get_cached(build_url, "analysis.json")
    if not analysis:
        return _text({"error": "Build data not cached — call fetch_build first"})

    # Find the specific failure
    failures = analysis.get("failures", [])
    failure = None
    for f in failures:
        if f["full_title"] == test_name:
            failure = f
            break

    if not failure:
        available = [f["full_title"] for f in failures]
        return _text({"error": f"Test not found: {test_name}", "available": available})

    result: dict[str, Any] = {
        "spec_file": failure["spec_file"],
        "error_message": failure["error_message"][:1000],
        "stack_trace": failure["stack_trace"][:500] if failure["stack_trace"] else None,
    }

    # Find matching signature if classified
    classification = analysis.get("classification", {})
    for m in classification.get("matched", []):
        if m["error"][:200] in failure["error_message"][:200]:
            result["signature"] = {
                "id": m["signature_id"],
                "name": m["signature_name"],
                "action": m["action"],
                "resolution": m["resolution"],
            }
            break

    return _text(result)


# ---------------------------------------------------------------------------
# get_log_lines — memory pointer pattern for log access
# ---------------------------------------------------------------------------

def _handle_get_log_lines(args: dict[str, Any]) -> list[TextContent]:
    build_ref = args["build_ref"]
    keyword_filter = args.get("filter")
    line_start = args.get("line_start")
    line_end = args.get("line_end")

    build_url = cache.resolve_ref(build_ref)
    if not build_url:
        return _text({"error": f"Unknown build_ref: {build_ref}"})

    raw_log = cache.get_cached(build_url, "console.log")
    if not raw_log:
        return _text({"error": "Console log not cached — call fetch_build first"})

    lines = raw_log.splitlines() if isinstance(raw_log, str) else str(raw_log).splitlines()
    total_lines = len(lines)

    if line_start is not None and line_end is not None:
        start = max(0, line_start - 1)
        end = min(total_lines, line_end)
        selected = [
            {"line": i + start + 1, "text": lines[i + start][:500]}
            for i in range(end - start)
        ]
        return _text({
            "lines": selected,
            "total_lines": total_lines,
            "showing": f"lines {line_start}-{line_end}",
        })

    if keyword_filter:
        kw = keyword_filter.lower()
        filtered = [
            {"line": i + 1, "text": lines[i][:500]}
            for i in range(total_lines)
            if kw in lines[i].lower()
        ]
        return _text({
            "lines": filtered[:100],
            "total_lines": total_lines,
            "filtered_count": len(filtered),
            "truncated": len(filtered) > 100,
        })

    return _text({"error": "Provide either 'filter' or 'line_start'/'line_end'"})


# ---------------------------------------------------------------------------
# Existing handlers (mostly unchanged, some pre-aggregated)
# ---------------------------------------------------------------------------

def _handle_classify(args: dict[str, Any]) -> list[TextContent]:
    errors = args["errors"]
    result = classifier.classify(errors)

    return _text({
        "matched": [
            {
                "error": f.error[:500],
                "signature_id": f.signature.id,
                "name": f.signature.name,
                "action": f.signature.action,
                "resolution": f.signature.resolution,
            }
            for f in result.matched
        ],
        "unmatched": result.unmatched,
        "summary": {
            "total": len(errors),
            "classified": len(result.matched),
            "unclassified": len(result.unmatched),
        },
    })


async def _handle_check_cluster(args: dict[str, Any]) -> list[TextContent]:
    status = await asyncio.to_thread(cluster.check_login)
    resource_id = args.get("resource_id", "")

    result: dict[str, Any] = {
        "login": {
            "logged_in": status.logged_in,
            "server": status.server,
            "user": status.user,
        },
    }

    if status.error:
        result["login"]["error"] = status.error

    if status.logged_in and resource_id:
        stale = await asyncio.to_thread(
            cluster.find_stale_resources, resource_id,
        )
        kind_counts = Counter(r.kind for r in stale)
        result["stale_summary"] = dict(kind_counts)
        result["stale_total"] = len(stale)
        if stale:
            result["message"] = (
                f"{len(stale)} stale resources — use cleanup_cluster to remove"
            )
        else:
            result["message"] = "No stale resources found"

    return _text(result)


async def _handle_cleanup_cluster(args: dict[str, Any]) -> list[TextContent]:
    if not args.get("confirm"):
        return _text({
            "error": "Destructive operation — set confirm=true to proceed",
        })

    resource_id = args["resource_id"]
    stale = await asyncio.to_thread(
        cluster.find_stale_resources, resource_id,
    )

    if not stale:
        return _text({"message": "No stale resources found", "deleted": 0})

    results = await asyncio.to_thread(cluster.delete_resources, stale)
    deleted = sum(1 for v in results.values() if v == "deleted")
    failed = sum(1 for v in results.values() if v != "deleted")
    return _text({"deleted": deleted, "failed": failed, "details": results})


async def _handle_fetch_slack(args: dict[str, Any]) -> list[TextContent]:
    msg = await slack.fetch_message(args["slack_link"])
    if not msg:
        return _text({"error": "Could not fetch Slack message"})

    return _text({
        "build_urls": msg.build_urls,
        "cluster_urls": msg.cluster_urls,
        "text": msg.text[:2000],
        "user": msg.user,
    })


async def _handle_trigger_rerun(args: dict[str, Any]) -> list[TextContent]:
    job_url = args["job_url"]
    params = args.get("parameters", {})
    if test_specs := args.get("test_specs"):
        params["TEST_SPEC"] = test_specs

    location = await asyncio.to_thread(jenkins.trigger_build, job_url, config, params)
    return _text({"triggered": True, "queue_url": location})


def _handle_draft_jira(args: dict[str, Any]) -> list[TextContent]:
    issue = jira.draft_issue(
        summary=args["summary"],
        description=args.get("description", ""),
        build_url=args["build_url"],
        failing_specs=args["failing_specs"],
        classification=args.get("classification", "unknown"),
    )
    return _text({
        "summary": issue.summary,
        "description": issue.description,
        "labels": issue.labels,
    })


def _handle_list_signatures(args: dict[str, Any]) -> list[TextContent]:
    category = args.get("category")
    sigs = classifier.list_signatures(category)
    return _text({"signatures": sigs, "count": len(sigs)})


async def _handle_compare_builds(args: dict[str, Any]) -> list[TextContent]:
    failing_url = args["failing_build_url"]
    passing_url = args["passing_build_url"]

    failing_info = await asyncio.to_thread(
        jenkins.fetch_build_info, failing_url, config,
    )
    passing_info = await asyncio.to_thread(
        jenkins.fetch_build_info, passing_url, config,
    )

    failing_mochawesome = None
    passing_mochawesome = None

    for artifact in failing_info.artifacts:
        if "mochawesome" in artifact and artifact.endswith(".json"):
            raw = await asyncio.to_thread(
                jenkins.fetch_artifact, failing_url, artifact, config,
            )
            failing_mochawesome = parse_from_json(raw)
            break

    for artifact in passing_info.artifacts:
        if "mochawesome" in artifact and artifact.endswith(".json"):
            raw = await asyncio.to_thread(
                jenkins.fetch_artifact, passing_url, artifact, config,
            )
            passing_mochawesome = parse_from_json(raw)
            break

    if not failing_mochawesome or not passing_mochawesome:
        return _text({"error": "Could not fetch test reports for both builds"})

    failing_titles = {f.full_title for f in failing_mochawesome.failures}
    passing_titles = {f.full_title for f in passing_mochawesome.failures}

    return _text({
        "new_failures": sorted(failing_titles - passing_titles),
        "resolved": sorted(passing_titles - failing_titles),
        "persistent": sorted(failing_titles & passing_titles),
        "failing_build": {"failed": failing_mochawesome.failed, "total": failing_mochawesome.total},
        "passing_build": {"failed": passing_mochawesome.failed, "total": passing_mochawesome.total},
    })


# ---------------------------------------------------------------------------
# propose_signature — feedback loop with guardrails
# ---------------------------------------------------------------------------

def _handle_propose_signature(args: dict[str, Any]) -> list[TextContent]:
    global classifier

    proposed = {
        "id": args["id"],
        "name": args["name"],
        "category": args["category"],
        "action": args["action"],
        "pattern": args["pattern"],
        "severity": args.get("severity", "medium"),
        "description": args.get("description", ""),
        "resolution": args.get("resolution", ""),
    }

    result = validate_signature(
        proposed=proposed,
        existing_signatures=classifier.signatures,
        error_string=args.get("error"),
    )

    if not result.passed:
        return _text({
            "saved": False,
            "reason": result.failure_reason,
            "checks": result.to_dict()["checks"],
        })

    import yaml

    sig_entry = [{
        "id": proposed["id"],
        "name": proposed["name"],
        "category": proposed["category"],
        "severity": proposed["severity"],
        "patterns": [proposed["pattern"]],
        "description": proposed["description"],
        "action": proposed["action"],
        "resolution": proposed["resolution"],
    }]

    USER_SIGNATURES_DIR.mkdir(parents=True, exist_ok=True)
    sig_file = USER_SIGNATURES_DIR / f"user_{proposed['id']}.yaml"
    sig_file.write_text(yaml.dump(sig_entry, default_flow_style=False, sort_keys=False))

    classifier = FailureClassifier(signature_dirs=[USER_SIGNATURES_DIR, SIGNATURES_DIR])

    return _text({
        "saved": True,
        "file": str(sig_file),
        "signature_id": proposed["id"],
        "guardrails_passed": [c.name for c in result.checks if c.passed],
    })


# ---------------------------------------------------------------------------
# manage_signatures — list, test, delete user signatures
# ---------------------------------------------------------------------------

def _handle_manage_signatures(args: dict[str, Any]) -> list[TextContent]:
    global classifier
    action = args["action"]

    if action == "list":
        user_sigs = [s for s in classifier.list_signatures() if s.get("source") == "user"]
        return _text({"user_signatures": user_sigs, "count": len(user_sigs)})

    elif action == "test":
        import re
        pattern = args.get("pattern", "")
        test_strings = args.get("test_strings", [])
        if not pattern:
            return _text({"error": "Provide a pattern to test"})
        try:
            compiled = re.compile(pattern, re.IGNORECASE)
        except re.error as e:
            return _text({"error": f"Invalid regex: {e}"})

        results = [
            {"string": s, "matches": bool(compiled.search(s))}
            for s in test_strings
        ]
        return _text({"pattern": pattern, "results": results})

    elif action == "delete":
        sig_id = args.get("id", "")
        if not sig_id:
            return _text({"error": "Provide an id to delete"})

        sig_file = USER_SIGNATURES_DIR / f"user_{sig_id}.yaml"
        if not sig_file.exists():
            return _text({
                "error": f"User signature '{sig_id}' not found",
                "hint": "Only user-created signatures can be deleted, not built-in ones",
            })

        sig_file.unlink()
        classifier = FailureClassifier(signature_dirs=[USER_SIGNATURES_DIR, SIGNATURES_DIR])
        return _text({"deleted": True, "id": sig_id})

    return _text({"error": f"Unknown action: {action}. Use: list, test, delete"})


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _count_log_errors(console_log: str) -> int:
    keywords = ["error", "fail", "assert", "timeout", "violation", "fatal", "panic"]
    count = 0
    for line in console_log.splitlines():
        lower = line.lower()
        if any(kw in lower for kw in keywords):
            count += 1
    return count


async def _handle_resolve_ticket(args: dict[str, Any]) -> list[TextContent]:
    from tfa.core.history import HistoryDB

    build_ref = args["build_ref"]
    jira_key = args["jira_key"]
    team = args.get("team")
    solution = args.get("solution")

    build_url = cache.resolve_ref(build_ref)
    if not build_url:
        return _text({"error": f"Unknown build_ref: {build_ref}"})

    def _resolve() -> dict[str, Any]:
        with HistoryDB() as db:
            build_id = db.get_build_id_by_url(build_url)
            if not build_id:
                return {"error": "Build not found in history — run fetch_build first"}

            resolved_team = team
            if not resolved_team:
                top = db.get_top_failures(days=9999, limit=1)
                category = top[0].get("category") if top else None
                resolved_team = config.team_map.get(category or "", "unknown")

            db.record_resolution(build_id, jira_key, resolved_team, solution)
            return {
                "resolved": True,
                "jira_key": jira_key,
                "team": resolved_team,
                "solution": solution,
                "build_url": build_url,
            }

    return _text(await asyncio.to_thread(_resolve))


async def _handle_get_team_stats(args: dict[str, Any]) -> list[TextContent]:
    from tfa.core.history import HistoryDB

    days = args.get("days", 30)

    def _query() -> dict[str, Any]:
        with HistoryDB() as db:
            return {
                "team_stats": db.get_team_stats(days=days),
                "resolutions": db.get_resolutions(days=days),
            }

    return _text(await asyncio.to_thread(_query))


async def _handle_find_regression(args: dict[str, Any]) -> list[TextContent]:
    from tfa.analyzers.regression import find_regression

    job_url = args["job_url"]
    test_name = args["test_name"]
    limit = args.get("limit", 20)

    result = await asyncio.to_thread(find_regression, job_url, test_name, config, limit)
    if not result:
        return _text({"error": "Could not determine regression point", "test_name": test_name})

    resp: dict[str, Any] = {
        "test_name": result.test_name,
        "first_failing_build": result.first_failing_build,
        "first_failing_url": result.first_failing_url,
        "last_passing_build": result.last_passing_build,
        "last_passing_url": result.last_passing_url,
        "builds_checked": result.builds_checked,
        "still_failing": result.still_failing,
    }
    if result.suspect_changes:
        resp["suspect_changes"] = [
            {
                "commit": c.commit_id,
                "author": c.author,
                "message": c.message,
            }
            for c in result.suspect_changes
        ]
    return _text(resp)


async def _handle_get_trends(args: dict[str, Any]) -> list[TextContent]:
    def _query() -> dict[str, Any]:
        from tfa.core.history import HistoryDB

        with HistoryDB() as db:
            result: dict[str, Any] = {
                "top_failures": db.get_top_failures(
                    job_name=job_name, days=days, limit=top,
                ),
                "trends": db.get_failure_trends(
                    job_name=job_name, days=days,
                ),
                "build_count": db.get_build_count(
                    job_name=job_name, days=days,
                ),
            }
            if include_flaky:
                result["flaky_tests"] = db.get_flaky_tests(
                    job_name=job_name, days=days,
                )
        return result

    job_name = args.get("job_name")
    days = args.get("days", 30)
    top = args.get("top", 10)
    include_flaky = args.get("include_flaky", False)

    result = await asyncio.to_thread(_query)
    return _text(result)


def main() -> None:
    asyncio.run(_run())


async def _run() -> None:
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


if __name__ == "__main__":
    main()
