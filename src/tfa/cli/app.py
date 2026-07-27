"""TFA CLI — typer commands wrapping core logic."""

from __future__ import annotations

import json
import re

import typer
import yaml
from rich.console import Console
from rich.table import Table

from tfa import __version__
from tfa.analyzers.classifier import SIGNATURES_DIR, FailureClassifier
from tfa.analyzers.console_parser import parse_console_log
from tfa.analyzers.guardrails import validate_signature
from tfa.analyzers.mochawesome import parse_from_json
from tfa.connectors import cluster, jenkins
from tfa.core.config import (
    CONFIG_FILE,
    USER_SIGNATURES_DIR,
    ensure_dirs,
    load_config,
)
from tfa.core.credentials import check_all, set_credential
from tfa.core.errors_store import save_errors
from tfa.report.renderer import render_report


def _make_classifier() -> FailureClassifier:
    return FailureClassifier(signature_dirs=[USER_SIGNATURES_DIR, SIGNATURES_DIR])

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
    classifier = _make_classifier()

    with console.status("Fetching build info..."):
        build_info = jenkins.fetch_build_info(build_url, config)

    console.print(f"Build #{build_info.number} — {build_info.result or 'IN PROGRESS'}")

    with console.status("Fetching console log..."):
        console_log = jenkins.fetch_console_log(build_url, config)

    mochawesome_report = None
    for artifact in build_info.artifacts:
        if "mochawesome" in artifact and artifact.endswith(".json"):
            with console.status("Fetching mochawesome report..."):
                raw = jenkins.fetch_artifact(build_url, artifact, config)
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
            _compare = _do_compare(build_url, compare, config)
            if _compare:
                console.print("\n[bold]Build Comparison[/bold]")
                console.print(f"  New failures:  {len(_compare.get('new_failures', []))}")
                console.print(f"  Resolved:      {len(_compare.get('resolved', []))}")
                console.print(f"  Persistent:    {len(_compare.get('persistent', []))}")

    import contextlib

    from tfa.core.history import record_analysis
    with contextlib.suppress(Exception):
        record_analysis(build_url, build_info, mochawesome_report, classification)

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


