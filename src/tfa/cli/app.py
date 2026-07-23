"""TFA CLI — typer commands wrapping core logic."""

from __future__ import annotations

import asyncio
import json

import typer
from rich.console import Console
from rich.table import Table

from tfa import __version__
from tfa.analyzers.classifier import FailureClassifier
from tfa.analyzers.mochawesome import parse_from_json
from tfa.connectors import cluster, jenkins
from tfa.core.config import CONFIG_FILE, ensure_dirs, load_config
from tfa.core.credentials import check_all, set_credential
from tfa.report.renderer import render_report

app = typer.Typer(
    name="tfa",
    help="TFA Automation — Lightweight Test Failure Analysis tool",
    no_args_is_help=True,
)
console = Console()
signatures_app = typer.Typer(help="Manage failure signature library")
app.add_typer(signatures_app, name="signatures")


@app.command()
def init() -> None:
    """Interactive credential setup and MCP config generation."""
    ensure_dirs()
    console.print("[bold]TFA Automation Setup[/bold]\n")

    console.print("Step 1: Jenkins credentials")
    jenkins_url = typer.prompt("Jenkins base URL", default="")
    jenkins_user = typer.prompt("Jenkins username", default="")
    jenkins_token = typer.prompt("Jenkins API token", hide_input=True, default="")

    if jenkins_token:
        set_credential("jenkins_token", jenkins_token)
        console.print("[green]Jenkins token stored in system keychain[/green]")

    console.print("\nStep 2: Slack token (optional)")
    slack_token = typer.prompt("Slack Bot/User token", hide_input=True, default="")
    if slack_token:
        set_credential("slack_token", slack_token)
        console.print("[green]Slack token stored in system keychain[/green]")

    console.print("\nStep 3: Jira token (optional)")
    jira_url = typer.prompt("Jira base URL", default="")
    jira_token = typer.prompt("Jira API token", hide_input=True, default="")
    if jira_token:
        set_credential("jira_token", jira_token)
        console.print("[green]Jira token stored in system keychain[/green]")

    config_content = []
    if jenkins_url:
        config_content.append(f'[jenkins]\nbase_url = "{jenkins_url}"')
        if jenkins_user:
            config_content[-1] += f'\nusername = "{jenkins_user}"'
    if jira_url:
        config_content.append(f'[jira]\nbase_url = "{jira_url}"')

    config_content.append("[cache]\nenabled = true\nttl_hours = 168")

    if config_content:
        CONFIG_FILE.write_text("\n\n".join(config_content) + "\n")
        console.print(f"\n[green]Config written to {CONFIG_FILE}[/green]")

    console.print("\n[bold]MCP Configuration[/bold]")
    console.print("Add this to your Claude Code or Cursor MCP settings:\n")
    mcp_config = {
        "mcpServers": {
            "tfa": {
                "command": "tfa",
                "args": ["serve"],
            }
        }
    }
    console.print_json(json.dumps(mcp_config))
    console.print(
        "\nClaude Code: ~/.claude/settings.json"
        "\nCursor:      .cursor/mcp.json"
    )


