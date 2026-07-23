"""Jira REST API connector — drafts and creates issues via httpx."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

from tfa.core.config import TFAConfig
from tfa.core.credentials import get_credential


@dataclass
class JiraIssue:
    key: str | None
    summary: str
    description: str
    issue_type: str = "Bug"
    priority: str = "Major"
    labels: list[str] | None = None


def _client(config: TFAConfig) -> httpx.Client:
    token = get_credential("jira_token")
    headers = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return httpx.Client(
        base_url=config.jira.base_url.rstrip("/"),
        headers=headers,
        timeout=30.0,
    )


def draft_issue(
    summary: str,
    description: str,
    build_url: str,
    failing_specs: list[str],
    classification: str,
) -> JiraIssue:
    body_parts = [
        f"h2. Build\n{build_url}\n",
        f"h2. Classification\n{classification}\n",
        "h2. Failing Specs",
        *[f"* {spec}" for spec in failing_specs],
        "\nh2. Details",
        description,
    ]
    return JiraIssue(
        key=None,
        summary=summary,
        description="\n".join(body_parts),
        labels=["tfa-automation"],
    )


async def create_issue(issue: JiraIssue, config: TFAConfig) -> str | None:
    if not config.jira.base_url:
        return None

    payload: dict[str, Any] = {
        "fields": {
            "project": {"key": config.jira.project_key},
            "summary": issue.summary,
            "description": issue.description,
            "issuetype": {"name": issue.issue_type},
            "priority": {"name": issue.priority},
        }
    }
    if issue.labels:
        payload["fields"]["labels"] = issue.labels

    with _client(config) as client:
        resp = client.post("/rest/api/2/issue", json=payload)
        resp.raise_for_status()
        data = resp.json()

    return data.get("key")
