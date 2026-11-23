"""Pure unit tests: no ffmpeg, no whisper."""
from clipbot.config import Crop
from clipbot.editor import ffmpeg
from clipbot.editor.captions import Word, ass_time, build_ass, escape_ass_text, group_words


# ---------- ASS captions ----------

def test_ass_time_format():
    assert ass_time(0) == "0:00:00.00"
    assert ass_time(1.234) == "0:00:01.23"
    assert ass_time(65.5) == "0:01:05.50"
    assert ass_time(3725.07) == "1:02:05.07"
    assert ass_time(-1) == "0:00:00.00"


def test_escape_ass_text():
    assert escape_ass_text("hello") == "HELLO"
    assert escape_ass_text("{\\b1}hack") == "(/B1)HACK"
    assert escape_ass_text("line\nbreak") == "LINE BREAK"


def test_group_words():
    words = [Word(i, i + 1, f"w{i}") for i in range(7)]
    assert [len(g) for g in group_words(words)] == [3, 3, 1]


def test_build_ass_style_and_events():
    words = [Word(0.0, 0.4, "oh"), Word(0.5, 0.8, "my"), Word(0.9, 1.3, "god"), Word(2.0, 2.5, "no")]
    ass = build_ass(words, caption_y=1152)

    assert "PlayResX: 1080" in ass and "PlayResY: 1920" in ass
    style = next(line for line in ass.splitlines() if line.startswith("Style: Caption"))
    assert "Arial Black,90" in style
    assert ",-1," in style                     # bold

    events = [line for line in ass.splitlines() if line.startswith("Dialogue:")]
    assert len(events) == 4                    # one event per word
    # Word 1 of group 1: shown until word 2 starts, word 1 highlighted yellow.
    assert events[0].startswith("Dialogue: 0,0:00:00.00,0:00:00.50,Caption")
    assert "{\\c&H0000FFFF\\fscx118\\fscy118}OH{\\c&H00FFFFFF\\fscx100\\fscy100} MY GOD" in events[0]
    assert "{\\pos(540,1152)\\fscx80\\fscy80\\t(0,90,\\fscx100\\fscy100)}" in events[0]   # group pops in
    assert "\\t(" not in events[1]                                                          # only once per group
    # Last word of a group holds 0.4s but never overlaps the next group.
    assert ",0:00:00.90,0:00:01.70," in events[2]
    assert "OH MY {\\c&H0000FFFF\\fscx118\\fscy118}GOD" in events[2]
    # Last word of the clip: end + 0.4.
    assert ",0:00:02.00,0:00:02.90," in events[3]


def test_build_ass_last_word_clipped_by_next_group():
    words = [Word(0, 0.5, "a"), Word(0.6, 0.9, "b"), Word(1.0, 1.2, "c"), Word(1.3, 1.5, "d")]
    events = [line for line in build_ass(words).splitlines() if line.startswith("Dialogue:")]
    assert ",0:00:01.00,0:00:01.30," in events[2]   # min(1.2 + 0.4, next group start 1.3)


def test_build_ass_escapes_words():
    ass = build_ass([Word(0, 1, "{\\an8}evil")])
    assert "{\\an8}" not in ass
    assert "(/AN8)EVIL" in ass


def test_build_ass_empty():
    ass = build_ass([])
    assert "[Events]" in ass
    assert "Dialogue:" not in ass


# ---------- crop clamping ----------

def test_clamp_crop_inside_is_unchanged():
    assert ffmpeg.clamp_crop(Crop(1440, 780, 480, 300), 1920, 1080) == Crop(1440, 780, 480, 300)


def test_clamp_crop_overflowing_rect():
    # Config written for 1080p, but the clip is 720p.
    c = ffmpeg.clamp_crop(Crop(1440, 780, 480, 300), 1280, 720)
    assert c.x + c.w <= 1280 and c.y + c.h <= 720
    assert c.w >= 2 and c.h >= 2 and c.w % 2 == 0 and c.h % 2 == 0


def test_clamp_crop_negative_and_odd():
    assert ffmpeg.clamp_crop(Crop(-10, -5, 101, 51), 1920, 1080) == Crop(0, 0, 100, 50)


# ---------- leading silence ----------

def test_parse_leading_silence():
    err = "[silencedetect] silence_start: 0\n[silencedetect] silence_end: 1.512 | silence_duration: 1.512\n"
    assert ffmpeg.parse_leading_silence(err, 8.0) == 1.512


def test_parse_leading_silence_not_at_start():
    err = "silence_start: 3.2\nsilence_end: 4.0 | silence_duration: 0.8\n"
    assert ffmpeg.parse_leading_silence(err, 8.0) == 0.0
    assert ffmpeg.parse_leading_silence("", 8.0) == 0.0


def test_parse_leading_silence_is_capped():
    assert ffmpeg.parse_leading_silence("silence_start: 0\n", 8.0) == ffmpeg.MAX_TRIM


# ---------- filtergraph / command ----------

def test_filtergraph_facecam_layout():
    g = ffmpeg.build_filtergraph(1920, 1080, Crop(1440, 780, 480, 300), "captions.ass")
    assert "crop=480:300:1440:780" in g
    assert "scale=1080:1152:force_original_aspect_ratio=increase,crop=1080:1152" in g
    assert "scale=1080:768:force_original_aspect_ratio=increase,crop=1080:768" in g
    assert "vstack" in g
    assert "subtitles=captions.ass" in g
    assert "loudnorm=I=-14:TP=-1.5:LRA=11" in g
    assert g.count("[v]") == 1 and g.count("[a]") == 1


def test_filtergraph_facecam_uses_clamped_crop():
    g = ffmpeg.build_filtergraph(1280, 720, Crop(1440, 780, 480, 300), None)
    assert "crop=480:300:1440:780" not in g


def test_filtergraph_blurred_layout_without_captions_or_audio():
    g = ffmpeg.build_filtergraph(1920, 1080, None, None, has_audio=False)
    assert "boxblur" in g and "overlay=(W-w)/2:(H-h)/2" in g
    assert "vstack" not in g
    assert "subtitles" not in g
    assert "anullsrc" in g and "loudnorm" not in g


def test_edit_command():
    cmd = ffmpeg.build_edit_command("/a b/in.mp4", "/a b/out.mp4", 1.5, 45.0, "GRAPH")
    assert cmd[cmd.index("-ss") + 1] == "1.500"
    assert cmd[cmd.index("-filter_complex") + 1] == "GRAPH"
    assert cmd.index("-ss") < cmd.index("-i")          # input seek -> timestamps start at 0
    for flag, value in [("-c:v", "libx264"), ("-pix_fmt", "yuv420p"), ("-c:a", "aac"),
                        ("-b:a", "160k"), ("-ar", "48000"), ("-movflags", "+faststart")]:
        assert cmd[cmd.index(flag) + 1] == value
    assert cmd[-1] == "/a b/out.mp4"


def test_binary_env_override(monkeypatch):
    monkeypatch.setenv("FFMPEG_BIN", "/custom/ffmpeg")
    assert ffmpeg._find("ffmpeg", "FFMPEG_BIN") == "/custom/ffmpeg"


def test_clamp_crop_scales_1080p_config_to_720p_source():
    # Same webcam, same spot on screen: a 1080p rect becomes 2/3 the size on a 720p clip.
    assert ffmpeg.clamp_crop(Crop(1440, 780, 480, 300), 1280, 720) == Crop(960, 520, 320, 200)
