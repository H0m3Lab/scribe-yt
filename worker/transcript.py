"""Scribe-YT: turn timed pieces of speech into the transcript text file.

Shared by the server (creator captions, WebVTT) and the GPU worker (speech-to-text segments), so both
kinds of transcript look the same. Pure Python, no other packages.

A segment is (start_seconds, text). The file is a short header, then paragraphs of about 15-30 seconds,
each starting with its time as [h:mm:ss] so you can find the spot in the video.

The layout is a contract other apps read (README "Transcript file format"):
a title line, "Label: value" header lines (labels are letters and spaces only), a blank line, then paragraphs that
start with "[h:mm:ss] " at the beginning of a line, separated by blank lines. Change it only together with them.
"""
from __future__ import annotations

import html
import re

PARA_MIN = 15.0   # a paragraph ends at the first sentence end after this many seconds
PARA_MAX = 30.0   # ...or here, even without a sentence end
FORMAT = "scribe-yt-text/2"
# --- Patterns. Captions and titles are not trusted, so these must stay fast on hostile text.
# Proven for TAG: tests/test_audit.py "F-04 400k unclosed '<' parsed".
SENTENCE_END = re.compile(r'[.!?…]["\')\]]?$')
TAG = re.compile(r"<[^<>]*>")   # [^<>]: thousands of unclosed "<" stay fast (no backtracking)
# Control characters, and characters that turn the reading direction around (they can disguise a name).
CONTROL = re.compile("[\x00-\x08\x0b-\x1f\x7f\u200e\u200f\u202a-\u202e\u2066-\u2069]")
CUE_TIME = re.compile(r"^(?:(\d+):)?(\d{1,2}):(\d{2})[.,](\d{3})\s+-->\s+")
MAX_SEGMENTS = 200_000


# Seconds -> h:mm:ss, the time format of the whole file.
def clock(seconds: float) -> str:
    s = max(0, int(seconds))
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"


def clean(text: str, markup: bool = True) -> str:
    """One line of plain text: spaces collapsed, control characters removed. markup=True (creator captions): also no
    tags (<i>, <c>, timing tags) and entities decoded. Speech-to-text text is never "decoded": a recognized "<" or
    "&amp;" stays as it was heard."""
    if markup:
        text = html.unescape(TAG.sub("", text))
    return re.sub(r"\s+", " ", CONTROL.sub("", text)).strip()


def parse_vtt(vtt: str) -> list[tuple[float, str]]:
    """WebVTT -> segments. Skips the header, NOTE/STYLE/REGION blocks and cue ids; drops a cue line that
    repeats the line just before it (rolling captions show each line twice)."""
    out: list[tuple[float, str]] = []
    last = ""
    for block in re.split(r"\r?\n\s*\r?\n", vtt.replace("﻿", "")):
        lines = [ln for ln in block.splitlines() if ln.strip()]
        idx = next((i for i, ln in enumerate(lines) if CUE_TIME.match(ln)), None)
        if idx is None:
            continue   # WEBVTT header, NOTE, STYLE, REGION or junk
        h, m, s, ms = CUE_TIME.match(lines[idx]).groups()
        start = int(h or 0) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000
        for ln in lines[idx + 1:]:
            t = clean(ln)
            if t and t != last:
                out.append((start, t))
                last = t
            if len(out) >= MAX_SEGMENTS:
                return out
    return out


def paragraphs(segments: list[tuple[float, str]], dedup: bool = True) -> list[tuple[float, str]]:
    """Join segments into paragraphs: start a new one after PARA_MIN seconds at a sentence end, or after PARA_MAX
    seconds whatever the text. Returns (start of paragraph, text). Pieces are joined with one space and split only
    between pieces. dedup drops a piece equal to the one before: only for creator captions (rolling captions repeat
    lines); speech-to-text keeps every piece, so a congregation's second "Amen." is never lost."""
    paras: list[tuple[float, str]] = []
    start, words = None, []
    prev = None
    for t, text in segments:
        text = clean(text, markup=dedup)
        if not text or (dedup and text == prev):
            continue
        prev = text
        if start is not None and t - start >= PARA_MAX:   # this piece starts too late for the open paragraph
            paras.append((start, " ".join(words)))
            start, words = None, []
        if start is None:
            start = t
        words.append(text)
        if t - start >= PARA_MIN and SENTENCE_END.search(text):
            paras.append((start, " ".join(words)))
            start, words = None, []
    if words:
        paras.append((start or 0.0, " ".join(words)))
    return paras


def title_line(title) -> str:
    """The first line: the video's title as YouTube gives it, on one line. A title that starts like a paragraph
    ("[0:00:00] ...") gets round brackets, so no reader takes the header for text."""
    t = clean(str(title or ""), markup=False) or "Untitled video"
    return re.sub(r"^\[(\d+:\d\d:\d\d)\]", r"(\1)", t)


def render(meta: dict, segments: list[tuple[float, str]], extra: list[str] | None = None, dedup: bool = True) -> str:
    """The whole file. meta: title, channel, uploaded (YYYY-MM-DD), url, duration (s, the whole video), section (text,
    only for a part of the video), source, language, made, profile, settings. extra: more "Label: value" header lines
    (the "Check:" lines). dedup: see paragraphs()."""
    head = [title_line(meta.get("title")), ""]
    for label, key in (("Channel", "channel"), ("Uploaded", "uploaded"), ("Link", "url"), ("Length", "duration"),
                       ("Section", "section"), ("Transcript", "source"), ("Profile", "profile"), ("Settings", "settings"),
                       ("Language", "language"), ("Made", "made")):
        v = meta.get(key)
        if v:   # one line each: a title with line breaks can't add fake header lines
            head.append(f"{label}: {clock(float(v)) if key == 'duration' else clean(str(v), markup=False)}")
    if meta.get("profile"):   # files from 0.3.0 on say which layout they use
        head.append(f"Format: {FORMAT}")
    head += [clean(x, markup=False) for x in (extra or [])]   # check lines quote speech: keep it as heard
    body = [f"[{clock(t)}] {text}" for t, text in paragraphs(segments, dedup)]
    return "\n".join(head) + "\n\n" + "\n\n".join(body) + "\n"
