# ClipBot

Watches Twitch chat, clips the moments when chat explodes, turns them into vertical shorts with
burned-in captions, writes a title/caption with Claude, and puts them in a phone-friendly review
queue. You approve, it uploads to YouTube Shorts (TikTok/Reels: download + copy caption, post by hand).

```
detector ─▶ editor ─▶ writer ─▶ review queue (dashboard) ─▶ you approve ─▶ YouTube Shorts
```
Stages only talk through the `status` column in SQLite. See [clipbot/CONTRACTS.md](clipbot/CONTRACTS.md).

| Folder | What it does |
|---|---|
| `clipbot/detector/` | Anonymous Twitch IRC, chat-spike z-score + hype signals, Helix Create Clip, yt-dlp download |
| `clipbot/editor/` | ffmpeg 1080x1920 (gameplay top / facecam bottom, or blurred bg), whisper captions, loudnorm, ≤45s |
| `clipbot/writer/` | Claude writes title, caption, hashtags, virality score; rejects low scores and spoilers |
| `clipbot/publisher/` | FastAPI dashboard, YouTube upload, kill switch, daily cap, permission checks, Telegram ping |
| `main.py` | Runs everything together, or `--dry-run` with zero network |
| `scripts/` | `tune_thresholds.py` (suggest thresholds from your decisions), `log_views.py` |

## 1. Install (macOS)