@app.command("analyze-local")
def analyze_local(
    console_log_path: str = typer.Argument(help="Path to console log file"),
    mochawesome_path: str | None = typer.Option(
        None, "--mochawesome", "-m", help="Path to mochawesome JSON",
    ),
    save: bool = typer.Option(
        True, "--save/--no-save", help="Save unclassified errors locally",
    ),
    output_format: str = typer.Option("md", "--format", help="md or json"),
) -> None:
    """Analyze a local console log file without Jenkins access."""
    from pathlib import Path

    log_path = Path(console_log_path)
    if not log_path.exists():
        console.print(f"[red]File not found: {console_log_path}[/red]")
        raise typer.Exit(1)

    log_text = log_path.read_text()
    log_info = parse_console_log(log_text)
    classifier = _make_classifier()

    console.print(f"[bold]Local Analysis: {log_path.name}[/bold]")
    if log_info.build_number:
        console.print(f"  Build: #{log_info.build_number}")
    if log_info.resource_id:
        console.print(f"  RESOURCE_ID: {log_info.resource_id}")
    if log_info.hub_cluster_url:
        console.print(f"  Cluster: {log_info.hub_cluster_url}")
    if log_info.result:
        console.print(f"  Result: {log_info.result}")
    console.print(
        f"  Lines: {log_info.total_lines} total, "
        f"{len(log_info.error_lines)} error lines extracted"
    )

    mochawesome_report = None
    if mochawesome_path:
        m_path = Path(mochawesome_path)
        if m_path.exists():
            raw = json.loads(m_path.read_text())
            mochawesome_report = parse_from_json(raw)
            _print_test_summary(mochawesome_report)

    if mochawesome_report:
        errors = [f.error_message for f in mochawesome_report.failures]
    else:
        errors = log_info.error_lines

    classification = classifier.classify(errors)
    _print_classification(classification)

    if save and classification.unmatched:
        ensure_dirs()
        stored = save_errors(
            classification.unmatched,
            source=str(log_path),
            build_number=log_info.build_number,
        )
        console.print(
            f"\n[green]Saved {len(classification.unmatched)} "
            f"unclassified errors to {stored}[/green]"
        )

    if log_info.build_number:
        from dataclasses import dataclass as _dc

        @_dc
        class _LocalBuildInfo:
            number: int
            result: str | None
            duration_ms: int

        import contextlib

        from tfa.core.history import record_analysis
        with contextlib.suppress(Exception):
            record_analysis(
                build_url=str(log_path),
                build_info=_LocalBuildInfo(
                    number=log_info.build_number,
                    result=log_info.result,
                    duration_ms=0,
                ),
                mochawesome=mochawesome_report,
                classification=classification,
                resource_id=log_info.resource_id,
            )

    if output_format == "json":
        console.print_json(json.dumps({
            "source": str(log_path),
            "build_number": log_info.build_number,
            "resource_id": log_info.resource_id,
            "result": log_info.result,
            "total_lines": log_info.total_lines,
            "error_lines": len(log_info.error_lines),
            "matched": len(classification.matched),
            "unmatched": len(classification.unmatched),
        }))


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
    clf = _make_classifier()
    sigs = clf.list_signatures(category)

    if not sigs:
        console.print("[yellow]No signatures found[/yellow]")
        return

    table = Table(title=f"Failure Signatures ({len(sigs)})")
    table.add_column("ID")
    table.add_column("Name")
    table.add_column("Category")
    table.add_column("Severity")
    table.add_column("Action")
    table.add_column("Source")
    for s in sigs:
        source = s.get("source", "built-in")
        style = "green" if source == "user" else ""
        table.add_row(
            s["id"], s["name"], s["category"], s["severity"],
            s["action"], source, style=style,
        )
    console.print(table)


@signatures_app.command("add")
def signatures_add(
    sig_id: str = typer.Option(..., "--id", help="Unique kebab-case ID"),
    name: str = typer.Option(..., "--name", help="Human-readable name"),
    category: str = typer.Option(
        ..., "--category", help="environment|code_bug|infra|version|config|flaky",
    ),
    action: str = typer.Option(..., "--action", help="ignore|investigate|cleanup|code_fix"),
    pattern: str = typer.Option(..., "--pattern", help="Regex pattern (min 15 literal chars)"),
    severity: str = typer.Option("medium", "--severity", help="low|medium|high"),
    description: str = typer.Option("", "--description", help="What this failure means"),
    resolution: str = typer.Option("", "--resolution", help="How to fix or investigate"),
    error: str = typer.Option("", "--error", help="Original error string to validate against"),
) -> None:
    """Add a new user signature with guardrail validation."""
    ensure_dirs()
    clf = _make_classifier()

    proposed = {
        "id": sig_id, "name": name, "category": category,
        "action": action, "pattern": pattern, "severity": severity,
        "description": description, "resolution": resolution,
    }

    result = validate_signature(proposed, clf.signatures, error or None)

    if not result.passed:
        console.print("[red]Guardrail checks failed:[/red]")
        for check in result.failed_checks:
            console.print(f"  [red]FAIL[/red] {check.name}: {check.detail}")
        raise typer.Exit(1)

    sig_entry = [{
        "id": sig_id, "name": name, "category": category,
        "severity": severity, "patterns": [pattern],
        "description": description, "action": action, "resolution": resolution,
    }]

    sig_file = USER_SIGNATURES_DIR / f"user_{sig_id}.yaml"
    sig_file.write_text(yaml.dump(sig_entry, default_flow_style=False, sort_keys=False))

    console.print(f"[green]Signature saved:[/green] {sig_file}")
    for check in result.checks:
        status = "[green]PASS[/green]" if check.passed else "[red]FAIL[/red]"
        console.print(f"  {status} {check.name}: {check.detail}")


