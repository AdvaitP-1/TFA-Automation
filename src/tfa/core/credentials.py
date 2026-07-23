"""Credential management via system keyring. Never stores secrets in plaintext."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass

import keyring

SERVICE_NAME = "tfa-automation"

_CREDENTIAL_KEYS = {
    "jenkins_token": "Jenkins API Token",
    "slack_token": "Slack Bot/User Token",
    "jira_token": "Jira API Token",
}


@dataclass
class CredentialStatus:
    key: str
    label: str
    stored: bool


def _env_fallback(key: str) -> str | None:
    env_key = f"TFA_{key.upper()}"
    value = os.environ.get(env_key)
    if value:
        print(
            f"Warning: using {env_key} from environment — prefer keyring for security",
            file=sys.stderr,
        )
    return value


def get_credential(key: str) -> str | None:
    value = keyring.get_password(SERVICE_NAME, key)
    if value:
        return value
    return _env_fallback(key)


def set_credential(key: str, value: str) -> None:
    keyring.set_password(SERVICE_NAME, key, value)


def delete_credential(key: str) -> None:
    import contextlib

    with contextlib.suppress(keyring.errors.PasswordDeleteError):
        keyring.delete_password(SERVICE_NAME, key)


def check_all() -> list[CredentialStatus]:
    results = []
    for key, label in _CREDENTIAL_KEYS.items():
        stored = get_credential(key) is not None
        results.append(CredentialStatus(key=key, label=label, stored=stored))
    return results
