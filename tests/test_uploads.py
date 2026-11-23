"""Drop a video on the dashboard -> ClipBot cuts clips from it."""
import asyncio
import json
import subprocess
from datetime import timedelta
from pathlib import Path
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient

from clipbot import db, uploads
from clipbot.editor import captions, ffmpeg
from clipbot.models import Clip, ClipStatus, utcnow
from clipbot.publisher import create_app

SAMPLE = Path(__file__).resolve().parents[1] / "fixtures" / "sample_stream.mp4"
try:
    HAS_FFMPEG = bool(ffmpeg.ffmpeg_bin())
except Exception:
    HAS_FFMPEG = False
needs_ffmpeg = pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")


def make_video(path: Path, seconds: int) -> Path:
    subprocess.run([ffmpeg.ffmpeg_bin(), "-v", "error", "-y",
                    "-f", "lavfi", "-i", f"testsrc=size=320x180:rate=10:duration={seconds}",
                    "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
                    "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-shortest", str(path)],
                   check=True)
    return path


def test_parse_moments_keeps_good_ones_and_skips_junk():
    reply = json.dumps({"moments": [
        {"start": 620, "end": 640, "score": 8, "why": "crash"},
        {"start": 900, "end": 880, "score": 9},              # backwards
        {"start": "x", "end": 10, "score": 9},               # not a number
        {"start": 5000, "end": 5020, "score": 9},            # outside this chunk
    ]})
    assert uploads.parse_moments(reply, 600, 1200) == [(620.0, 640.0, 8.0, "crash")]


def test_pick_pads_drops_low_scores_and_overlaps():
    got = uploads.pick([(100, 120, 9, "a"), (110, 125, 7, "overlaps a"), (300, 310, 4, "too low"),
                        (500, 600, 8, "too long")], duration=3600)
    assert got == [(96, 123, 9, "a"), (496, 496 + uploads.MAX_CLIP, 8, "too long")]


def test_transcript_lines_have_absolute_times():
    words = [captions.Word(0.5, 0.8, "no"), captions.Word(0.9, 1.2, "way"), captions.Word(5.0, 5.3, "bro")]
    assert uploads.transcript_lines(words, offset=600) == ["[600s] no way", "[605s] bro"]


def test_clips_from_one_upload_are_not_deduped(cfg):
    now = utcnow()
    a = Clip(streamer="allowed_streamer", twitch_clip_id="upload-j-1", source_url="upload://v.mp4#t=1", created_at=now)
    b = Clip(streamer="allowed_streamer", twitch_clip_id="upload-j-2", source_url="upload://v.mp4#t=2", created_at=now)
    live = Clip(streamer="allowed_streamer", created_at=now + timedelta(seconds=5))
    assert db.insert_clip(cfg.db_path, a) and db.insert_clip(cfg.db_path, b)
    assert db.insert_clip(cfg.db_path, live)                         # uploads don't block live clips
    again = Clip(streamer="allowed_streamer", twitch_clip_id="upload-j-1", source_url="upload://v.mp4#t=1")
    assert not db.insert_clip(cfg.db_path, again)                    # same moment twice is still a dupe


@needs_ffmpeg
async def test_short_video_becomes_one_clip(cfg, tmp_path):
    video = tmp_path / "up.mp4"
    video.write_bytes(SAMPLE.read_bytes())
    job = uploads.new_job("my clip.mp4", "allowed_streamer")
    ids = await uploads.process_upload(cfg, video, "allowed_streamer", job)
    assert len(ids) == 1
    clip = db.get_clip(cfg.db_path, ids[0])
    assert clip.status == ClipStatus.DOWNLOADED and Path(clip.raw_path).is_file()
    assert clip.source_url.startswith("upload://my clip.mp4")
    assert not video.exists()                                        # the upload itself is cleaned up
    assert uploads.jobs[job]["done"] and uploads.jobs[job]["clips"] == 1