@signatures_app.command("test")
def signatures_test(
    pattern: str = typer.Option(..., "--pattern", help="Regex pattern to test"),
    test: list[str] = typer.Option(  # noqa: B008
        [], "--test", help="Strings to test against (repeatable)",
    ),
) -> None:
    """Test a regex pattern against sample strings."""
    try:
        re.compile(pattern, re.IGNORECASE)
    except re.error as e:
        console.print(f"[red]Invalid regex: {e}[/red]")
        raise typer.Exit(1) from None

    if not test:
        console.print("[yellow]No test strings — use --test 'string' (repeatable)[/yellow]")
        return

    from tfa.analyzers.guardrails import _safe_regex_search

    table = Table(title="Pattern Test Results")
    table.add_column("String")
    table.add_column("Match")
    for s in test:
        result = _safe_regex_search(pattern, s)
        if result is None:
            console.print("[red]Pattern timed out on input — possible ReDoS[/red]")
            raise typer.Exit(1) from None
        style = "green" if result else "red"
        table.add_row(s[:100], str(result), style=style)
    console.print(table)


@signatures_app.command("remove")
def signatures_remove(
    sig_id: str = typer.Argument(help="ID of the user signature to remove"),
) -> None:
    """Remove a user-created signature. Cannot remove built-in signatures."""
    sig_file = USER_SIGNATURES_DIR / f"user_{sig_id}.yaml"
    if not sig_file.exists():
        console.print(f"[red]User signature '{sig_id}' not found[/red]")
        console.print("[yellow]Only user-created signatures can be removed[/yellow]")
        raise typer.Exit(1)

    sig_file.unlink()
    console.print(f"[green]Removed signature: {sig_id}[/green]")


@signatures_app.command("export")
def signatures_export(
    output: str = typer.Option(
        "./contributed_signatures.yaml", "--output", "-o",
        help="Output file path",
    ),
    category: str | None = typer.Option(
        None, "--category", "-c", help="Export only this category",
    ),
    sig_id: str | None = typer.Option(
        None, "--id", help="Export a single signature by ID",
    ),
) -> None:
    """Export user signatures for contribution to the built-in library."""
    if not USER_SIGNATURES_DIR.exists():
        console.print("[yellow]No user signatures found[/yellow]")
        return

    user_files = sorted(USER_SIGNATURES_DIR.glob("user_*.yaml"))
    if not user_files:
        console.print("[yellow]No user signatures found[/yellow]")
        return

    clf = _make_classifier()
    builtin_sigs = [s for s in clf.signatures if s.source == "built-in"]
    exported: list[dict] = []
    skipped: list[tuple[str, str]] = []

    for yf in user_files:
        with open(yf) as f:
            data = yaml.safe_load(f)
        if not isinstance(data, list):
            continue
        for entry in data:
            entry_id = entry.get("id", "")
            if sig_id and entry_id != sig_id:
                continue
            if category and entry.get("category") != category:
                continue

            proposed = {
                "id": entry_id,
                "name": entry.get("name", ""),
                "category": entry.get("category", ""),
                "action": entry.get("action", ""),
                "pattern": (entry.get("patterns") or [""])[0],
                "severity": entry.get("severity", "medium"),
            }
            result = validate_signature(proposed, builtin_sigs)
            if result.passed:
                exported.append(entry)
            else:
                reason = result.failure_reason or "unknown"
                skipped.append((entry_id, reason))

    if not exported:
        console.print("[yellow]No signatures passed re-validation[/yellow]")
        for sid, reason in skipped:
            console.print(f"  [red]SKIP[/red] {sid}: {reason}")
        return

    from pathlib import Path
    out_path = Path(output)
    out_path.write_text(
        yaml.dump(exported, default_flow_style=False, sort_keys=False),
    )

    console.print(f"[green]Exported {len(exported)} signature(s) to {out_path}[/green]")
    for entry in exported:
        console.print(f"  [green]OK[/green] {entry.get('id')}")
    for sid, reason in skipped:
        console.print(f"  [red]SKIP[/red] {sid}: {reason}")

    console.print("\n[bold]To contribute:[/bold]")
    console.print("  1. Fork https://github.com/AdvaitP-1/TFA-Automation")
    console.print(
        "  2. Copy signatures into the appropriate file under "
        "src/tfa/signatures/"
    )
    console.print("  3. Open a pull request with your additions")