@app.command()
def analyze(
    build_url: str = typer.Argument(help="Jenkins build URL to analyze"),
    compare: str | None = typer.Option(None, "--compare", help="Passing build URL to diff against"),
    include_cluster: bool = typer.Option(False, "--cluster", help="Include cluster investigation"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Classify only, no side effects"),
    output_format: str = typer.Option("md", "--format", help="Output format: md or json"),
) -> None:
    """Analyze a Jenkins build — fetch, classify, and report."""
    config = load_config()
    classifier = FailureClassifier()

    with console.status("Fetching build info..."):
        build_info = asyncio.run(jenkins.fetch_build_info(build_url, config))

    console.print(f"Build #{build_info.number} — {build_info.result or 'IN PROGRESS'}")

    with console.status("Fetching console log..."):
        console_log = asyncio.run(jenkins.fetch_console_log(build_url, config))

    mochawesome_report = None
    for artifact in build_info.artifacts:
        if "mochawesome" in artifact and artifact.endswith(".json"):
            with console.status("Fetching mochawesome report..."):
                raw = asyncio.run(jenkins.fetch_artifact(build_url, artifact, config))
                mochawesome_report = parse_from_json(raw)
            break

    if not mochawesome_report:
        console.print("[yellow]No mochawesome report found — using console log only[/yellow]")
        errors = _extract_errors_from_log(console_log)
    else:
        _print_test_summary(mochawesome_report)
        errors = [f.error_message for f in mochawesome_report.failures]

    with console.status("Classifying failures..."):
        classification = classifier.classify(errors)

    _print_classification(classification)

    cluster_status = None
    stale_resources = None
    if include_cluster and not dry_run:
        with console.status("Checking cluster..."):
            cluster_status = cluster.check_login()
            if cluster_status.logged_in:
                stale_resources = cluster.find_stale_resources("")

    if compare:
        with console.status("Comparing builds..."):
            _compare = asyncio.run(_do_compare(build_url, compare, config))
            if _compare:
                console.print("\n[bold]Build Comparison[/bold]")
                console.print(f"  New failures:  {len(_compare.get('new_failures', []))}")
                console.print(f"  Resolved:      {len(_compare.get('resolved', []))}")
                console.print(f"  Persistent:    {len(_compare.get('persistent', []))}")

    if mochawesome_report:
        report_text = render_report(
            build=build_info,
            report=mochawesome_report,
            classification=classification,
            cluster_status=cluster_status,
            stale_resources=stale_resources,
        )
        if output_format == "json":
            console.print_json(json.dumps({
                "build": {"number": build_info.number, "result": build_info.result},
                "matched": len(classification.matched),
                "unmatched": len(classification.unmatched),
            }))
        else:
            console.print(report_text)


@app.command()
def clean(
    cluster_url: str = typer.Argument(
        default="", help="Cluster API URL (uses current context if empty)"
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompt"),
    resource_id: str = typer.Option("", "--resource-id", help="Current RESOURCE_ID to preserve"),
) -> None:
    """Clean stale test resources from a cluster."""
    status = cluster.check_login()
    if not status.logged_in:
        console.print(f"[red]Not logged in: {status.error}[/red]")
        raise typer.Exit(1)

    console.print(f"Connected to {status.server} as {status.user}")

    with console.status("Scanning for stale resources..."):
        stale = cluster.find_stale_resources(resource_id)

    if not stale:
        console.print("[green]No stale resources found[/green]")
        return

    table = Table(title=f"Stale Resources ({len(stale)})")
    table.add_column("Kind")
    table.add_column("Name")
    table.add_column("Namespace")
    for r in stale:
        table.add_row(r.kind, r.name, r.namespace)
    console.print(table)

    if not yes:
        confirmed = typer.confirm(f"Delete {len(stale)} resources?")
        if not confirmed:
            raise typer.Abort()

    with console.status("Deleting resources..."):
        results = cluster.delete_resources(stale)

    deleted = sum(1 for v in results.values() if v == "deleted")
    failed = sum(1 for v in results.values() if v != "deleted")
    console.print(f"[green]Deleted: {deleted}[/green]  [red]Failed: {failed}[/red]")


@app.command()
def serve() -> None:
    """Start the TFA MCP server (stdio transport)."""
    from tfa.mcp.server import main as mcp_main
    mcp_main()


@app.command()
def auth() -> None:
    """Check status of all stored credentials."""
    statuses = check_all()
    table = Table(title="Credential Status")
    table.add_column("Service")
    table.add_column("Status")
    for s in statuses:
        status = "[green]Stored[/green]" if s.stored else "[red]Not set[/red]"
        table.add_row(s.label, status)
    console.print(table)


@app.command()
def report(
    build_url: str = typer.Argument(help="Jenkins build URL"),
    output_format: str = typer.Option("md", "--format", help="Output format: md or json"),
) -> None:
    """Generate a TFA report for a build (uses cached data if available)."""
    analyze(build_url=build_url, output_format=output_format)


@signatures_app.command("list")
def signatures_list(
    category: str | None = typer.Option(None, "--category", "-c", help="Filter by category"),
) -> None:
    """List known failure signatures."""
    classifier = FailureClassifier()
    sigs = classifier.list_signatures(category)

    if not sigs:
        console.print("[yellow]No signatures found[/yellow]")
        return

    table = Table(title=f"Failure Signatures ({len(sigs)})")
    table.add_column("ID")
    table.add_column("Name")
    table.add_column("Category")
    table.add_column("Severity")
    table.add_column("Action")
    for s in sigs:
        table.add_row(s["id"], s["name"], s["category"], s["severity"], s["action"])
    console.print(table)


@signatures_app.command("update")
def signatures_update(
    source: str = typer.Option(
        "https://raw.githubusercontent.com/AdvaitP-1/TFA-Automation/main/src/tfa/signatures",
        help="URL base to fetch updated signature YAML files from",
    ),
) -> None:
    """Pull latest signatures from remote source."""
    console.print(f"[yellow]Signature update not yet implemented — pull from: {source}[/yellow]")


@app.callback(invoke_without_command=True)
def version_callback(
    version: bool = typer.Option(False, "--version", "-v", help="Show version"),
) -> None:
    if version:
        console.print(f"tfa-automation {__version__}")
        raise typer.Exit()


def _extract_errors_from_log(log: str) -> list[str]:
    errors = []
    for line in log.splitlines():
        lower = line.lower()
        if any(kw in lower for kw in ["error", "fail", "assert", "timeout", "violation"]):
            stripped = line.strip()
            if stripped and len(stripped) > 10:
                errors.append(stripped)
    return errors[:50]


def _print_test_summary(report: object) -> None:
    from tfa.analyzers.mochawesome import MochawesomeReport
    if not isinstance(report, MochawesomeReport):
        return
    console.print(f"\n[bold]Test Results:[/bold] {report.passed}/{report.total} passed "
                  f"({report.pass_rate}%) — {report.failed} failed, {report.skipped} skipped")


def _print_classification(classification: object) -> None:
    from tfa.analyzers.classifier import ClassificationResult
    if not isinstance(classification, ClassificationResult):
        return
    console.print(f"\n[bold]Classification:[/bold] {len(classification.matched)} matched, "
                  f"{len(classification.unmatched)} unclassified")
    for f in classification.matched:
        console.print(f"  [{f.signature.severity}] {f.signature.name} → {f.signature.action}")
    for error in classification.unmatched[:5]:
        console.print(f"  [yellow]? {error[:100]}[/yellow]")


async def _do_compare(failing_url: str, passing_url: str, config: object) -> dict | None:
    from tfa.core.config import TFAConfig
    if not isinstance(config, TFAConfig):
        return None
    try:
        failing_info = await jenkins.fetch_build_info(failing_url, config)
        passing_info = await jenkins.fetch_build_info(passing_url, config)

        failing_report = None
        passing_report = None

        for a in failing_info.artifacts:
            if "mochawesome" in a and a.endswith(".json"):
                raw = await jenkins.fetch_artifact(failing_url, a, config)
                failing_report = parse_from_json(raw)
                break
        for a in passing_info.artifacts:
            if "mochawesome" in a and a.endswith(".json"):
                raw = await jenkins.fetch_artifact(passing_url, a, config)
                passing_report = parse_from_json(raw)
                break

        if not failing_report or not passing_report:
            return None

        failing_titles = {f.full_title for f in failing_report.failures}
        passing_titles = {f.full_title for f in passing_report.failures}

        return {
            "new_failures": sorted(failing_titles - passing_titles),
            "resolved": sorted(passing_titles - failing_titles),
            "persistent": sorted(failing_titles & passing_titles),
        }
    except Exception:
        return None