@needs_ffmpeg
async def test_long_video_is_cut_at_the_moments_claude_picks(cfg, tmp_path, monkeypatch):
    video = make_video(tmp_path / "vod.mp4", 75)          # keyframe every 25s: the slow frame path
    monkeypatch.setattr(captions, "transcribe_lines", lambda wav: [(3.0, "oh my god")])
    seen = []

    async def fake_claude(cfg_, content):
        seen.append(content)
        return json.dumps({"moments": [{"start": 20, "end": 35, "score": 8, "why": "big crash"},
                                       {"start": 50, "end": 60, "score": 3, "why": "meh"}]})

    monkeypatch.setattr(uploads, "ask_claude", fake_claude)
    cfg.secrets.anthropic_api_key = "test"
    ids = await uploads.process_upload(cfg, video, "allowed_streamer", uploads.new_job("vod.mp4", "allowed_streamer"))
    assert len(ids) == 1                                             # the score-3 moment is skipped
    assert sum(1 for b in seen[0] if b["type"] == "image") == 13     # 75s -> a frame every 6s
    assert "[3s] oh my god" in seen[0][-1]["text"]
    clip = db.get_clip(cfg.db_path, ids[0])
    info = await ffmpeg.probe(clip.raw_path)
    assert abs(info.duration - (35 + uploads.PAD_AFTER - (20 - uploads.PAD_BEFORE))) < 0.5
    assert clip.reason == "big crash"


async def test_broken_upload_fails_the_job_not_the_bot(cfg, tmp_path):
    video = tmp_path / "bad.mp4"
    video.write_bytes(b"nope")
    job = uploads.new_job("bad.mp4", "allowed_streamer")
    assert await uploads.process_upload(cfg, video, "allowed_streamer", job) == []
    assert uploads.jobs[job]["state"].startswith("failed")


def test_dashboard_upload_saves_and_starts_a_job(cfg, monkeypatch):
    started = []
    monkeypatch.setattr(uploads, "start", lambda cfg_, path, streamer, job: started.append((path, streamer)))
    client = TestClient(create_app(cfg, uploaders={"youtube": None}))
    assert "From a video file" in client.get("/make").text
    r = client.post("/upload", data={"streamer": "allowed_streamer"},
                    files={"video": ("../../evil name.mp4", b"12345", "video/mp4")}, follow_redirects=False)
    assert r.status_code == 303 and "Finding" in r.headers["location"]
    path, streamer = started[0]
    assert streamer == "allowed_streamer" and path.read_bytes() == b"12345"
    assert path.parent == Path(cfg.clips_dir) / "uploads"            # saved under our own name


@pytest.mark.parametrize("streamer, name", [("no_permission", "a.mp4"), ("nobody", "a.mp4"),
                                            ("allowed_streamer", "notes.txt")])
def test_dashboard_upload_refuses_bad_input(cfg, monkeypatch, streamer, name):
    monkeypatch.setattr(uploads, "start", lambda *a: pytest.fail("must not start"))
    client = TestClient(create_app(cfg, uploaders={"youtube": None}))
    r = client.post("/upload", data={"streamer": streamer}, files={"video": (name, b"x", "video/mp4")})
    assert r.status_code == 400


# ---------- links ----------

@pytest.mark.parametrize("url, ok", [
    ("https://www.twitch.tv/videos/2345678901", True),
    ("https://youtu.be/abc", True),
    ("https://evil.com/twitch.tv/videos/1", False),
    ("https://nottwitch.tv/videos/1", False),
    ("file:///etc/passwd", False),
])
def test_check_link_only_allows_twitch_and_youtube(url, ok):
    if ok:
        assert uploads.check_link(" " + url + " ") == url
    else:
        with pytest.raises(ValueError):
            uploads.check_link(url)


def test_dashboard_links_start_one_job_each(cfg, monkeypatch):
    started = []
    monkeypatch.setattr(uploads, "start_link", lambda cfg_, url, streamer, job: started.append((url, streamer)))
    client = TestClient(create_app(cfg, uploaders={"youtube": None}))
    assert "Make clips from links" in client.get("/make").text
    r = client.post("/upload-links", data={"links": "https://www.twitch.tv/videos/1\n\nhttps://www.twitch.tv/videos/2 ",
                                           "streamer": ""}, follow_redirects=False)
    assert r.status_code == 303
    assert started == [("https://www.twitch.tv/videos/1", None), ("https://www.twitch.tv/videos/2", None)]


@pytest.mark.parametrize("links, streamer", [("", ""), ("https://www.twitch.tv/videos/1", "no_permission")])
def test_dashboard_links_refuse_bad_input(cfg, monkeypatch, links, streamer):
    monkeypatch.setattr(uploads, "start_link", lambda *a: pytest.fail("must not start"))
    client = TestClient(create_app(cfg, uploaders={"youtube": None}))
    r = client.post("/upload-links", data={"links": links, "streamer": streamer})
    assert r.status_code in (400, 422)