@signatures_app.command("update")
def signatures_update(
    source: str = typer.Option(
        "https://raw.githubusercontent.com/AdvaitP-1/TFA-Automation/main/src/tfa/signatures",
        help="URL base to fetch updated signature YAML files from",
    ),
) -> None:
    """Pull latest signatures from remote source."""
    console.print(f"[yellow]Signature update not yet implemented — pull from: {source}[/yellow]")


@app.command()
def history(
    job: str | None = typer.Option(None, "--job", "-j", help="Filter by job name"),
    days: int = typer.Option(7, "--days", "-d", help="Look back N days"),
    limit: int = typer.Option(20, "--limit", "-n", help="Max builds to show"),
) -> None:
    """Show recent build analysis history."""
    from tfa.core.history import HistoryDB

    with HistoryDB() as db:
        builds = db.get_build_history(job_name=job, days=days, limit=limit)
        stats = db.get_build_count(job_name=job, days=days)

    if not builds:
        console.print("[yellow]No builds recorded yet — run `tfa analyze` first[/yellow]")
        return

    console.print(f"\n[bold]Build History[/bold] ({stats['total']} builds in last {days} days)\n")
    table = Table()
    table.add_column("Build")
    table.add_column("Job")
    table.add_column("Result")
    table.add_column("Tests")
    table.add_column("Failed")
    table.add_column("Analyzed")
    for b in builds:
        result = b["result"] or "?"
        style = "green" if result == "SUCCESS" else "red" if result == "FAILURE" else "yellow"
        table.add_row(
            f"#{b['build_number']}",
            b["job_name"],
            f"[{style}]{result}[/{style}]",
            str(b["total_tests"]),
            str(b["failed_tests"]),
            b["analyzed_at"][:16],
        )
    console.print(table)


@app.command()
def trends(
    job: str | None = typer.Option(None, "--job", "-j", help="Filter by job name"),
    days: int = typer.Option(30, "--days", "-d", help="Look back N days"),
    top: int = typer.Option(10, "--top", "-n", help="Top N failures to show"),
    flaky: bool = typer.Option(False, "--flaky", help="Show flaky tests instead"),
) -> None:
    """Show failure trends and flaky test detection."""
    from tfa.core.history import HistoryDB

    with HistoryDB() as db:
        if flaky:
            results = db.get_flaky_tests(job_name=job, days=days, min_runs=3)
            if not results:
                console.print("[green]No flaky tests detected[/green]")
                return

            console.print(f"\n[bold]Flaky Tests[/bold] (last {days} days)\n")
            table = Table()
            table.add_column("Test")
            table.add_column("Runs")
            table.add_column("Pass Rate")
            table.add_column("Fails")
            for r in results:
                table.add_row(
                    r["test_name"][:80],
                    str(r["total_runs"]),
                    f"{r['pass_rate']}%",
                    str(r["fail_count"]),
                )
            console.print(table)
        else:
            results = db.get_top_failures(job_name=job, days=days, limit=top)
            if not results:
                console.print("[green]No failures recorded[/green]")
                return

            console.print(f"\n[bold]Top Failures[/bold] (last {days} days)\n")
            table = Table()
            table.add_column("#")
            table.add_column("Test")
            table.add_column("Count")
            table.add_column("Category")
            table.add_column("Action")
            for i, r in enumerate(results, 1):
                table.add_row(
                    str(i),
                    r["test_name"][:80],
                    str(r["failure_count"]),
                    r["category"] or "unclassified",
                    r["action"] or "-",
                )
            console.print(table)