```bash
brew install python@3.12 ffmpeg-full yt-dlp
cd "~/Projects/Claude code/clipbot"
python3.12 -m venv venv
./venv/bin/pip install -r requirements.txt
cp .env.example .env
```
`ffmpeg-full` is needed (plain `ffmpeg` from Homebrew can't burn in captions).
The first run downloads the whisper "base" model (~140 MB) once.

Check everything works offline:
```bash
./venv/bin/pytest -q
./venv/bin/python main.py --dry-run
```

## 2. Twitch (detector)

1. Go to https://dev.twitch.tv/console/apps → **Register Your Application**.
   - OAuth Redirect URL: `https://localhost:3000` (required by the form, not actually used)
   - Category: Application Integration, Client type: Confidential
2. Copy the **Client ID** and create a **Client Secret** → put them in `.env` as
   `TWITCH_CLIENT_ID` / `TWITCH_CLIENT_SECRET`.
3. Log in once to get a token with the `clips:edit` scope:
   ```bash
   ./venv/bin/python scripts/twitch_auth.py
   ```
   Open the link it prints, click **Authorize**, done: tokens are saved into `.env`.
   Tokens expire every few hours; ClipBot refreshes them automatically and saves the new ones to `.env`.
   Clips are created under this Twitch account, so follow the streamers you watch.
4. In `config.yaml`, add streamers. **Only streamers with `permission: true` are ever watched or posted.**
   Get their OK in writing first.
   ```yaml
   streamers:
     - twitch_login: somestreamer
       permission: true
       min_viewers: 500
       facecam: {x: 1440, y: 780, w: 480, h: 300}   # webcam rect in the 1920x1080 stream; omit for blurred layout
   ```
   To find the facecam rect: screenshot their stream at 1920x1080 and read the box's pixel coordinates.

## 3. Claude (writer)

Put your key from https://console.anthropic.com/ in `ANTHROPIC_API_KEY`. Model is set in
`config.yaml` (`writer_model: claude-sonnet-5-5`).

## 4. YouTube Shorts (publisher)

1. https://console.cloud.google.com/ → new project → **APIs & Services → Library** → enable
   **YouTube Data API v3**.
2. **OAuth consent screen** → External → add your Google account as a **test user**.
3. **Credentials → Create credentials → OAuth client ID → Desktop app** → download the JSON,
   save it in the repo root as `client_secret.json` (gitignored).
4. Log in once (opens a browser, saves `youtube_token.json`, also gitignored):
   ```bash
   ./venv/bin/python -m clipbot.publisher.youtube --auth
   ```
Notes: the default API quota allows about 6 uploads a day (each upload costs 1,600 of 10,000 units).
Videos uploaded from an **unverified** Google project are locked to private until you pass Google's
YouTube API audit (Cloud console → "YouTube API Services – Audit and Quota Extension form").

### More YouTube channels

Each channel is an entry under `youtube_channels` in `config.yaml`. A clip goes to the channel whose
`streamers` list contains its streamer; a channel without a `streamers` list is the catch-all.

1. Google allows about 6 uploads a day **per Google Cloud project**, shared by every channel that
   uses that project's key file. For each extra channel that should post ~5/day, repeat steps 1-3
   above in a **new project** and save its key file as e.g. `client_secret_2.json`.
   (Add the channel's Google account as a test user in that project.)
2. Add the channel to `config.yaml` (template is in the file) with its own `token_file`.
3. Log it in. In the browser, pick the right account **and** the right channel:
   ```bash
   ./venv/bin/python -m clipbot.publisher.youtube --auth --channel channel2
   ./venv/bin/python -m clipbot.publisher.youtube --list     # who's logged in, caps, routing
   ```
4. Restart ClipBot. The review page shows which channel each clip goes to and each channel's count today.

One Google account can own several channels (YouTube "brand accounts"): create them at
youtube.com/channel_switcher, then pick the channel during step 3.
Don't upload the same clip to several channels; YouTube treats that as spam.

## 5. Optional: Telegram ping

Create a bot with @BotFather, put the token in `TELEGRAM_BOT_TOKEN`, message your bot once, then
get your chat id from `https://api.telegram.org/bot<TOKEN>/getUpdates` → `TELEGRAM_CHAT_ID`.

## 6. Run it live

```bash
./venv/bin/python main.py --host 0.0.0.0     # detector + pipeline + dashboard
```
Open `http://localhost:8000`, or from your phone on the same Wi-Fi `http://<your-mac-ip>:8000`
(find the IP with `ipconfig getifaddr en0`). The dashboard has no login, so only use `0.0.0.0` on a
network you trust.

Dashboard only (e.g. to review on a different day): `./venv/bin/python -m clipbot.publisher --host 0.0.0.0`
Demo the dashboard with fake clips: `./venv/bin/python -m clipbot.publisher --fixtures`

### Run it in the background (recommended)

```bash
scripts/service.sh install     # once: runs ClipBot as a macOS background service
scripts/service.sh status      # running?
scripts/service.sh restart     # after changing code or config.yaml
scripts/service.sh stop        # stop until the next login (uninstall removes it for good)
```
It keeps running when VS Code or the terminal is closed, starts when you log in, and restarts itself
after a crash. While it runs the Mac won't fall asleep (`keep_awake: true`), but it needs power
and the lid open. Closing the lid always puts a MacBook to sleep. Don't also start
`main.py` by hand: only one ClipBot can run at a time.

## Safety switches

| Switch | Where | Default |
|---|---|---|
| Auto-post without review | `auto_post` in config.yaml | `false` |
| Max posts per day (UTC) | `daily_post_cap` | 5 |
| Stop ALL posting now | `touch KILL` (delete the file to resume) | off |
| Streamer permission | `permission: true` per streamer | `false` |

Rejected/blocked clips stay in the DB; nothing is deleted. Logs go to `logs/clipbot.log`.

## Channels that block clipping (`record: true`)

Some channels only let subscribers/VIPs make clips, so Twitch answers "User not authorized to create
clips". For those, ClipBot records the stream itself: it keeps the last 60 seconds on disk
(`clips/rec/<channel>/`, ~25 MB, overwritten in a loop, 720p ≈ 3 Mbps download per live channel) and
cuts the clip from that when chat spikes. Set `record: true` on a streamer to do this from launch;
ClipBot also switches a channel to recording automatically the first time Twitch refuses a clip,
and remembers it in `clips/rec/blocked.txt` so it records that channel from every launch. A channel
that is being recorded never falls back to asking Twitch. If the stream stalls (Wi-Fi drop), the
recording restarts itself after 30 seconds without new video.

### From a Twitch VOD / YouTube link

In the same box, paste up to 20 links (one per line) and press **Make clips from links**. Leave
"Whose streams?" on *Work it out from each link*: ClipBot checks each link's channel and refuses
anyone without `permission: true`. Links are done one at a time. Each takes at most 3 hours of
video (720p, ~1 GB/hour, ~4x faster than real time to download); add `?t=5h30m` to a link to
start there instead of at the beginning.

## How clips are judged

The writer sends Claude the transcript, the chat around the moment, and a timestamped frame every
2 seconds of the finished vertical video. Claude scores it, names the second the payoff happens,
and picks the part to keep (usually 12-20s starting just before the payoff); the video is trimmed
to that before it reaches the review queue.

**It learns your taste.** Each time, Claude also sees your 12 newest posted and 12 newest rejected
clips (its old score, title and reason, plus your reject note). So a 7 comes to mean "you'd post
this", and every Approve / Reject / note makes the next scores better. Code: `clipbot/writer/taste.py`.

**Near misses.** Clips scored from `near_miss_min` (6) up to just under `min_virality` (7) that
aren't spoilers are trimmed too and kept on the dashboard's **Near misses** tab for 3 days.
**Rescue** moves one into the review queue; **Not good** hides it. Both count as your taste.

## Editing

Every clip is 1080x1920: gameplay on top and the facecam below (or the whole frame on a blurred
background when the streamer has no facecam), with word-by-word captions. The word being spoken is
bigger and yellow, and each new group of words pops in. Once Claude has picked the cut, the clip
gets, in the same re-encode as the trim:
- **Hook title** (`hook_title: true`): the title in a bold box for the first ~3 seconds.
- **Punch-in** (`punch_zoom: true`): a quick 12% zoom on the payoff second Claude marks, then back.

Set either to `false` in `config.yaml` to turn it off. If an effect ever fails, the clip is just
trimmed as before.

**Facecam guard.** Streamers move their webcam. Before the facecam layout is used, a face detector
(OpenCV YuNet, model in `clipbot/editor/models/`) checks 5 frames of the facecam crop. No face in any
of them: the clip uses the blurred layout and the **Report** tab says so. To check every streamer's
crop against their newest clip (with preview images to re-measure from):
```bash
./venv/bin/python scripts/check_facecams.py
```

## Making clips from your own video

On the dashboard, open **Make clips from a video**, pick the file and whose stream it is
(that sets the facecam crop, the credit and the YouTube channel), and press **Upload**.

- 60 seconds or shorter: the video is one clip.
- Longer (a VOD, a recording): ClipBot looks at it 5 minutes at a time (transcript + a frame
  every 6s), Claude names the best moments, and up to 10 are cut out.

They go through the normal editor and writer and show up in the review queue. Nothing is posted
without your approval. The uploaded file is deleted once the clips are cut. Reload the page to
see progress. A 3-hour VOD takes a while (whisper + about 36 Claude calls, well under $1).

## Dashboard tabs

- **All / one per channel:** the review queue (7+ clips) - approve, edit, reject.
- **Near misses:** 6-6.9 clips you can rescue.
- **Make clips:** clips from VOD/YouTube links or your own video files.
- **Report:** the last 12 hours / day / 3 days / week: clips made, how they scored, best clip per
  streamer, facecam warnings, what failed.
- **Analytics:** subscribers, views and likes for each YouTube channel and each video, with
  ClipBot's score next to real views. A channel logged in before analytics existed only has upload
  permission: press **Log in to show stats** once (opens Google in this Mac's browser; uploading
  keeps working).

## Disk space

Once an hour ClipBot deletes videos it no longer needs: raw downloads once a clip is edited (after
1 day), rejected/failed videos after 3 days, posted videos after 14 days. Clips waiting for review are
never deleted. Logs rotate at 5 MB (5 old files kept).

## Tuning from real data

Every approve/reject you click is stored in the `feedback` table. Log views on posted clips with
`./venv/bin/python scripts/log_views.py <clip_id> <views>`. After ~10+ decisions:
```bash
./venv/bin/python scripts/tune_thresholds.py
```
It prints suggested `min_virality` and `spike_zscore` values; edit `config.yaml` yourself.

## Handy commands

```bash
./venv/bin/python -m clipbot.detector --replay fixtures/chat_replay.log --video fixtures/sample_stream.mp4
./venv/bin/python -m clipbot.editor fixtures/sample_stream.mp4 --streamer somestreamer
./venv/bin/python -m clipbot.writer --transcript "NO WAY he jumped the bridge" --streamer someone --offline
```
