"""Configuration loading with precedence: CLI flags > env vars > config file > defaults."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


def _xdg_config_home() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))


def _xdg_cache_home() -> Path:
    return Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))


def _xdg_data_home() -> Path:
    return Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))


CONFIG_DIR = _xdg_config_home() / "tfa"
CACHE_DIR = _xdg_cache_home() / "tfa"
DATA_DIR = _xdg_data_home() / "tfa"
CONFIG_FILE = CONFIG_DIR / "config.toml"
AUDIT_LOG = DATA_DIR / "audit.log"


@dataclass
class JenkinsConfig:
    base_url: str = ""
    username: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> JenkinsConfig:
        return cls(
            base_url=data.get("base_url", ""),
            username=data.get("username", ""),
        )


@dataclass
class SlackConfig:
    default_channel: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SlackConfig:
        return cls(default_channel=data.get("default_channel", ""))


@dataclass
class ClusterConfig:
    insecure_skip_tls: bool = False

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ClusterConfig:
        return cls(insecure_skip_tls=data.get("insecure_skip_tls", False))


@dataclass
class JiraConfig:
    base_url: str = ""
    project_key: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> JiraConfig:
        return cls(
            base_url=data.get("base_url", ""),
            project_key=data.get("project_key", ""),
        )


@dataclass
class CacheConfig:
    enabled: bool = True
    ttl_hours: int = 168

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CacheConfig:
        return cls(
            enabled=data.get("enabled", True),
            ttl_hours=data.get("ttl_hours", 168),
        )


@dataclass
class TFAConfig:
    jenkins: JenkinsConfig = field(default_factory=JenkinsConfig)
    slack: SlackConfig = field(default_factory=SlackConfig)
    cluster: ClusterConfig = field(default_factory=ClusterConfig)
    jira: JiraConfig = field(default_factory=JiraConfig)
    cache: CacheConfig = field(default_factory=CacheConfig)


def _apply_env_overrides(config: TFAConfig) -> None:
    if url := os.environ.get("TFA_JENKINS_URL"):
        config.jenkins.base_url = url
    if user := os.environ.get("TFA_JENKINS_USER"):
        config.jenkins.username = user
    if url := os.environ.get("TFA_JIRA_URL"):
        config.jira.base_url = url
    if key := os.environ.get("TFA_JIRA_PROJECT"):
        config.jira.project_key = key
    if channel := os.environ.get("TFA_SLACK_CHANNEL"):
        config.slack.default_channel = channel
    if os.environ.get("TFA_CLUSTER_INSECURE", "").lower() in ("1", "true", "yes"):
        config.cluster.insecure_skip_tls = True


def load_config(config_path: Path | None = None) -> TFAConfig:
    path = config_path or CONFIG_FILE
    config = TFAConfig()

    if path.exists():
        with open(path, "rb") as f:
            data = tomllib.load(f)
        config.jenkins = JenkinsConfig.from_dict(data.get("jenkins", {}))
        config.slack = SlackConfig.from_dict(data.get("slack", {}))
        config.cluster = ClusterConfig.from_dict(data.get("cluster", {}))
        config.jira = JiraConfig.from_dict(data.get("jira", {}))
        config.cache = CacheConfig.from_dict(data.get("cache", {}))

    _apply_env_overrides(config)
    return config


def ensure_dirs() -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
