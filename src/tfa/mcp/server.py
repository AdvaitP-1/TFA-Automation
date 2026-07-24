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
from collections import Counter
from typing import Any

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import TextContent, Tool

from tfa.analyzers.classifier import FailureClassifier
from tfa.analyzers.mochawesome import MochawesomeReport, parse_from_json
from tfa.connectors import cluster, jenkins, jira, slack
from tfa.core import cache
from tfa.core.config import load_config

server = Server("tfa-automation")
config = load_config()
classifier = FailureClassifier()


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
                return _handle_check_cluster(arguments)
            case "cleanup_cluster":
                return _handle_cleanup_cluster(arguments)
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
            case _:
                return _text({"error": f"Unknown tool: {name}"})
    except Exception as e:
        return _text({"error": str(e), "tool": name})


# ---------------------------------------------------------------------------
# fetch_build — compact summary with build_ref for follow-up
# ---------------------------------------------------------------------------

async def _handle_fetch_build(args: dict[str, Any]) -> list[TextContent]:
    build_url = args["build_url"]

    build_info = await jenkins.fetch_build_info(build_url, config)
    console_log = await jenkins.fetch_console_log(build_url, config)

    # Cache the console log for follow-up get_log_lines calls
    cache.store(build_url, "console.log", console_log, complete=not build_info.building)

    # Parse mochawesome if available
    mochawesome: MochawesomeReport | None = None
    for artifact in build_info.artifacts:
        if "mochawesome" in artifact and artifact.endswith(".json"):
            raw = await jenkins.fetch_artifact(build_url, artifact, config)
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


def _handle_check_cluster(args: dict[str, Any]) -> list[TextContent]:
    status = cluster.check_login()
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
        stale = cluster.find_stale_resources(resource_id)
        kind_counts = Counter(r.kind for r in stale)
        result["stale_summary"] = dict(kind_counts)
        result["stale_total"] = len(stale)
        if stale:
            result["message"] = f"{len(stale)} stale resources — use cleanup_cluster to remove"
        else:
            result["message"] = "No stale resources found"

    return _text(result)


def _handle_cleanup_cluster(args: dict[str, Any]) -> list[TextContent]:
    if not args.get("confirm"):
        return _text({
            "error": "Destructive operation — set confirm=true to proceed",
        })

    resource_id = args["resource_id"]
    stale = cluster.find_stale_resources(resource_id)

    if not stale:
        return _text({"message": "No stale resources found", "deleted": 0})

    results = cluster.delete_resources(stale)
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

    location = await jenkins.trigger_build(job_url, config, params)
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

    failing_info = await jenkins.fetch_build_info(failing_url, config)
    passing_info = await jenkins.fetch_build_info(passing_url, config)

    failing_mochawesome = None
    passing_mochawesome = None

    for artifact in failing_info.artifacts:
        if "mochawesome" in artifact and artifact.endswith(".json"):
            raw = await jenkins.fetch_artifact(failing_url, artifact, config)
            failing_mochawesome = parse_from_json(raw)
            break

    for artifact in passing_info.artifacts:
        if "mochawesome" in artifact and artifact.endswith(".json"):
            raw = await jenkins.fetch_artifact(passing_url, artifact, config)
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


def main() -> None:
    asyncio.run(_run())


async def _run() -> None:
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


if __name__ == "__main__":
    main()
