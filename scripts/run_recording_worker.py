#!/usr/bin/env python3
"""Consume clinical recording.process jobs from Redis and run RecordingWorker."""

from __future__ import annotations

import logging
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("recording-worker")


def main() -> int:
    from app.clinical import build_clinical_app
    from app.config import get_settings
    from vtt_platform.queueing import RedisJobQueue

    settings = get_settings()
    clinical = build_clinical_app(settings)
    if clinical is None:
        logger.error("Clinical app failed to build.")
        return 1

    worker = getattr(clinical.state, "recording_worker", None)
    if worker is None:
        logger.error("No recording worker on clinical app.")
        return 1

    queue = RedisJobQueue(settings.redis_url, queue_name=settings.clinical_job_queue_name)
    logger.info("Listening on %s …", settings.clinical_job_queue_name)
    while True:
        job = queue.consume(timeout=5)
        if job is None:
            continue
        if job.kind != "recording.process":
            logger.warning("Skipping unknown job kind %s", job.kind)
            continue
        payload = job.payload or {}
        recording_id = payload.get("recording_id")
        actor_id = payload.get("actor_id")
        if actor_id and hasattr(worker, "transcription"):
            worker.transcription.owner = actor_id
            if payload.get("language"):
                worker.transcription.language = payload["language"]
            if payload.get("specialty"):
                worker.transcription.specialty = payload["specialty"]
        try:
            result = worker.process(
                job.tenant_id,
                recording_id,
                paid_provider_authorized=bool(payload.get("paid_provider_authorized")),
            )
            logger.info(
                "Processed recording %s → review %s",
                recording_id,
                result.review_id,
            )
        except Exception:
            logger.exception("Failed job %s for recording %s", job.id, recording_id)
            # Allow retry by clearing idempotency.
            queue.clear_idempotency(job.idempotency_key)
            time.sleep(1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
