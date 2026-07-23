"""TFA MCP Server — exposes TFA tools over stdio transport."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import TextContent, Tool

from tfa.analyzers.classifier import FailureClassifier
from tfa.analyzers.mochawesome import parse_from_json
from tfa.connectors import cluster, jenkins, jira, slack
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
                "Fetch Jenkins build info including console log tail and "
                "mochawesome test results. Returns structured failure data."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "build_url": {
                        "type": "string",
                        "description": "Full Jenkins build URL (e.g. https://jenkins.example.com/job/test/123)",
                    },
                    "tail_bytes": {
                        "type": "integer",
                        "description": "Bytes of console log to fetch (default 500000)",
                        "default": 500000,
                    },
                },
                "required": ["build_url"],
            },
        ),
        Tool(
            name="classify_failures",
            description=(
                "Run the signature library against a list of error strings. "
                "Returns classified failures (matched known patterns) and "
                "unclassified failures (raw text for LLM to reason about)."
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
                "Check the current oc login status and scan for stale "
                "test resources on the cluster."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "resource_id": {
                        "type": "string",
                        "description": "Current test RESOURCE_ID to exclude from stale detection",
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
                "Fetch a Slack message by its permalink and extract "
                "Jenkins build URLs and cluster URLs from it."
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
                "Trigger a Jenkins build with specific failing specs. "
                "CREATES A BUILD — use with intention."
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
                "Generate a Jira issue body from failure classification results. "
                "Does not create the issue — just returns formatted text."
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
                "Compare two Jenkins builds to find new failures, "
                "resolved failures, and persistent failures."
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
        if name == "fetch_build":
            return await _handle_fetch_build(arguments)
        elif name == "classify_failures":
            return _handle_classify(arguments)
        elif name == "check_cluster":
            return _handle_check_cluster(arguments)
        elif name == "cleanup_cluster":
            return _handle_cleanup_cluster(arguments)
        elif name == "fetch_slack_message":
            return await _handle_fetch_slack(arguments)
        elif name == "trigger_rerun":
            return await _handle_trigger_rerun(arguments)
        elif name == "draft_jira":
            return _handle_draft_jira(arguments)
        elif name == "list_signatures":
            return _handle_list_signatures(arguments)
        elif name == "compare_builds":
            return await _handle_compare_builds(arguments)
        else:
            return _text({"error": f"Unknown tool: {name}"})
    except Exception as e:
        return _text({"error": str(e), "tool": name})


async def _handle_fetch_build(args: dict[str, Any]) -> list[TextContent]:
    build_url = args["build_url"]
    tail_bytes = args.get("tail_bytes", 500_000)

    build_info = await jenkins.fetch_build_info(build_url, config)
    console_log = await jenkins.fetch_console_log(build_url, config, tail_bytes)

    mochawesome = None
    for artifact in build_info.artifacts:
        if "mochawesome" in artifact and artifact.endswith(".json"):
            raw = await jenkins.fetch_artifact(build_url, artifact, config)
            mochawesome = parse_from_json(raw)
            break

    result: dict[str, Any] = {
        "build": {
            "number": build_info.number,
            "result": build_info.result,
            "building": build_info.building,
            "duration_ms": build_info.duration_ms,
            "artifact_count": len(build_info.artifacts),
        },
        "console_log_tail": console_log[-10000:] if len(console_log) > 10000 else console_log,
        "console_log_bytes": len(console_log),
    }

    if mochawesome:
        result["test_results"] = {
            "total": mochawesome.total,
            "passed": mochawesome.passed,
            "failed": mochawesome.failed,
            "skipped": mochawesome.skipped,
            "pass_rate": mochawesome.pass_rate,
            "failures": [
                {
                    "spec": f.spec_file,
                    "title": f.full_title,
                    "error": f.error_message[:1000],
                }
                for f in mochawesome.failures
            ],
        }

    return _text(result)


def _handle_classify(args: dict[str, Any]) -> list[TextContent]:
    errors = args["errors"]
    result = classifier.classify(errors)

    return _text({
        "matched": [
            {
                "error": f.error[:500],
                "signature_id": f.signature.id,
                "signature_name": f.signature.name,
                "category": f.signature.category,
                "severity": f.signature.severity,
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
            "error": status.error,
        },
    }

    if status.logged_in and resource_id:
        stale = cluster.find_stale_resources(resource_id)
        result["stale_resources"] = [
            {"kind": r.kind, "name": r.name, "namespace": r.namespace}
            for r in stale
        ]
        result["stale_count"] = len(stale)

    return _text(result)


def _handle_cleanup_cluster(args: dict[str, Any]) -> list[TextContent]:
    if not args.get("confirm"):
        return _text({
            "error": "Destructive operation — set confirm=true to proceed",
            "action": "cleanup_cluster",
        })

    resource_id = args["resource_id"]
    stale = cluster.find_stale_resources(resource_id)

    if not stale:
        return _text({"message": "No stale resources found", "deleted": 0})

    results = cluster.delete_resources(stale)
    return _text({
        "deleted": sum(1 for v in results.values() if v == "deleted"),
        "failed": sum(1 for v in results.values() if v != "deleted"),
        "details": results,
    })


async def _handle_fetch_slack(args: dict[str, Any]) -> list[TextContent]:
    msg = await slack.fetch_message(args["slack_link"])
    if not msg:
        return _text({"error": "Could not fetch Slack message — check token and link format"})

    return _text({
        "build_urls": msg.build_urls,
        "cluster_urls": msg.cluster_urls,
        "text": msg.text[:3000],
        "user": msg.user,
        "thread": msg.thread_ts is not None,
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
        return _text({"error": "Could not fetch mochawesome reports for both builds"})

    failing_titles = {f.full_title for f in failing_mochawesome.failures}
    passing_titles = {f.full_title for f in passing_mochawesome.failures}

    new_failures = failing_titles - passing_titles
    resolved = passing_titles - failing_titles
    persistent = failing_titles & passing_titles

    return _text({
        "new_failures": sorted(new_failures),
        "resolved": sorted(resolved),
        "persistent": sorted(persistent),
        "failing_build": {"total": failing_mochawesome.total, "failed": failing_mochawesome.failed},
        "passing_build": {"total": passing_mochawesome.total, "failed": passing_mochawesome.failed},
    })


def main() -> None:
    asyncio.run(_run())


async def _run() -> None:
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


if __name__ == "__main__":
    main()