TEN_VODS = """https://www.twitch.tv/videos/2932305259?t=8h36m18s
https://www.twitch.tv/videos/2932113307?t=4h49m13s
https://www.twitch.tv/videos/2932319814?t=12h21m46s
https://www.twitch.tv/videos/2931998800?t=1h2m3s
https://www.twitch.tv/videos/2931998801
https://www.twitch.tv/videos/2931998802?t=30m
https://www.twitch.tv/videos/2931998803?t=2h
https://www.twitch.tv/videos/2931998804?t=45s
https://www.twitch.tv/videos/2931998805?t=3h3m3s
https://www.twitch.tv/videos/2931998806?t=10h"""


def test_ten_links_all_start_with_the_real_job_starter(cfg, monkeypatch):
    """The bug: the endpoint ran without an event loop, so the first link crashed the batch (500)."""
    ran = []
    async def fake_download_step(cfg_, url, streamer, job_id):
        ran.append((url, streamer))
        uploads.jobs[job_id].update(state="done: test", done=True)
        return None
    monkeypatch.setattr(uploads, "_download_step", fake_download_step)
    uploads.jobs.clear()
    with TestClient(create_app(cfg, uploaders={"youtube": None})) as client:
        r = client.post("/upload-links", data={"links": TEN_VODS, "streamer": ""}, follow_redirects=False)
        assert r.status_code == 303, r.text
        assert "Got 10 links" in unquote(r.headers["location"])
        client.get("/")                                   # let the background jobs run
    assert len(uploads.jobs) == 10
    assert sorted(u for u, _ in ran) == sorted(TEN_VODS.split()) and all(s is None for _, s in ran)


def test_a_bad_link_is_skipped_and_reported_not_a_crash(cfg, monkeypatch):
    started = []
    monkeypatch.setattr(uploads, "start_link", lambda cfg_, url, streamer, job: started.append(url))
    uploads.jobs.clear()
    client = TestClient(create_app(cfg, uploaders={"youtube": None}))
    links = "https://www.twitch.tv/videos/1\nhttps://evil.com/x\nhttps://www.twitch.tv/videos/1\nhttps://www.twitch.tv/videos/2"
    r = client.post("/upload-links", data={"links": links}, follow_redirects=False)
    msg = unquote(r.headers["location"])
    assert r.status_code == 303 and "Got 2 links" in msg and "Skipped 2" in msg
    assert "evil.com" in msg and "already in the list" in msg
    assert started == ["https://www.twitch.tv/videos/1", "https://www.twitch.tv/videos/2"]


def test_one_link_failing_to_start_does_not_drop_the_rest(cfg, monkeypatch):
    calls = []
    def flaky(cfg_, url, streamer, job):
        calls.append(url)
        if url.endswith("/2"):
            raise RuntimeError("boom")
    monkeypatch.setattr(uploads, "start_link", flaky)
    uploads.jobs.clear()
    client = TestClient(create_app(cfg, uploaders={"youtube": None}))
    links = "\n".join(f"https://www.twitch.tv/videos/{i}" for i in (1, 2, 3))
    r = client.post("/upload-links", data={"links": links}, follow_redirects=False)
    assert r.status_code == 303 and len(calls) == 3
    assert "Got 2 links" in unquote(r.headers["location"]) and "boom" in unquote(r.headers["location"])
    assert [j["state"] for j in uploads.jobs.values()].count("failed: boom") == 1


async def test_link_from_a_streamer_without_permission_is_refused(cfg, monkeypatch):
    async def owner(url):
        return "no_permission", 600.0
    async def must_not_download(*a):
        pytest.fail("must not download")
    monkeypatch.setattr(uploads, "link_info", owner)
    monkeypatch.setattr(uploads, "download_link", must_not_download)
    job = uploads.new_job("https://www.twitch.tv/videos/1", "?")
    assert await uploads.process_link(cfg, "https://www.twitch.tv/videos/1", None, job) == []
    assert "permission" in uploads.jobs[job]["state"]


