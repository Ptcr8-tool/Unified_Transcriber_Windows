"""Time-preserving single-track formatting, without any diarization model."""
from __future__ import annotations
from dataclasses import dataclass
import math
import wave
from pathlib import Path

@dataclass
class TrackItem:
    start: float
    end: float
    speaker: str
    text: str

def timestamp_ms(ms: int) -> str:
    seconds, rem = divmod(ms, 1000)
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    return f'{hours:02d}:{minutes:02d}:{secs:02d}.{rem:03d}'

def pcm_is_silent(path: Path) -> bool:
    """Skip exact digital silence only, never remove time or quiet speech."""
    with wave.open(str(path), 'rb') as audio:
        if audio.getsampwidth() != 2 or audio.getcomptype() != 'NONE':
            raise ValueError('Expected decoded PCM16 WAV')
        while True:
            block = audio.readframes(65536)
            if not block:
                return True
            if block.strip(b'\x00'):
                return False

DEFAULT_MAX_CHARS = 80
DEFAULT_MAX_SECONDS = 10.0


def render_single_track(items, *, group=True, max_chars=DEFAULT_MAX_CHARS, max_seconds=DEFAULT_MAX_SECONDS,
                        max_gap=0.55) -> list[str]:
    """Group nearby real timed words, but never invent timing for long segments."""
    ordered = []
    for item in items:
        text = ' '.join(str(item.text or '').splitlines())
        if not text.strip():
            continue
        start, end = float(item.start), float(item.end)
        if not math.isfinite(start) or not math.isfinite(end) or start < 0 or end < start:
            raise ValueError('Invalid ASR timestamp')
        # Retain a visible warning when Qwen only provides approximate alignment.
        approximate = getattr(item, 'speaker', '') == 'UNALIGNED'
        if approximate:
            text = text.replace('、話者未確定', '')
        ordered.append((start, end, approximate, text))
    ordered.sort(key=lambda row: row[0])
    grouped = []
    for start, end, approximate, text in ordered:
        if group and grouped:
            a, b, previous_approximate, prior = grouped[-1]
            if (not approximate and not previous_approximate and
                    start - b <= max_gap and end - a <= max_seconds and
                    len(prior) + len(text) <= max_chars and
                    not prior.rstrip().endswith(('。','！','？','!','?','.'))):
                grouped[-1] = (a, max(b,end), False, prior + text)
                continue
        grouped.append((start,end,approximate,text))
    return [f'[{timestamp_ms(round(start*1000))}] SPEAKER_00: {text.strip()}'
            for start, _end, _approximate, text in grouped]
