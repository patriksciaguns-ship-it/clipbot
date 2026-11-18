"""Publisher: review queue, safety checks, uploads and the review dashboard.

Public API (see clipbot/CONTRACTS.md):
    await queue_for_review(clip_id, cfg) -> ClipStatus
    create_app(cfg) -> FastAPI
"""
from clipbot.publisher.dashboard import create_app
from clipbot.publisher.posting import publish, queue_for_review
from clipbot.publisher.safety import can_post

__all__ = ["queue_for_review", "create_app", "publish", "can_post"]
