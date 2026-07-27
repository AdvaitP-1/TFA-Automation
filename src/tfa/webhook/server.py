"""Webhook server — receives Jenkins build notifications and auto-analyzes."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from tfa.core.config import TFAConfig

logger = logging.getLogger(__name__)

_MAX_BODY_BYTES = 1_048_576  # 1 MB

_background_tasks: set[asyncio.Task[None]] = set()


def create_app(config: TFAConfig) -> Starlette:
    secret = config.webhook.secret

    async def health(request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    async def webhook_jenkins(request: Request) -> JSONResponse:
        content_length = int(request.headers.get("content-length", 0))
        if content_length > _MAX_BODY_BYTES:
            return JSONResponse(
                {"error": "payload too large"}, status_code=413,
            )

        body = await request.body()
        if len(body) > _MAX_BODY_BYTES:
            return JSONResponse(
                {"error": "payload too large"}, status_code=413,
            )

        if secret:
            sig = request.headers.get("X-TFA-Signature", "")
            expected = hmac.new(
                secret.encode(), body, hashlib.sha256,
            ).hexdigest()
            if not hmac.compare_digest(sig, expected):
                return JSONResponse(
                    {"error": "invalid signature"}, status_code=403,
                )

        try:
            payload = json.loads(body)
        except json.JSONDecodeError:
            return JSONResponse({"error": "invalid JSON"}, status_code=400)

        build_url = payload.get("build_url", "")
        result = payload.get("result", "")

        if not build_url:
            return JSONResponse(
                {"error": "missing build_url"}, status_code=400,
            )

        if result == "SUCCESS":
            return JSONResponse(
                {"status": "skipped", "reason": "build passed"},
            )

        task = asyncio.create_task(_run_analysis(build_url, config))
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)

        return JSONResponse(
            {"status": "accepted", "build_url": build_url},
        )

    return Starlette(
        routes=[
            Route("/health", health, methods=["GET"]),
            Route("/webhook/jenkins", webhook_jenkins, methods=["POST"]),
        ],
    )


async def _run_analysis(build_url: str, config: TFAConfig) -> None:
    """Background task: fetch, classify, record."""
    try:
        from tfa.analyzers.classifier import SIGNATURES_DIR, FailureClassifier
        from tfa.analyzers.mochawesome import parse_from_json
        from tfa.connectors import jenkins
        from tfa.core.config import USER_SIGNATURES_DIR
        from tfa.core.history import record_analysis

        logger.info("Analyzing build: %s", build_url)

        build_info = await asyncio.to_thread(
            jenkins.fetch_build_info, build_url, config,
        )

        mochawesome = None
        for artifact in build_info.artifacts:
            if "mochawesome" in artifact and artifact.endswith(".json"):
                raw = await asyncio.to_thread(
                    jenkins.fetch_artifact, build_url, artifact, config,
                )
                mochawesome = parse_from_json(raw)
                break

        errors: list[str] = []
        if mochawesome:
            errors = [f.error_message for f in mochawesome.failures]

        classifier = FailureClassifier(
            signature_dirs=[USER_SIGNATURES_DIR, SIGNATURES_DIR],
        )
        classification = classifier.classify(errors) if errors else None

        record_analysis(build_url, build_info, mochawesome, classification)
        logger.info("Analysis complete: build #%d", build_info.number)

    except Exception:
        logger.exception("Background analysis failed for %s", build_url)


def run_server(config: TFAConfig) -> None:
    import uvicorn
    app = create_app(config)
    uvicorn.run(app, host="127.0.0.1", port=config.webhook.port)