@app.command("cache")
def cache_cmd(
    evict: bool = typer.Option(False, "--evict", help="Delete expired cache entries"),
    prune_db: bool = typer.Option(False, "--prune-db", help="Prune old history DB records"),
    clear_all: bool = typer.Option(False, "--clear-all", help="Delete all cached data"),
    retention_days: int = typer.Option(
        90, "--retention", help="Retention period in days for DB pruning",
    ),
) -> None:
    """Manage cached data and history database size."""
    from tfa.core import cache as _cache

    if clear_all:
        _cache.clear_all()
        console.print("[green]All cache data cleared[/green]")
        return

    if evict:
        count = _cache.evict_expired()
        console.print(f"[green]Evicted {count} expired cache entries[/green]")

    if prune_db:
        from tfa.core.history import HistoryDB
        with HistoryDB() as db:
            count = db.prune(retention_days=retention_days)
        console.print(f"[green]Pruned {count} old builds from history[/green]")

    if not evict and not prune_db and not clear_all:
        from tfa.core.config import CACHE_DIR, DB_FILE

        cache_size = 0
        if CACHE_DIR.exists():
            cache_size = sum(
                f.stat().st_size for f in CACHE_DIR.rglob("*") if f.is_file()
            )
        db_size = DB_FILE.stat().st_size if DB_FILE.exists() else 0

        console.print(f"[bold]Cache:[/bold] {_human_size(cache_size)} in {CACHE_DIR}")
        console.print(f"[bold]History DB:[/bold] {_human_size(db_size)} in {DB_FILE}")
        console.print(
            "\nUse --evict to clean expired cache, "
            "--prune-db to remove old history"
        )


