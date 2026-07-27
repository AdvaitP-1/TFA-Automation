"""Slack Web API connector — fetches messages by link, extracts build info."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

import httpx

from tfa.core.credentials import get_credential


@dataclass
class SlackMessage:
    text: str
    user: str
    timestamp: str
    thread_ts: str | None
    build_urls: list[str]
    cluster_urls: list[str]


_JENKINS_URL_RE = re.compile(r"https?://[^\s<>]+/job/[^\s<>]+/\d+/?")
_CLUSTER_URL_RE = re.compile(r"https?://api\.[^\s<>:]+:\d+")
_SLACK_LINK_RE = re.compile(
    r"https://[^/]+\.slack\.com/archives/(?P<channel>[A-Z0-9]+)/p(?P<ts>\d+)"
)


def _parse_slack_link(link: str) -> tuple[str, str] | None:
    m = _SLACK_LINK_RE.match(link)
    if not m:
        return None
    channel = m.group("channel")
    raw_ts = m.group("ts")
    ts = f"{raw_ts[:10]}.{raw_ts[10:]}"
    return channel, ts


def _extract_urls(text: str) -> tuple[list[str], list[str]]:
    build_urls = _JENKINS_URL_RE.findall(text)
    cluster_urls = _CLUSTER_URL_RE.findall(text)
    return build_urls, cluster_urls


async def fetch_message(slack_link: str) -> SlackMessage | None:
    token = get_credential("slack_token")
    if not token:
        return None

    parsed = _parse_slack_link(slack_link)
    if not parsed:
        return None
    channel, ts = parsed

    async with httpx.AsyncClient() as client:
        resp = await client.get(
            "https://slack.com/api/conversations.history",
            params={"channel": channel, "latest": ts, "inclusive": "true", "limit": "1"},
            headers={"Authorization": f"Bearer {token}"},
        )
        resp.raise_for_status()
        data = resp.json()

    if not data.get("ok") or not data.get("messages"):
        return None

    msg = data["messages"][0]
    text = msg.get("text", "")
    build_urls, cluster_urls = _extract_urls(text)

    thread_ts = msg.get("thread_ts")
    if thread_ts and thread_ts != ts:
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                "https://slack.com/api/conversations.replies",
                params={"channel": channel, "ts": thread_ts},
                headers={"Authorization": f"Bearer {token}"},
            )
            resp.raise_for_status()
            thread_data = resp.json()

        if thread_data.get("ok"):
            for thread_msg in thread_data.get("messages", []):
                t = thread_msg.get("text", "")
                b, c = _extract_urls(t)
                build_urls.extend(b)
                cluster_urls.extend(c)
                text += "\n" + t

    return SlackMessage(
        text=text,
        user=msg.get("user", ""),
        timestamp=ts,
        thread_ts=thread_ts,
        build_urls=list(dict.fromkeys(build_urls)),
        cluster_urls=list(dict.fromkeys(cluster_urls)),
    )


async def post_message(
    channel: str,
    text: str,
    thread_ts: str | None = None,
    blocks: list[dict[str, Any]] | None = None,
) -> bool:
    token = get_credential("slack_token")
    if not token:
        return False

    payload: dict[str, Any] = {"channel": channel, "text": text}
    if thread_ts:
        payload["thread_ts"] = thread_ts
    if blocks:
        payload["blocks"] = blocks

    async with httpx.AsyncClient() as client:
        resp = await client.post(
            "https://slack.com/api/chat.postMessage",
            json=payload,
            headers={"Authorization": f"Bearer {token}"},
        )
        resp.raise_for_status()
        data = resp.json()

    return data.get("ok", False)