async def test_link_is_downloaded_then_clipped(cfg, tmp_path, monkeypatch):
    async def owner(url):
        return "allowed_streamer", 42 * 3600.0
    sections = []
    async def fake_download(url, dest, job_id, section=None):
        sections.append(section)
        dest.parent.mkdir(parents=True, exist_ok=True)
        make_video(tmp_path / "v.mp4", 20).replace(dest)
        return dest
    monkeypatch.setattr(uploads, "link_info", owner)
    monkeypatch.setattr(uploads, "fetch_link", fake_download)
    job = uploads.new_job("https://www.twitch.tv/videos/1", "?")
    ids = await uploads.process_link(cfg, "https://www.twitch.tv/videos/1?t=5h30m", None, job)
    assert sections == [(19800.0, 19800.0 + uploads.MAX_LINK_SECONDS)]   # 3 hours from ?t=, not 42
    assert len(ids) == 1 and uploads.jobs[job]["streamer"] == "allowed_streamer"
    assert db.get_clip(cfg.db_path, ids[0]).status == ClipStatus.DOWNLOADED


@pytest.mark.parametrize("url, sec", [("https://www.twitch.tv/videos/1", 0), ("https://www.twitch.tv/videos/1?t=1h2m3s", 3723),
                                      ("https://youtu.be/x?t=90", 90), ("https://www.twitch.tv/videos/1?t=junk", 0)])
def test_link_start_reads_the_timestamp(url, sec):
    assert uploads.link_start(url) == sec


def test_make_page_has_its_own_tab_forms_progress_and_clips(cfg, monkeypatch):
    monkeypatch.setattr(uploads, "start_link", lambda *a: None)
    uploads.jobs.clear()
    clip = Clip(streamer="allowed_streamer", twitch_clip_id="upload-x-0", source_url="upload://a.mp4#t=0",
                title="Bike flies off the pier", virality_score=8.0)
    db.insert_clip(cfg.db_path, clip)
    db.update_status(cfg.db_path, clip.id, ClipStatus.PENDING_REVIEW)
    client = TestClient(create_app(cfg, uploaders={"youtube": None}))

    home = client.get("/").text
    assert 'href="/make"' in home and "From a video file" not in home       # forms moved off the review page

    r = client.post("/upload-links", data={"links": "https://www.twitch.tv/videos/7", "view": "make"},
                    follow_redirects=False)
    assert r.headers["location"].startswith("/make?msg=")                   # you stay on the make page

    page = client.get("/make").text
    assert "Make clips from links" in page and "From a video file" in page
    assert "Working on (1)" in page and "https://www.twitch.tv/videos/7" in page
    assert "Bike flies off the pier" in page and "score 8/10" in page
    assert "location.replace('/make')" in page                               # refreshes while busy
    assert "Making clips from 1" in client.get("/").text                     # review page points here


def test_make_page_does_not_refresh_when_nothing_is_running(cfg):
    uploads.jobs.clear()
    page = TestClient(create_app(cfg, uploaders={"youtube": None})).get("/make").text
    assert "Nothing right now" in page and "location.replace" not in page


async def test_queue_survives_a_restart(cfg, tmp_path, monkeypatch):
    """Links still waiting when ClipBot stops are started again, in order, after it comes back."""
    uploads.jobs.clear()
    monkeypatch.setattr(uploads, "_queue_file", None)
    ran = []
    async def hold(cfg_, url, streamer, job_id):          # a download that never ends (until cancelled)
        ran.append(url)
        await asyncio.Event().wait()
    monkeypatch.setattr(uploads, "_download_step", hold)
    uploads.resume(cfg)                                   # first start: empty queue, file location set
    a = uploads.new_job("https://www.twitch.tv/videos/1", "?")
    uploads.start_link(cfg, "https://www.twitch.tv/videos/1", None, a)
    b = uploads.new_job("https://www.twitch.tv/videos/2", "allowed_streamer")
    uploads.start_link(cfg, "https://www.twitch.tv/videos/2", "allowed_streamer", b)
    done = uploads.new_job("old.mp4", "allowed_streamer")
    uploads._set(done, "done: 3 clips sent to editing", done=True)
    gone = uploads.new_job("lost.mp4", "allowed_streamer")
    uploads._remember(gone, file=str(tmp_path / "lost.mp4"), streamer="allowed_streamer")
    await asyncio.sleep(0)
    for t in list(uploads._tasks):                        # "restart": everything in memory is lost
        t.cancel()
    await asyncio.sleep(0)
    uploads.jobs.clear()
    ran.clear()

    assert uploads.resume(cfg) == 2
    await asyncio.sleep(0.05)
    assert ran == ["https://www.twitch.tv/videos/1"]      # one at a time, in the old order
    assert uploads.jobs[b]["state"].startswith("waiting in line")
    assert uploads.jobs[done]["state"].startswith("done")          # finished ones stay finished
    assert uploads.jobs[gone]["state"].startswith("failed")        # file vanished: said so, not stuck
    for t in list(uploads._tasks):
        t.cancel()
    uploads._queue_file = None