def _human_size(size: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


@app.command()
def webhook(
    port: int = typer.Option(8765, "--port", "-p", help="Port to listen on"),
    secret: str = typer.Option("", "--secret", "-s", help="HMAC shared secret"),
) -> None:
    """Start the webhook server for Jenkins build notifications."""
    from tfa.webhook.server import run_server

    config = load_config()
    if port:
        config.webhook.port = port
    if secret:
        config.webhook.secret = secret

    console.print(f"[bold]TFA Webhook Server[/bold] — listening on port {config.webhook.port}")
    if config.webhook.secret:
        console.print("[green]HMAC validation enabled[/green]")
    console.print("Endpoint: POST /webhook/jenkins")
    console.print("Health:   GET /health\n")
    run_server(config)


@app.command()
def bisect(
    job_url: str = typer.Argument(help="Jenkins job URL (not build URL)"),
    test: str = typer.Option(..., "--test", "-t", help="Full test title to trace"),
    limit: int = typer.Option(20, "--limit", "-n", help="Max builds to check"),
) -> None:
    """Find when a test started failing by walking build history."""
    from tfa.analyzers.regression import find_regression

    config = load_config()

    with console.status(f"Checking last {limit} builds for regression..."):
        result = find_regression(job_url, test, config, limit=limit)

    if not result:
        console.print("[yellow]Could not determine regression point[/yellow]")
        return

    console.print(f"\n[bold]Regression Analysis: {result.test_name}[/bold]\n")
    console.print(f"  First failing build: #{result.first_failing_build}")
    console.print(f"    URL: {result.first_failing_url}")
    if result.last_passing_build:
        console.print(f"  Last passing build:  #{result.last_passing_build}")
        console.print(f"    URL: {result.last_passing_url}")
    console.print(f"  Builds checked: {result.builds_checked}")
    console.print(f"  Still failing: {'yes' if result.still_failing else 'no'}")

    if result.suspect_changes:
        console.print(f"\n[bold]Suspect Changes ({len(result.suspect_changes)}):[/bold]")
        table = Table()
        table.add_column("Commit")
        table.add_column("Author")
        table.add_column("Message")
        for c in result.suspect_changes:
            table.add_row(c.commit_id, c.author, c.message[:80])
        console.print(table)
    else:
        console.print("\n[yellow]No changeset data available for the transition build[/yellow]")


@app.command()
def resolve(
    build_url: str = typer.Argument(help="Jenkins build URL that was analyzed"),
    ticket: str = typer.Option(..., "--ticket", "-t", help="Jira ticket key (e.g. PROJ-123)"),
    team: str | None = typer.Option(
        None, "--team", help="Owning team (auto-assigned from category if omitted)",
    ),
    solution: str | None = typer.Option(
        None, "--solution", "-s", help="Resolution description",
    ),
) -> None:
    """Record a Jira ticket resolution against a build analysis."""
    from tfa.core.history import HistoryDB

    config = load_config()

    with HistoryDB() as db:
        build_id = db.get_build_id_by_url(build_url)
        if not build_id:
            console.print("[red]Build not found in history — run `tfa analyze` first[/red]")
            raise typer.Exit(1)

        resolved_team = team
        if not resolved_team:
            row = db._conn.execute(
                """SELECT category, COUNT(*) as cnt
                   FROM test_results
                   WHERE build_id = ? AND passed = 0 AND category IS NOT NULL
                   GROUP BY category ORDER BY cnt DESC LIMIT 1""",
                (build_id,),
            ).fetchone()
            if row:
                resolved_team = config.team_map.get(row["category"], row["category"])
            else:
                resolved_team = "unassigned"

        res_id = db.record_resolution(build_id, ticket, resolved_team, solution)

    console.print(f"[green]Resolution recorded (id={res_id})[/green]")
    console.print(f"  Ticket: {ticket}")
    console.print(f"  Team:   {resolved_team}")
    if solution:
        console.print(f"  Solution: {solution}")


@app.command("team-stats")
def team_stats(
    days: int = typer.Option(30, "--days", "-d", help="Look back N days"),
) -> None:
    """Show resolution stats by team."""
    from tfa.core.history import HistoryDB

    with HistoryDB() as db:
        stats = db.get_team_stats(days=days)
        recent = db.get_resolutions(days=days, limit=10)

    if not stats:
        console.print("[yellow]No resolutions recorded yet — run `tfa resolve` first[/yellow]")
        return

    console.print(f"\n[bold]Team Resolution Stats[/bold] (last {days} days)\n")
    table = Table()
    table.add_column("Team")
    table.add_column("Resolutions")
    table.add_column("Unique Tickets")
    for s in stats:
        table.add_row(s["team"], str(s["total_resolutions"]), str(s["unique_tickets"]))
    console.print(table)

    if recent:
        console.print("\n[bold]Recent Resolutions[/bold]\n")
        table = Table()
        table.add_column("Ticket")
        table.add_column("Team")
        table.add_column("Build")
        table.add_column("Solution")
        table.add_column("Date")
        for r in recent:
            table.add_row(
                r["jira_key"],
                r["team"],
                f"#{r['build_number']}",
                (r["solution"] or "-")[:60],
                r["resolved_at"][:16],
            )
        console.print(table)


@app.callback(invoke_without_command=True)
def version_callback(
    version: bool = typer.Option(False, "--version", "-v", help="Show version"),
) -> None:
    if version:
        console.print(f"tfa-automation {__version__}")
        raise typer.Exit()


def _extract_errors_from_log(log: str) -> list[str]:
    from tfa.analyzers.console_parser import parse_console_log
    return parse_console_log(log).error_lines[:50]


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


def _do_compare(failing_url: str, passing_url: str, config: object) -> dict | None:
    from tfa.core.config import TFAConfig
    if not isinstance(config, TFAConfig):
        return None
    try:
        failing_info = jenkins.fetch_build_info(failing_url, config)
        passing_info = jenkins.fetch_build_info(passing_url, config)

        failing_report = None
        passing_report = None

        for a in failing_info.artifacts:
            if "mochawesome" in a and a.endswith(".json"):
                raw = jenkins.fetch_artifact(failing_url, a, config)
                failing_report = parse_from_json(raw)
                break
        for a in passing_info.artifacts:
            if "mochawesome" in a and a.endswith(".json"):
                raw = jenkins.fetch_artifact(passing_url, a, config)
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
