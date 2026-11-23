"""Speech -> word timings (faster-whisper) -> an .ass subtitle file with big word-by-word captions."""
from __future__ import annotations

import logging
import os
import threading
import wave
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

# Caption look. ASS colours are &HAABBGGRR (alpha, blue, green, red).
FONT = "Arial Black"
FONT_SIZE = 90
WHITE = "&H00FFFFFF"
YELLOW = "&H0000FFFF"
BLACK = "&H00000000"
OUTLINE = 7
WORDS_PER_LINE = 3
HOLD_AFTER_LAST_WORD = 0.4   # keep the last word of a group on screen a bit longer
ACTIVE_SCALE = 118           # the word being spoken is drawn this % big (and yellow)
POP_FROM = 80                # a new group of words pops in from this % to full size...
POP_MS = 90                  # ...over this many milliseconds

# Center of the caption block, in the 1080x1920 frame. 1152 = seam between gameplay and
# facecam (60%). Safe for TikTok/Shorts UI: well below the top 10%, above the bottom 20%.
CAPTION_Y = 1152

_model = None   # WhisperModel, loaded once per process
_model_lock = threading.Lock()   # live clips and uploads both transcribe: one at a time


@dataclass
class Word:
    start: float
    end: float
    text: str


# ---------- transcription ----------

def _get_model():
    global _model
    if _model is None:
        from faster_whisper import WhisperModel   # slow import, only when needed
        size = os.environ.get("WHISPER_MODEL", "base")
        log.info("loading whisper model %r (cpu, int8)", size)
        _model = WhisperModel(size, device="cpu", compute_type="int8")
    return _model


def read_wav(wav_path: str | Path):
    """16kHz mono 16-bit wav -> float32 numpy array in [-1, 1].

    We decode ourselves instead of handing whisper a path: faster-whisper 1.2.1's own
    decoder breaks with PyAV 19 (`metadata_errors` TypeError)."""
    import numpy as np
    with wave.open(str(wav_path), "rb") as f:
        if f.getframerate() != 16000 or f.getnchannels() != 1 or f.getsampwidth() != 2:
            raise ValueError(f"{wav_path}: expected 16kHz mono 16-bit wav")
        frames = f.readframes(f.getnframes())
    return np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0


def transcribe(wav_path: str | Path) -> tuple[str, list[Word]]:
    """Blocking. Returns (full text, word timings). No speech -> ("", [])."""
    audio = read_wav(wav_path)
    texts, words = [], []
    with _model_lock:
        segments, _info = _get_model().transcribe(audio, word_timestamps=True, vad_filter=True)
        for seg in segments:   # generator: the real work happens while iterating
            texts.append(seg.text.strip())
            for w in seg.words or []:
                if w.word.strip():
                    words.append(Word(start=w.start, end=w.end, text=w.word.strip()))
    return " ".join(t for t in texts if t), words


def transcribe_lines(wav_path: str | Path) -> list[tuple[float, str]]:
    """Blocking. Quick transcript as (start, text) lines, for skimming long videos: no word
    timings and greedy decoding (~30% faster on a 5-minute chunk, same lines)."""
    audio = read_wav(wav_path)
    with _model_lock:
        segments, _info = _get_model().transcribe(audio, word_timestamps=False, beam_size=1, vad_filter=True)
        return [(seg.start, seg.text.strip()) for seg in segments if seg.text.strip()]


# ---------- ASS file ----------

def ass_time(seconds: float) -> str:
    """ASS timestamps look like H:MM:SS.cc (centiseconds)."""
    cs = max(0, round(seconds * 100))
    h, cs = divmod(cs, 360000)
    m, cs = divmod(cs, 6000)
    s, cs = divmod(cs, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def escape_ass_text(text: str) -> str:
    """Make a word safe for an ASS Dialogue line: braces start override tags,
    backslashes start escapes (\\N, \\h), and newlines would break the line format."""
    text = text.replace("\\", "/").replace("{", "(").replace("}", ")")
    return " ".join(text.split()).upper()


def group_words(words: list[Word], size: int = WORDS_PER_LINE) -> list[list[Word]]:
    return [words[i:i + size] for i in range(0, len(words), size)]


def build_ass(words: list[Word], caption_y: int = CAPTION_Y) -> str:
    """Show up to 3 words at a time; the word being spoken is bigger and yellow, the rest white.
    Each new group pops in (quick scale-up) so the captions feel punchy."""
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Caption,{FONT},{FONT_SIZE},{WHITE},{WHITE},{BLACK},{BLACK},-1,0,0,0,100,100,0,0,1,{OUTLINE},0,5,60,60,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    lines = []
    groups = group_words(words)
    for g, group in enumerate(groups):
        next_group_start = groups[g + 1][0].start if g + 1 < len(groups) else None
        for i, word in enumerate(group):
            start = word.start
            if i + 1 < len(group):
                end = group[i + 1].start
            else:
                end = word.end + HOLD_AFTER_LAST_WORD
                if next_group_start is not None:
                    end = min(end, next_group_start)
            end = max(end, start + 0.05)
            parts = [
                (f"{{\\c{YELLOW}\\fscx{ACTIVE_SCALE}\\fscy{ACTIVE_SCALE}}}{escape_ass_text(w.text)}"
                 f"{{\\c{WHITE}\\fscx100\\fscy100}}" if j == i
                 else escape_ass_text(w.text))
                for j, w in enumerate(group)
            ]
            pop = (f"\\fscx{POP_FROM}\\fscy{POP_FROM}\\t(0,{POP_MS},\\fscx100\\fscy100)" if i == 0 else "")
            text = f"{{\\pos(540,{caption_y}){pop}}}" + " ".join(parts)
            lines.append(f"Dialogue: 0,{ass_time(start)},{ass_time(end)},Caption,,0,0,0,,{text}")
    return header + "\n".join(lines) + "\n"
