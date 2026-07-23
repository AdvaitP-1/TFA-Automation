"""Render TFA reports from analysis results using Jinja2 templates."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader

from tfa.analyzers.classifier import ClassificationResult
from tfa.analyzers.mochawesome import MochawesomeReport
from tfa.connectors.jenkins import BuildInfo

TEMPLATES_DIR = Path(__file__).parent / "templates"


def _create_env() -> Environment:
    return Environment(
        loader=FileSystemLoader(str(TEMPLATES_DIR)),
        trim_blocks=True,
        lstrip_blocks=True,
    )


def render_report(
    build: BuildInfo,
    report: MochawesomeReport,
    classification: ClassificationResult,
    cluster_status: Any | None = None,
    stale_resources: list[Any] | None = None,
) -> str:
    env = _create_env()
    template = env.get_template("tfa_report.md.j2")

    return template.render(
        build=build,
        report=report,
        classification=classification,
        cluster_status=cluster_status,
        stale_resources=stale_resources or [],
        generated_at=time.strftime("%Y-%m-%d %H:%M:%S %Z"),
    )
