from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from clipbot import db
from clipbot.models import ClipStatus
from clipbot.publisher import create_app
from clipbot.publisher.fixtures import PLACEHOLDER_BYTES, seed_fixture_clips

from .conftest import FakeUploader, feedback_rows


@pytest.fixture
def uploader():
    return FakeUploader()


@pytest.fixture
def client(cfg, uploader):
    return TestClient(create_app(cfg, uploaders={"youtube": uploader}))


@pytest.fixture
def ids(cfg):
    # FIXTURE_CLIPS order: allowed 9.1, allowed 7.4 (<script> title), no_permission 8.0
    return seed_fixture_clips(cfg)


def test_health(client):
    assert client.get("/health").json() == {"ok": True}


def test_queue_sorted_by_score_and_escaped(client, ids):
    page = client.get("/").text
    positions = [page.index(f'id="clip-{i}"') for i in ids]
    assert positions[0] < positions[2] < positions[1]       # 9.1, 8.0, 7.4
    assert "<script>alert" not in page
    assert "&lt;script&gt;alert(&#x27;xss&#x27;)&lt;/script&gt;" in page
    assert "Posted today (all): 0/5" in page


def test_kill_switch_banner(client, cfg):
    Path(cfg.kill_switch_path).touch()
    assert "KILL SWITCH ON" in client.get("/").text


def test_media_and_download(client, ids):
    r = client.get(f"/media/{ids[0]}")
    assert r.status_code == 200 and r.content == PLACEHOLDER_BYTES
    assert r.headers["content-type"] == "video/mp4"
    r = client.get(f"/download/{ids[0]}")
    assert "attachment" in r.headers["content-disposition"]
    assert client.get("/media/does-not-exist").status_code == 404


def test_approve_posts_and_logs_feedback(client, cfg, ids, uploader):
    r = client.post(f"/clips/{ids[0]}/approve", data={"title": "New title", "caption": "New cap"},
                    follow_redirects=False)
    assert r.status_code == 303
    clip = db.get_clip(cfg.db_path, ids[0])
    assert clip.status == ClipStatus.POSTED          # background task ran
    assert (clip.title, clip.caption) == ("New title", "New cap")
    assert uploader.calls == 1
    assert feedback_rows(cfg, ids[0]) == [("approved", None)]


def test_approve_refused_without_permission(client, cfg, ids, uploader):
    r = client.post(f"/clips/{ids[2]}/approve", data={"title": "x"})
    assert r.status_code == 400
    clip = db.get_clip(cfg.db_path, ids[2])
    assert clip.status == ClipStatus.PENDING_REVIEW and clip.title != "x"
    assert feedback_rows(cfg, ids[2]) == []
    assert uploader.calls == 0


def test_approve_with_kill_switch_keeps_approved(client, cfg, ids, uploader):
    Path(cfg.kill_switch_path).touch()
    r = client.post(f"/clips/{ids[0]}/approve", data={})
    assert r.status_code == 200 and "kill switch is ON" in r.text   # redirect followed, shows why
    assert db.get_clip(cfg.db_path, ids[0]).status == ClipStatus.APPROVED
    assert uploader.calls == 0


def test_reject_logs_feedback(client, cfg, ids):
    r = client.post(f"/clips/{ids[1]}/reject", data={"note": "boring"}, follow_redirects=False)
    assert r.status_code == 303
    assert db.get_clip(cfg.db_path, ids[1]).status == ClipStatus.REJECTED
    assert feedback_rows(cfg, ids[1]) == [("rejected", "boring")]


def test_save_only_edits(client, cfg, ids):
    client.post(f"/clips/{ids[0]}/save", data={"title": "T" * 80, "caption": "c"})
    clip = db.get_clip(cfg.db_path, ids[0])
    assert clip.status == ClipStatus.PENDING_REVIEW
    assert clip.title == "T" * 60


def test_cannot_approve_posted_clip(client, cfg, ids):
    client.post(f"/clips/{ids[0]}/approve", data={})
    assert client.post(f"/clips/{ids[0]}/approve", data={}).status_code == 409