# ---------- fast piece download ----------

PLAYLIST = """#EXTM3U
#EXT-X-TARGETDURATION:10
#EXTINF:10.000,
0.ts
#EXTINF:10.000,
1-muted.ts
#EXTINF:4.500,
2.ts
"""


def test_parse_and_pick_pieces():
    pieces = uploads.parse_playlist(PLAYLIST, "https://cdn.example/vod/720p/index.m3u8")
    assert pieces == [(0.0, 10.0, "https://cdn.example/vod/720p/0.ts", None),
                      (10.0, 10.0, "https://cdn.example/vod/720p/1-muted.ts", None),
                      (20.0, 4.5, "https://cdn.example/vod/720p/2.ts", None)]
    assert [p[0] for p in uploads.pick_pieces(pieces, 12, 21)] == [10.0, 20.0]
    with pytest.raises(uploads.NotAPlaylist):
        uploads.parse_playlist("#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nv.m3u8\n", "https://x/")
    with pytest.raises(uploads.NotAPlaylist):
        uploads.parse_playlist("#EXT-X-KEY:METHOD=AES-128,URI=k\n" + PLAYLIST, "https://x/")


@pytest.fixture(params=["ts", "fmp4"])
def hls_server(tmp_path, request):
    """A local web server with a real 40s video cut into 10s pieces (old .ts style, or the newer
    MP4 pieces with a header like recent Twitch VODs). Piece 1 fails once."""
    import http.server
    import threading
    src = make_video(tmp_path / "src.mp4", 40)
    site = tmp_path / "site"
    site.mkdir()
    subprocess.run([ffmpeg.ffmpeg_bin(), "-v", "error", "-i", str(src), "-c:v", "libx264", "-preset",
                    "ultrafast", "-g", "100", "-c:a", "copy", "-f", "hls",       # 10s pieces like Twitch
                    "-hls_time", "10", "-hls_list_size", "0",
                    *(["-hls_segment_type", "fmp4", "-hls_fmp4_init_filename", "init-0.mp4"]
                      if request.param == "fmp4" else []),
                    "-hls_segment_filename", str(site / ("%d.mp4" if request.param == "fmp4" else "%d.ts")),
                    str(site / "index.m3u8")], check=True)
    if request.param == "fmp4":
        assert "#EXT-X-MAP" in (site / "index.m3u8").read_text()
    failed = []

    class Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a, **kw):
            super().__init__(*a, directory=str(site), **kw)

        def do_GET(self):
            if self.path in ("/1.ts", "/1.mp4") and not failed:
                failed.append(1)
                self.send_error(503)
                return
            super().do_GET()

        def log_message(self, *a):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/index.m3u8", failed
    server.shutdown()


async def test_pieces_download_fast_retries_and_keeps_only_the_section(hls_server, tmp_path, monkeypatch):
    playlist, failed = hls_server
    async def fake_playlist_url(url):
        return playlist
    monkeypatch.setattr(uploads, "_playlist_url", fake_playlist_url)
    job = uploads.new_job("https://www.twitch.tv/videos/1", "allowed_streamer")
    dest = tmp_path / "out" / "v.mp4"
    await uploads.download_pieces("https://www.twitch.tv/videos/1", dest, job, (12.0, 28.0))
    info = await ffmpeg.probe(dest)
    assert failed == [1]                                       # piece 1 failed once and was retried
    assert 18 <= info.duration <= 22 and info.has_audio        # pieces 10-20 and 20-30 only
    assert not list(dest.parent.glob("clipbot_*"))             # temp pieces cleaned up
    assert uploads.jobs[job]["state"].startswith("downloading 100%")


async def test_youtube_style_links_fall_back_to_yt_dlp(tmp_path, monkeypatch):
    async def not_a_playlist(url):
        raise uploads.NotAPlaylist("not a single video playlist")
    used = []
    async def fake_ytdlp(url, dest, job_id, section=None):
        used.append(section)
        return dest
    monkeypatch.setattr(uploads, "_playlist_url", not_a_playlist)
    monkeypatch.setattr(uploads, "download_link", fake_ytdlp)
    await uploads.fetch_link("https://youtu.be/x", tmp_path / "v.mp4", "j", (0.0, 60.0))
    assert used == [(0.0, 60.0)]


