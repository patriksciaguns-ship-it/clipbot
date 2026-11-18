# Pipeline contracts

Stages never call each other. They only read/write the `clips` table via `clipbot.db`,
and the `status` column is the hand-off. Each module imports only from
`clipbot.models`, `clipbot.db`, `clipbot.config` (plus its own files and third-party libs).

```
detector ──downloaded──▶ editor ──edited──▶ writer ──written──▶ publisher ──pending_review──▶ dashboard (human)
                                                         └─rejected                     approve ──▶ approved ──▶ posted
```

Any stage may set `failed` (with a logged reason). Nothing is ever silently dropped.

## The one public async function per module

### `clipbot.detector` — `clipbot/detector/__init__.py`
```python
async def run_detector(
    cfg: Config,
    *,
    replay_log: Path | None = None,     # recorded chat log -> no network at all
    replay_video: Path | None = None,   # used as the "downloaded" clip in replay mode
    stop: asyncio.Event | None = None,  # set() to shut down cleanly
) -> None
```
Long-running. Watches chat for every streamer with `permission: true`. On a spike: inserts a
`Clip` (status `detected`, via `db.insert_clip`, which dedupes), creates + downloads the Twitch
clip to `cfg.raw_dir/<id>.mp4`, then sets status **`downloaded`** with `raw_path`,
`spike_score`, `chat_sample` (last 30 messages), `twitch_clip_id`, `source_url`.
In replay mode it copies `replay_video` instead of calling Twitch, and returns when the log ends.

### `clipbot.editor` — `clipbot/editor/__init__.py`
```python
async def edit_clip(clip_id: str, cfg: Config) -> ClipStatus
```
Input status `downloaded`. Writes `cfg.edited_dir/<id>.mp4` (1080x1920 H.264+AAC, ≤45s,
captions burned in) and sets status **`edited`** with `edited_path`, `transcript`.
Returns the new status (`edited` or `failed`).

### `clipbot.writer` — `clipbot/writer/__init__.py`
```python
async def write_clip(clip_id: str, cfg: Config, *, offline: bool = False) -> ClipStatus
```
Input status `edited`. Sets `title`, `caption`, `hashtags`, `virality_score`, `reason`, then
status **`written`**, or **`rejected`** (score < `min_virality` or spoiler), or `failed`.
`offline=True` uses canned responses (no network).

### `clipbot.publisher` — `clipbot/publisher/__init__.py`
```python
async def queue_for_review(clip_id: str, cfg: Config) -> ClipStatus
```
Input status `written`. Sets status **`pending_review`** and sends the optional Telegram ping.
If `cfg.auto_post` is true AND every safety check passes, it publishes straight away.

Also exported (not a pipeline stage, it's the human entry point):
```python
def create_app(cfg: Config) -> fastapi.FastAPI   # review dashboard; Approve -> upload -> posted
```

## Safety rules every module respects
- Never touch a streamer unless `cfg.streamer(login).permission is True`.
- Posting is blocked when `cfg.kill_switch_on()`, when the daily cap
  (`db.count_posted_since(start_of_today_utc) >= cfg.daily_post_cap`) is hit, or when the clip
  isn't `approved` (unless `auto_post`).
- Every human approve/reject goes to `db.log_feedback(...)`.
- No secrets in code; read them from `cfg.secrets`.
- Log with `logging.getLogger(__name__)`. Never `except: pass`.
