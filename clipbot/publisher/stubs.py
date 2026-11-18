"""TikTok and Instagram uploaders. Not built yet: both need platform approval first.

They raise NotImplementedError; the publisher logs that and skips the platform (not fatal).
Same signature as youtube.upload: `async def upload(clip, cfg) -> public_url`.
"""
from __future__ import annotations

from clipbot.config import Config
from clipbot.models import Clip


async def upload_tiktok(clip: Clip, cfg: Config) -> str:
    # TODO: TikTok Content Posting API (https://developers.tiktok.com/doc/content-posting-api-get-started).
    #  - Register an app, request the `video.publish` scope.
    #  - Unaudited apps can only post PRIVATE videos; the app must pass TikTok's audit before
    #    public posting works.
    #  - Flow: POST /v2/post/publish/video/init/ (FILE_UPLOAD) -> PUT the file to upload_url
    #    -> poll /v2/post/publish/status/fetch/.
    raise NotImplementedError("TikTok upload not implemented (needs Content Posting API audit)")


async def upload_instagram(clip: Clip, cfg: Config) -> str:
    # TODO: Instagram Graph API Reels publishing
    #  (https://developers.facebook.com/docs/instagram-platform/content-publishing).
    #  - Needs an Instagram Business/Creator account linked to a Facebook Page, and a Meta app
    #    approved for `instagram_content_publish`.
    #  - The video must be at a PUBLIC URL: POST /{ig-user-id}/media (media_type=REELS,
    #    video_url=...) -> poll the container status -> POST /{ig-user-id}/media_publish.
    raise NotImplementedError("Instagram upload not implemented (needs Graph API + business account approval)")