async def test_a_download_killed_by_shutdown_is_resumed_not_failed(cfg, monkeypatch):
    async def owner(url):
        return "allowed_streamer", 600.0
    async def killed(url, dest, job_id, section):
        raise asyncio.CancelledError                 # what download_link raises when yt-dlp is killed
    monkeypatch.setattr(uploads, "link_info", owner)
    monkeypatch.setattr(uploads, "fetch_link", killed)
    job = uploads.new_job("https://www.twitch.tv/videos/1", "?")
    with pytest.raises(asyncio.CancelledError):
        await uploads.process_link(cfg, "https://www.twitch.tv/videos/1", None, job)
    assert not uploads.jobs[job]["done"]             # still unfinished -> resume() restarts it



def test_mp4_piece_playlists_carry_their_header():
    text = '#EXTM3U\n#EXT-X-MAP:URI="init-0.mp4"\n#EXTINF:10.000,\n0.mp4\n#EXTINF:10.000,\n1.mp4\n'
    assert uploads.parse_playlist(text, "https://cdn/v/720p60/index.m3u8") == [
        (0.0, 10.0, "https://cdn/v/720p60/0.mp4", "https://cdn/v/720p60/init-0.mp4"),
        (10.0, 10.0, "https://cdn/v/720p60/1.mp4", "https://cdn/v/720p60/init-0.mp4")]


async def test_out_of_credits_pauses_the_queue_instead_of_wasting_streams(cfg, tmp_path, monkeypatch):
    import anthropic
    import httpx
    video = make_video(tmp_path / "vod.mp4", 75)
    monkeypatch.setattr(captions, "transcribe_lines", lambda wav: [])
    calls = []
    async def broke(cfg_, content):
        calls.append(1)
        raise anthropic.BadRequestError(
            "Your credit balance is too low to access the Anthropic API.",
            response=httpx.Response(400, request=httpx.Request("POST", "https://api.anthropic.com")), body=None)
    monkeypatch.setattr(uploads, "ask_claude", broke)
    monkeypatch.setattr(uploads, "paused", None)
    cfg.secrets.anthropic_api_key = "test"
    job = uploads.new_job("vod.mp4", "allowed_streamer")
    assert await uploads.process_upload(cfg, video, "allowed_streamer", job) == []
    assert len(calls) == 1                                   # stopped at the first refusal
    assert uploads.jobs[job]["state"].startswith("paused") and not uploads.jobs[job]["done"]
    assert uploads.paused
    assert video.exists()                                    # kept: no re-download after the restart
    assert uploads.jobs[job]["redo"]["file"] == str(video)

    nxt = uploads.new_job("https://www.twitch.tv/videos/2", "?")
    async def must_not_download(*a):
        pytest.fail("must not download while paused")
    monkeypatch.setattr(uploads, "_download_step", must_not_download)
    assert await uploads._link_job(cfg, "https://www.twitch.tv/videos/2", None, nxt) == []
    assert uploads.jobs[nxt]["state"].startswith("paused") and not uploads.jobs[nxt]["done"]


async def test_resume_watches_a_kept_download_instead_of_downloading_again(cfg, tmp_path, monkeypatch):
    import json
    video = tmp_path / "kept.mp4"
    video.write_bytes(b"mp4")
    queue = Path(cfg.clips_dir) / "uploads" / "queue.json"
    queue.parent.mkdir(parents=True, exist_ok=True)
    queue.write_text(json.dumps({"j1": {"name": "vod", "state": uploads.PAUSED_STATE, "done": False,
        "redo": {"link": "https://www.twitch.tv/videos/1", "file": str(video), "streamer": "allowed_streamer"}}}))
    started, linked = [], []
    monkeypatch.setattr(uploads, "_spawn", lambda coro, job_id: (coro.close(), started.append(job_id)))
    monkeypatch.setattr(uploads, "start_link", lambda *a: linked.append(a))
    try:
        assert uploads.resume(cfg) == 1
        assert started == ["j1"] and linked == []
        assert uploads.jobs["j1"]["redo"]["link"] == "https://www.twitch.tv/videos/1"   # fallback kept
    finally:
        uploads._queue_file = None
        uploads.jobs.pop("j1", None)
