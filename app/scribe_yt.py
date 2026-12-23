"""Scribe-YT server: paste a YouTube link or upload a video/audio file, get the full transcript with timestamps in MyDrive.

Runs all the time (Docker on the main server). Flow of one video:
  queued  -> server reads the video's details (yt-dlp)                                     (prep thread)
             creator captions in the right language that cover the video -> segments.json
             otherwise the audio, 16 kHz mono, lossless (FLAC)           -> audio.flac
             an uploaded file: no yt-dlp, its own sound track            -> audio.flac (the upload is then deleted)
  ready   -> waiting for the worker PC
  working -> a worker claimed it (lease + attempt number, renewed every 20 s; back to ready if the worker vanishes, failed after
             MAX_ATTEMPTS)
  done    -> the worker wrote the transcript file into its synced MyDrive folder (only the file name comes back)
  failed
YouTube's automatic captions are never used: they have no punctuation and many mistakes. The GPU worker does
speech-to-text instead (faster-whisper), which takes about a minute per hour of video.

How it fits together
  Called by: browsers (web page + JSON API) and the GPU worker (/api/worker/*). uvicorn runs this file.
  Reads and writes: only /data (jobs/<id>/: job.json and the files being prepared; login.json).
  Talks to: YouTube, through yt-dlp and (caption files) urllib.
  Runs: ffmpeg and ffprobe; yt-dlp itself starts deno for YouTube's JavaScript, and ffmpeg for some formats.
  Not trusted: everything a browser sends, uploaded files, and all that comes from YouTube (titles, captions, audio).
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import ipaddress
import json
import os
import queue
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from fastapi import FastAPI, Form, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.requests import ClientDisconnect

try:
    import transcript   # in the image: copied next to this file
except ImportError:      # in the repository: one copy, shared with the worker
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "worker"))
    import transcript

# --- Settings: read from the environment once, at start. README has the table.
VERSION = "0.4.2"
APP_DIR = Path(__file__).resolve().parent
DATA = Path(os.environ.get("SCRIBE_YT_DATA", "/data"))
JOBS = DATA / "jobs"
# read once, then removed from the environment: yt-dlp starts deno (which runs YouTube's JavaScript) and ffmpeg
# with a copy of os.environ, and they must never see it
WORKER_TOKEN = os.environ.pop("SCRIBE_YT_WORKER_TOKEN", "")
if WORKER_TOKEN and len(WORKER_TOKEN) < 32:
    sys.exit("SCRIBE_YT_WORKER_TOKEN must be at least 32 characters (make one with: openssl rand -hex 32).")
WORKER_NAME = os.environ.get("SCRIBE_YT_WORKER_NAME", "the GPU PC")
MAX_HOURS = float(os.environ.get("SCRIBE_YT_MAX_HOURS", "6"))
MAX_AUDIO_MB = int(os.environ.get("SCRIBE_YT_MAX_AUDIO_MB", "2000"))   # download size limit (bestaudio)
LEASE_SECONDS = int(os.environ.get("SCRIBE_YT_LEASE_SECONDS", "1800"))  # the worker renews it every 20 seconds
MAX_ATTEMPTS = int(os.environ.get("SCRIBE_YT_MAX_ATTEMPTS", "3"))
KEEP_DAYS = int(os.environ.get("SCRIBE_YT_KEEP_DAYS", "365"))  # history records only; no transcripts are kept
FFMPEG = os.environ.get("SCRIBE_YT_FFMPEG", "ffmpeg")
FFPROBE = os.environ.get("SCRIBE_YT_FFPROBE", "ffprobe")
FFMPEG_TIMEOUT = int(os.environ.get("SCRIBE_YT_FFMPEG_TIMEOUT", "1800"))
MAX_ACTIVE = int(os.environ.get("SCRIBE_YT_MAX_ACTIVE", "25"))
MAX_VTT_BYTES = 20 << 20
# Uploaded files (a saved Instagram reel, a phone recording...). The file is deleted once its audio is prepared.
MAX_UPLOAD_MB = int(os.environ.get("SCRIBE_YT_MAX_UPLOAD_MB", "2000"))
MAX_UPLOADS = 2              # at the same time
UPLOAD_IDLE_SECONDS = 60     # no data for this long: the upload is given up and its slot is free again
UPLOAD_SECONDS = 3600        # the whole upload: a trickle of bytes can't keep a slot for ever
DISK_RESERVE = 2 << 30       # stays free on the data disk (room for the prepared audio too)
UPLOAD_NAME = "source.upload"
# Plain media files only. Playlist-like formats (hls, concat, dash...) can make ffmpeg open other files.
UPLOAD_FORMATS = "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,mp3,wav,ogg,flac,aac,amr"
UPLOAD_AGAIN = "Upload the file again (Scribe-YT does not keep uploaded files)."
PREP_SECONDS = int(os.environ.get("SCRIBE_YT_PREP_TIMEOUT", "3600"))  # one video's download, wall clock
# Creator captions are used only when they cover most of the video and have a plausible amount of text
# (a track can be a translation, lyrics only or just "[Music]"); otherwise the audio is transcribed.
# creator captions are edited (false starts and even whole sentences left out), so by default every video is
# transcribed from its audio; 1 = use a video's own captions when they are good enough (faster, less faithful)
USE_CAPTIONS = os.environ.get("SCRIBE_YT_USE_CAPTIONS", "0").strip() == "1"
PROFILES = ("standard", "careful")
WORKER_PROTOCOL = 3   # 0.3.0 workers: profiles, extra files, word times
UPLOAD_PROTOCOL = 4   # 0.4.0 workers: uploaded files (an older one would write a false YouTube link into the transcript)
CAPTION_MIN_COVER = 0.7
CAPTION_MIN_WORDS_PER_MIN = 20
# Names the web page answers under (besides IP addresses and localhost): stops DNS rebinding.
ALLOWED_HOSTS = {h.strip().lower() for h in os.environ.get("SCRIBE_YT_ALLOWED_HOSTS", "").split(",") if h.strip()}
# Reverse proxies (IPs or networks, comma-separated) whose X-Forwarded-Proto header is believed. Default none.
TRUSTED_PROXIES_RAW = os.environ.get("SCRIBE_YT_TRUSTED_PROXIES", "")
# Ids become folder names and part of web addresses, so the whole text must match. \Z and not $: $ would also accept
# a line break at the end. Proven: tests/test_audit.py "F-09 JOB_ID/LANG/TIME refuse a trailing newline".
JOB_ID = re.compile(r"^[a-f0-9]{12}\Z")
VIDEO_ID = re.compile(r"^[A-Za-z0-9_-]{11}\Z")
LANG = re.compile(r"^(auto|[a-z]{2,3}(-[A-Za-z0-9]{2,8})?)\Z")
YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be", "www.youtu.be"}
ACTIVE = ("queued", "prep", "ready", "working")

# --- Shared state. `jobs` is the list in memory, job.json on disk is the copy that survives a restart.
# `lock` guards both. prep_q holds the ids waiting for preparation. worker_seen = the GPU PC's last call.
JOBS.mkdir(parents=True, exist_ok=True)
jobs: dict[str, dict] = {}
lock = threading.Lock()
prep_q: "queue.Queue[str]" = queue.Queue()
uploads: dict[str, int] = {}   # job id -> size of each upload being received right now (under the lock)
worker_seen = {"at": 0.0, "device": None, "protocol": None}


# ---------- links ----------
def video_id(url: str) -> str | None:
    """The 11-character video id of a YouTube video link, or None for anything else (other sites, playlists
    without a video, channels, look-alike host names). The server only ever fetches
    https://www.youtube.com/watch?v=<id> rebuilt from this id, never the pasted text itself.
    Proven: tests/test_security.py "video_id ..." cases and "good link accepted, stored as the rebuilt URL"."""
    try:
        parts = urlsplit(url.strip())
        host = (parts.hostname or "").lower().rstrip(".")
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or host not in YOUTUBE_HOSTS or parts.username or parts.password:
        return None
    path = [p for p in parts.path.split("/") if p]
    if host.endswith("youtu.be"):
        vid = path[0] if len(path) == 1 else None
    elif path == ["watch"]:
        vid = (parse_qs(parts.query).get("v") or [None])[0]
    elif len(path) == 2 and path[0] in ("shorts", "live", "embed"):
        vid = path[1]
    else:
        vid = None
    return vid if vid and VIDEO_ID.match(vid) else None


def watch_url(vid: str) -> str:
    return f"https://www.youtube.com/watch?v={vid}"


TIME = re.compile(r"^(?:(\d{1,6}):)?(?:(\d{1,6}):)?(\d{1,6})\Z", re.ASCII)


def parse_time(text) -> int | None:
    """'90', '1:30' or '1:02:30' -> seconds; empty -> None. In the colon forms minutes and seconds must be below 60.
    Raises ValueError with a message for the page. The page uses the same rule (index.html parseTime)."""
    if text is None:
        return None
    if not isinstance(text, str):
        raise ValueError("Write times as 90, 1:30 or 1:02:30.")
    t = text.strip()
    if not t:
        return None
    m = TIME.match(t)
    if not m:
        raise ValueError(f"'{t[:20]}' is not a time. Write 90, 1:30 or 1:02:30.")
    a, b, c = m.groups()
    parts = [int(x) for x in (a, b, c) if x is not None]
    if len(parts) > 1 and (parts[-1] >= 60 or (len(parts) == 3 and parts[1] >= 60)):
        raise ValueError(f"'{t}': after a colon, minutes and seconds go up to 59.")
    sec = 0
    for x in parts:
        sec = sec * 60 + x
    return sec




# ---------- storage ----------
def job_dir(jid: str) -> Path:
    return JOBS / jid


# Write job.json under a temporary name first: a crash never leaves a half-written record.
def save(job: dict) -> None:
    p = job_dir(job["id"]) / "job.json"
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(job, indent=1), encoding="utf-8")
    tmp.replace(p)


# Change some fields and save. Does nothing when the job was deleted meanwhile.
def update(jid: str, **kw) -> None:
    with lock:
        job = jobs.get(jid)
        if job:
            job.update(kw)
            save(job)


def is_upload(job: dict) -> bool:
    """Decided by the job's origin only, never by what its id looks like. Jobs from before 0.4.0 have none: YouTube."""
    return job.get("origin") == "upload"


def clear_files(jid: str, keep: str | None = None) -> None:
    """Remove everything of a job except its history record (audio, captions); keep: one more file name to leave."""
    d = job_dir(jid)
    if d.exists():
        for f in d.iterdir():
            if f.name not in ("job.json", keep):
                f.unlink(missing_ok=True)


# At start: read every job folder back in, and bring each job to a state it can go on from. Damaged records are skipped.
# Proven: tests/test_security.py "damaged job record skipped, orphan download folder removed".
def load_jobs() -> None:
    for d in sorted(JOBS.iterdir()):
        f = d / "job.json"
        if not (d.is_dir() and JOB_ID.match(d.name)):
            continue
        if not f.exists():   # a job removed while its download was still running: nothing refers to it
            shutil.rmtree(d, ignore_errors=True)
            continue
        try:
            job = json.loads(f.read_text(encoding="utf-8"))
            st = job["status"]
            if job["id"] != d.name:
                raise ValueError("id does not match the folder")
        except (OSError, ValueError, KeyError, TypeError) as e:   # a damaged record must not stop the app
            print(f"skipped damaged job {d.name}: {e}", flush=True)
            continue
        jobs[job["id"]] = job
        if st in ("queued", "prep"):
            clear_files(job["id"], UPLOAD_NAME if is_upload(job) else None)   # a half-finished download: start it again
            job.update(status="queued", stage="Waiting in line", kind=None)   # (an uploaded file is complete: keep it)
            prep_q.put(job["id"])
        elif st == "working":
            job.update(status="ready", stage=f"Waiting for {WORKER_NAME}", lease=None)
        elif st in ("done", "failed"):
            clear_files(job["id"])   # left over from a crash: finished jobs keep no audio
        save(job)


def new_job(vid: str, language: str, start: int | None = None, end: int | None = None, capped: bool = False,
            profile: str = "standard", extras: bool = False, upload: str | None = None, title: str | None = None) -> dict:
    """Put a video in line. upload: the job id whose folder already holds a completely received file."""
    jid = upload or uuid.uuid4().hex[:12]
    job_dir(jid).mkdir(parents=True, exist_ok=bool(upload))
    job = {"id": jid, "origin": "upload" if upload else "youtube", "video_id": vid,
           "url": None if upload else watch_url(vid), "language": language, "requested_language": language,
           "start": start, "end": end, "profile": profile if profile in PROFILES else "standard", "extras": bool(extras),
           "note": None, "title": title or "Fetching title…",
           "channel": None, "uploaded": None, "duration": None, "kind": None, "source": None,
           "status": "queued", "stage": "Waiting in line", "percent": None, "error": None, "saved": None,
           "device": None, "lease": None, "attempt": 0, "created": time.time(), "started": None, "finished": None}
    with lock:
        active = sum(1 for j in jobs.values() if j["status"] in ACTIVE)
        if capped and active >= MAX_ACTIVE:   # counted and added in one step: parallel requests can't pass it
            shutil.rmtree(job_dir(jid), ignore_errors=True)
            raise HTTPException(429, f"{active} videos are already waiting. Try again when some are done.")
        try:
            save(job)   # first: a job that could not be written must not stay in the list
        except OSError:
            shutil.rmtree(job_dir(jid), ignore_errors=True)
            raise HTTPException(507, "The server could not save this video (is its disk full?).") from None
        jobs[jid] = job
    prep_q.put(jid)
    return job


def fail_locked(job: dict, msg: str) -> None:
    """Mark the job failed; the caller holds the lock (so a check right before it still holds)."""
    clear_files(job["id"])
    job.update(status="failed", stage="Failed", error=msg[:500], finished=time.time(), lease=None, percent=None)
    save(job)


# Mark a job failed, for callers that do not hold the lock.
def fail(jid: str, msg: str) -> None:
    with lock:
        job = jobs.get(jid)
        if job:
            fail_locked(job, msg)


# ---------- prep: details, captions or audio ----------
def one_line(s, limit: int = 300) -> str | None:
    """Untrusted text from YouTube (title, channel) as one plain line: no control characters, no line breaks."""
    if not s:
        return None
    s = re.sub("[\u200e\u200f\u202a-\u202e\u2066-\u2069]", "", str(s))   # no right-to-left tricks
    return re.sub("[\x00-\x1f\x7f\u2028\u2029]+", " ", s).strip()[:limit] or None


def friendly(e: Exception) -> str:
    """yt-dlp's error as something the owner can act on."""
    msg = str(e).replace("ERROR: ", "").strip()
    low = msg.lower()
    for needle, text in (("private video", "This video is private."),
                         ("members", "This video is for channel members only."),
                         ("confirm your age", "YouTube wants a sign-in to confirm age for this video; it can't be fetched."),
                         ("not available in your country", "This video is blocked in this country."),
                         ("not a bot", "YouTube is asking for a bot check right now. Try again later."),
                         ("video unavailable", "This video is unavailable (removed or blocked)."),
                         ("premieres in", "This video has not premiered yet."),
                         ("live event will begin", "This live stream has not started yet.")):
        if needle in low:
            return text
    return f"YouTube refused or changed something: {msg[:300]}. If every link fails like this, Scribe-YT needs an update (newer yt-dlp)."


# yt-dlp settings for one job. Everything it downloads goes into the job folder, and it keeps no cache.
def ydl_opts(jid: str) -> dict:
    d = job_dir(jid)
    # The Python API reads no config files and loads no cookies. Only the YouTube extractors: the generic one
    # would fetch whatever address a page points to.
    return {"quiet": True, "no_warnings": True, "noprogress": True, "noplaylist": True, "socket_timeout": 30,
            "allowed_extractors": ["youtube", "youtube:.*"], "paths": {"home": str(d), "temp": str(d)},
            "outtmpl": {"default": "source.%(ext)s"}, "max_filesize": MAX_AUDIO_MB << 20, "format": "bestaudio/best",
            "cachedir": False, "progress_hooks": [download_guard(time.time())]}


def download_guard(started: float):
    """yt-dlp progress hook: stops a download that runs longer than SCRIBE_YT_PREP_TIMEOUT or grows past
    SCRIBE_YT_MAX_AUDIO_MB. max_filesize alone trusts Content-Length and is not checked for HLS/DASH fragments."""
    def hook(d: dict) -> None:
        if time.time() - started > PREP_SECONDS:
            raise ValueError(f"The download took longer than {PREP_SECONDS // 60} minutes.")
        if (d.get("downloaded_bytes") or 0) > MAX_AUDIO_MB << 20:
            raise ValueError(f"The audio is larger than {MAX_AUDIO_MB} MB.")
    return hook


def youtube_https(url: str) -> bool:
    """True only for https://<youtube.com or a sub-domain>/... with nothing that parsers read differently: no user
    name or password, no backslash, whitespace or control characters, no port other than 443."""
    if not isinstance(url, str) or not url.startswith("https://") or len(url) > 4096:
        return False
    if "\\" in url or any(ord(c) <= 32 or ord(c) == 127 for c in url):   # "@" (user name): netloc check below
        return False
    try:
        u = urlsplit(url)
        port = u.port
    except ValueError:
        return False
    host = (u.hostname or "").lower()
    return (u.scheme == "https" and u.netloc.lower() in (host, host + ":443") and port in (None, 443)
            and (host == "youtube.com" or host.endswith(".youtube.com")))


# A redirect could lead to an internal address, so none is followed.
# Proven: tests/test_audit.py "F-02 redirect is refused, its target never requested".
class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError("YouTube sent the captions from another address; not used.")


def fetch_captions(url: str) -> bytes:
    """The caption file: https, YouTube hosts only, no redirects, no proxy from the environment, at most 20 MB
    (bigger is refused, not cut)."""
    if not youtube_https(url):
        raise ValueError("YouTube gave an unexpected caption address; not used.")
    opener = urllib.request.build_opener(NoRedirect, urllib.request.ProxyHandler({}))
    with opener.open(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=30) as r:
        if r.status != 200 or not youtube_https(r.geturl()):
            raise ValueError("YouTube sent the captions from an unexpected address; not used.")
        ctype = (r.headers.get("Content-Type") or "").lower()
        if ctype and not ctype.startswith(("text/vtt", "text/plain", "application/octet-stream")):
            raise ValueError("YouTube sent something that is not a caption file; not used.")
        raw = r.read(MAX_VTT_BYTES + 1)
    if len(raw) > MAX_VTT_BYTES:
        raise ValueError("The caption file is larger than 20 MB; not used.")
    return raw


def pick_track(info: dict, language: str) -> tuple[str, str] | None:
    """(track name, vtt url) of the creator captions to use, or None (= transcribe the audio).
    'auto' uses the video's own language, and only when YouTube reports it; never a guess."""
    subs = {k: v for k, v in (info.get("subtitles") or {}).items() if k != "live_chat"}
    want = info.get("language") if language == "auto" else language
    if not want or not subs:
        return None
    base = want.split("-")[0].lower()
    names = sorted(subs, key=lambda k: (k.lower() != want.lower(), k.split("-")[0].lower() != base))
    for name in names:
        if name.split("-")[0].lower() != base:
            break
        for f in subs[name]:
            url = f.get("url") or ""
            if f.get("ext") == "vtt" and youtube_https(url):
                return name, url
    return None


def resolve_section(start, end, duration: float) -> tuple[float, float, int | None, int | None]:
    """The asked-for part checked against the real video. Returns (lo, hi) in seconds to transcribe and the
    (start, end) to store: start 0 and an end at/after the video's end become None, so None/None = whole video
    (old file name). Raises ValueError with a message for the page."""
    start = start if isinstance(start, int) and start > 0 else None
    end = end if isinstance(end, int) and end > 0 else None
    if start is not None and start >= duration:
        raise ValueError(f"Start ({transcript.clock(start)}) is after the end of this {transcript.clock(duration)} video.")
    if end is not None and end >= duration:
        end = None
    lo, hi = float(start or 0), float(end if end is not None else duration)
    if hi <= lo:
        raise ValueError("End must be after Start.")
    if hi - lo > MAX_HOURS * 3600:
        raise ValueError(f"The part to transcribe is longer than {MAX_HOURS:g} hours. Pick a Start and End.")
    return lo, hi, start, end


def captions_usable(segments: list, start: float, end: float) -> bool:
    """Captions (already cut to the section) cover most of [start, end) and have a plausible amount of text."""
    length = end - start
    if not segments or length <= 0:
        return False
    words = sum(len(t.split()) for _, t in segments)
    return segments[-1][0] - start >= length * CAPTION_MIN_COVER and words >= length / 60 * CAPTION_MIN_WORDS_PER_MIN


def to_audio(jid: str, src: Path, start: int, length: float, formats: str | None = None) -> Path:
    """16 kHz mono FLAC of [start, start + length): what speech-to-text needs, lossless, about 50 MB per hour (the
    worker downloads it; 32 kbit/s Opus cost accuracy with the 0.3.0 speech detection, see bench/README.md). -ss before -i seeks in the input; after that the output starts at 0, so the end is given as a
    length (-t), never as -to (which would then also count from the start and cut too much).
    formats: the only file formats ffmpeg may read it as (uploads)."""
    dest = job_dir(jid) / "audio.flac"
    seek = ["-ss", str(start)] if start else []
    need = int(min(length, MAX_HOURS * 3600) * 32_000)   # 16 kHz x 16 bit, the most the audio can take
    if shutil.disk_usage(JOBS).free - need < DISK_RESERVE // 2:
        raise RuntimeError("The server does not have enough free disk space to prepare this audio.")
    # -protocol_whitelist file: a crafted "audio" file (playlist) can't make ffmpeg open URLs (the option itself is
    # checked in tests/test_security.py; an attack over the network is untested). For uploads the format list also
    # stops playlists of local files. Proven: tests/test_upload.py "a hls playlist can't read another file".
    p = subprocess.Popen([FFMPEG, "-nostdin", "-y", "-loglevel", "error", "-protocol_whitelist", "file",
                          *(["-format_whitelist", formats] if formats else []), *seek, "-i", str(src), "-t", f"{min(length, MAX_HOURS * 3600):.3f}", "-vn", "-map_metadata", "-1", "-ac", "1", "-ar", "16000",
                          "-c:a", "flac", "-sample_fmt", "s16", str(dest)],
                         stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env={"PATH": os.environ.get("PATH", "")})
    tail = bytearray()   # only the end of the messages: a damaged file can produce them without end

    def drain() -> None:
        while block := p.stderr.read1(65536):
            tail.extend(block)
            del tail[:-8192]

    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    try:
        p.wait(timeout=FFMPEG_TIMEOUT)
    except subprocess.TimeoutExpired:
        p.terminate()   # ask first, then force
        try:
            p.wait(timeout=10)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()
        raise RuntimeError(f"Preparing the audio took longer than {FFMPEG_TIMEOUT // 60} minutes.") from None
    finally:
        reader.join(timeout=10)
        p.stderr.close()
    err = tail.decode("utf-8", "replace")
    if p.returncode != 0 or not dest.exists():
        raise RuntimeError("Could not read that audio: " + (err.strip().splitlines() or ["unknown error"])[-1])
    if dest.stat().st_size < 1000:   # only the FLAC header: nothing was cut out (silence compresses well, so keep it low)
        raise RuntimeError("That part of the video has (almost) no audio.")
    src.unlink(missing_ok=True)
    return dest


def probe_upload(src: Path) -> float:
    """Length in seconds of an uploaded file that has sound. Raises ValueError with a message for the page."""
    try:
        p = subprocess.run([FFPROBE, "-v", "error", "-protocol_whitelist", "file", "-format_whitelist", UPLOAD_FORMATS,
                            "-select_streams", "a", "-show_entries", "format=duration:stream=codec_type", "-of", "json", str(src)],
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=120,
                           env={"PATH": os.environ.get("PATH", "")})
    except subprocess.TimeoutExpired:
        raise ValueError("Reading this file took too long; it may be damaged.") from None
    try:
        info = json.loads(p.stdout or "{}") if p.returncode == 0 else None
    except ValueError:
        info = None
    if not info:
        raise ValueError("This file is not a video or audio file Scribe-YT can read (MP4, MOV, WebM, MP3, M4A, WAV...).")
    if not info.get("streams"):
        raise ValueError("This file has no sound, so there is nothing to transcribe.")
    try:
        duration = float((info.get("format") or {}).get("duration") or 0)
    except ValueError:
        duration = 0.0
    if not 0 < duration < 1e7:   # also refuses nan and inf
        raise ValueError("This file does not say how long it is; it can't be transcribed.")
    return duration


def prep_upload(jid: str, job: dict) -> None:
    """An uploaded file: its own sound track, never yt-dlp or the network."""
    src = job_dir(jid) / UPLOAD_NAME
    if not src.exists():   # the server stopped between preparing the audio and noting it
        raise ValueError("The uploaded file is gone. " + UPLOAD_AGAIN)
    update(jid, stage="Reading the file")
    duration = probe_upload(src)
    lo, hi, start, end = resolve_section(job.get("start"), job.get("end"), duration)
    update(jid, start=start, end=end, duration=duration, stage="Preparing the audio")
    to_audio(jid, src, int(lo), hi - lo, UPLOAD_FORMATS)
    audio_ready(jid, job)


# Hand the job over: from now on the worker may claim it.
def audio_ready(jid: str, job: dict) -> None:
    update(jid, kind="audio", source="speech-to-text", status="ready",
           stage=f"Waiting for {WORKER_NAME} (speech-to-text, about "
                 f"{'5 minutes' if job.get('profile') == 'careful' else 'a minute'} per hour of video)")


def take_for_prep(jid: str) -> dict | None:
    """The job, moved to 'prep' in one step under the lock; None if it was deleted (or taken) meanwhile."""
    with lock:
        job = jobs.get(jid)
        if not job or job["status"] != "queued":   # only once, even if it got into the queue twice
            return None
        job.update(status="prep", started=time.time())   # delete_job() refuses 'prep' from here on
        save(job)
    return job


# Everything the server does for one job. Uploads go to prep_upload(). For a link: read the details, check them, then
# use the creator's captions (only when switched on) or download the audio. Any error ends in 'failed' with a message.
def prep(jid: str) -> None:
    job = take_for_prep(jid)
    if job is None:
        return
    if is_upload(job):
        try:
            prep_upload(jid, job)
        except Exception as e:
            fail(jid, str(e).strip() or e.__class__.__name__)
        return
    import yt_dlp

    try:
        update(jid, stage="Reading the video's details")
        with yt_dlp.YoutubeDL(ydl_opts(jid)) as ydl:
            try:
                info = ydl.extract_info(watch_url(job["video_id"]), download=False)
            except yt_dlp.utils.DownloadError as e:
                raise ValueError(friendly(e)) from None
            if info.get("_type") == "playlist" or info.get("id") != job["video_id"]:
                raise ValueError("That link is not a single video.")
            if info.get("is_live") or info.get("live_status") in ("is_live", "is_upcoming", "post_live"):
                raise ValueError("Live streams can't be transcribed until YouTube has finished processing them.")
            duration = float(info.get("duration") or 0)
            if not duration:
                raise ValueError("YouTube does not say how long this video is; it can't be transcribed.")
            lo, hi, start, end = resolve_section(job.get("start"), job.get("end"), duration)
            update(jid, start=start, end=end)
            up = str(info.get("upload_date") or "")
            update(jid, title=one_line(info.get("title")) or job["video_id"], channel=one_line(info.get("channel") or info.get("uploader")),
                   uploaded=f"{up[:4]}-{up[4:6]}-{up[6:8]}" if re.fullmatch(r"\d{8}", up) else None, duration=duration)
            track = pick_track(info, job["language"]) if USE_CAPTIONS else None
            if track:
                update(jid, stage="Reading the creator's captions")
                try:
                    raw = fetch_captions(track[1])
                except (ValueError, OSError) as e:   # odd or refused caption file: transcribe the audio instead
                    print(f"{jid}: captions not used ({e})", flush=True)
                    raw = b""
                segs = transcript.parse_vtt(raw.decode("utf-8", "replace"))
                segs = [(t, x) for t, x in segs if lo <= t < hi]   # a cue belongs to the section if it starts in it
                if captions_usable(segs, lo, hi):
                    (job_dir(jid) / "segments.json").write_text(json.dumps(segs), encoding="utf-8")
                    update(jid, kind="captions", source="creator captions", language=track[0],
                           status="ready", stage=f"Waiting for {WORKER_NAME}")
                    return
            update(jid, stage="Downloading the audio (no usable creator captions)")
            try:
                ydl.process_info(info)
            except yt_dlp.utils.DownloadError as e:
                raise ValueError(friendly(e)) from None
        d = job_dir(jid)
        src = next((p for p in d.glob("source.*") if p.suffix not in (".part", ".ytdl")), None)
        if not src:
            raise RuntimeError("Download finished but no audio file was found.")
        update(jid, stage="Preparing the audio")
        to_audio(jid, src, int(lo), hi - lo)
        audio_ready(jid, job)
    except Exception as e:  # every failure goes to the page, the thread keeps running
        fail(jid, str(e).replace("ERROR: ", "").strip() or e.__class__.__name__)


# ---------- background threads (started at the end of this file) ----------
# One job at a time: a long download holds up the ones behind it.
def prep_loop() -> None:
    while True:
        jid = prep_q.get()
        try:            # one bad job (or a job deleted at the wrong moment) must never stop all preparing
            prep(jid)
        except Exception as e:
            print(f"prep {jid}: {e!r}", flush=True)


def housekeeping_loop() -> None:
    while True:
        time.sleep(60)
        try:
            housekeeping()
        except Exception as e:  # never let one bad job folder stop the cleanup for good
            print(f"housekeeping: {e}", flush=True)


# Every minute: take a job back from a worker whose lease ran out (failed after MAX_ATTEMPTS), and drop history older
# than KEEP_DAYS. Only the server's own record goes, never a saved transcript.
# Proven: tests/test_audit.py "F-12 housekeeping never fails a finished job".
def housekeeping() -> None:
    now = time.time()
    with lock:
        items = list(jobs.values())
    for j in items:
        if j["status"] == "working" and j.get("lease") and j["lease"] < now:
            with lock:   # look again: a heartbeat may have renewed the lease meanwhile
                expired = j["status"] == "working" and bool(j.get("lease")) and j["lease"] < time.time()
                last = int(j.get("attempt") or 0) >= MAX_ATTEMPTS
                if expired and not last:
                    j.update(status="ready", stage=f"Waiting for {WORKER_NAME} (it stopped answering)", lease=None)
                    save(j)
                elif expired:   # still under the lock: a result that just arrived can't be overwritten
                    fail_locked(j, f"{WORKER_NAME} stopped answering {MAX_ATTEMPTS} times while working on this video. "
                                   + (UPLOAD_AGAIN if is_upload(j) else "Use Run again in History to try once more."))
        if j["status"] in ("done", "failed") and j.get("finished") and now - j["finished"] > KEEP_DAYS * 86400:
            with lock:
                jobs.pop(j["id"], None)
            shutil.rmtree(job_dir(j["id"]), ignore_errors=True)


# ---------- web login ----------
# The first person to open the page creates the admin login (user + password); everyone after that gets
# a sign-in page. The password is kept only as a PBKDF2 hash in /data/login.json; a signed cookie keeps you
# signed in. `python scribe_yt.py reset-login` removes it, so the next visitor creates a new one.
# Outside the login on purpose: /login, /setup, the style sheet and fonts (the sign-in page needs them),
# /api/status (health check; only the version unless signed in) and /api/worker/* (worker token instead).
LOGIN_FILE = DATA / "login.json"
PBKDF2_ITER = 600_000
SESSION_DAYS = 30
COOKIE = "scribe_yt_session"
USER_RE = re.compile(r"[A-Za-z0-9._@-]{1,64}")
MIN_PW = 12
MAX_FAILS, FAIL_WINDOW = 10, 900
MAX_SMALL_BODY = 64 * 1024  # sign-in and worker requests
fails: dict[str, tuple[int, float]] = {}  # client address -> (sign-in attempts, time of the first one)
fails_lock = threading.Lock()


# PBKDF2 with a random salt. Stored as algorithm$iterations$salt$hash, so the iteration count can be raised later.
# Proven: tests/test_login.py "password stored only as PBKDF2 hash".
def hash_pw(pw: str, salt: bytes | None = None, iterations: int = PBKDF2_ITER) -> str:
    salt = salt if salt is not None else secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), salt, iterations)
    return f"pbkdf2_sha256${iterations}${salt.hex()}${digest.hex()}"


# Hash the typed password with the stored salt and compare in constant time.
def check_pw(pw: str, stored: str) -> bool:
    try:
        algo, iterations, salt, _ = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        return hmac.compare_digest(hash_pw(pw, bytes.fromhex(salt), int(iterations)), stored)
    except ValueError:
        return False


def get_login() -> dict | None:
    """{user, pw_hash, session_key} or None while nobody has set up the login yet. A damaged file raises
    (fails closed: nobody can sign in or create a new login until `reset-login`)."""
    try:
        return json.loads(LOGIN_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


def write_private(path: Path, data: dict) -> None:
    """Write a 0600 file under a temporary name (only the app's own user can read the hash)."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh)


def create_login(user: str, pw: str) -> str | None:
    """Save the first login and return its session key, or None if someone already set one. The complete file
    is hard-linked into place, which fails if login.json exists: the first one wins, and nobody ever reads a
    half-written file."""
    key = secrets.token_hex(32)
    tmp = DATA / f".login-{uuid.uuid4().hex}.tmp"
    write_private(tmp, {"user": user, "pw_hash": hash_pw(pw), "session_key": key, "created": time.time()})
    try:
        os.link(tmp, LOGIN_FILE)
        return key
    except FileExistsError:
        return None
    finally:
        tmp.unlink(missing_ok=True)


def end_all_sessions() -> None:
    """New session key: every signed-in browser (and any copied cookie) has to sign in again."""
    login = get_login()
    if not login:
        return
    login["session_key"] = secrets.token_hex(32)
    tmp = DATA / f".login-{uuid.uuid4().hex}.tmp"
    try:
        write_private(tmp, login)
        tmp.replace(LOGIN_FILE)
    finally:
        tmp.unlink(missing_ok=True)


# Forget the login. Old cookies stop working too, because the key that signed them is gone.
def reset_login() -> None:
    LOGIN_FILE.unlink(missing_ok=True)


# Cookie value: base64 of "user|expiry|signature". The user can read it but not change it.
def make_session(user: str, key: str, days: int = SESSION_DAYS) -> str:
    msg = f"{user}|{int(time.time()) + days * 86400}"
    sig = hmac.new(bytes.fromhex(key), msg.encode(), hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(f"{msg}|{sig}".encode()).decode()


def session_ok(value: str | None, login: dict | None) -> bool:
    """True if the cookie was signed with the current login's key, is for its user and has not expired."""
    if not value or not login:
        return False
    try:
        user, exp, sig = base64.urlsafe_b64decode(value.encode()).decode().rsplit("|", 2)
        want = hmac.new(bytes.fromhex(login["session_key"]), f"{user}|{exp}".encode(), hashlib.sha256).hexdigest()
        # as bytes: comparing text raises an error on other than plain ASCII, and the cookie is the visitor's to change
        return hmac.compare_digest(sig.encode(), want.encode()) and user == login["user"] and int(exp) > time.time()
    except (ValueError, UnicodeDecodeError, KeyError):
        return False


def take_attempt(addr: str) -> bool:
    """Check the limit and count this sign-in attempt in one step (under the lock, before the password check),
    so parallel attempts cannot pass the limit. False = over the limit. A successful sign-in clears the count.
    Behind a reverse proxy every client shares the proxy's address, so ten wrong guesses lock everyone out for
    15 minutes (accepted: open Scribe-YT by IP address meanwhile)."""
    with fails_lock:
        if len(fails) > 1000:   # old entries only: keep the table small
            for k in [k for k, (_, t) in fails.items() if time.time() - t > FAIL_WINDOW]:
                fails.pop(k, None)
        n, first = fails.get(addr, (0, 0.0))
        if time.time() - first > FAIL_WINDOW:
            n, first = 0, time.time()
        if n >= MAX_FAILS:
            return False
        fails[addr] = (n + 1, first)
        return True


def parse_networks(raw: str) -> list:
    """"192.0.2.10, 198.51.100.0/24" -> [ip_network]. Anything that is not an IP address or network is
    refused (left out, with a warning in the log), so a typo never trusts more than intended."""
    out = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            out.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            print(f"SCRIBE_YT_TRUSTED_PROXIES: {part!r} is not an IP address or network, ignored", flush=True)
    return out


TRUSTED_PROXIES = parse_networks(TRUSTED_PROXIES_RAW)
warned_proxies: set[str] = set()


def peer_trusted(addr: str) -> bool:
    """True when the TCP peer is in SCRIBE_YT_TRUSTED_PROXIES (an IPv4-mapped IPv6 address counts as IPv4)."""
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return any(ip in n for n in TRUSTED_PROXIES)


def scheme(request: Request) -> str:
    """How the browser reached the page. "https" when uvicorn itself serves TLS, or when the request came from a
    SCRIBE_YT_TRUSTED_PROXIES address that says so in X-Forwarded-Proto. From any other client that header is
    ignored (logged once per address, so a missing proxy entry is easy to find). Proven: tests/test_login.py."""
    if request.url.scheme == "https":
        return "https"
    # the LAST value is the one the trusted proxy added; earlier ones came from the client
    vals = request.headers.getlist("x-forwarded-proto")
    proto = vals[-1].split(",")[-1].strip().lower() if vals else ""
    peer = request.client.host if request.client else ""
    if proto in ("http", "https") and peer_trusted(peer):
        return proto
    if proto == "https" and peer not in warned_proxies and len(warned_proxies) < 100:
        warned_proxies.add(peer)
        print(f"web: {peer} says the page is https (X-Forwarded-Proto) but is not in SCRIBE_YT_TRUSTED_PROXIES; "
              "ignored. If it is your reverse proxy, add its address to SCRIBE_YT_TRUSTED_PROXIES", flush=True)
    return "http"


# The paths that work without a login. Keep this list short; every other path needs the session cookie. The /fonts/
# prefix is safe only because guard() refuses ".." first. Proven: tests/test_audit.py "F-06 GET ... without login".
def is_public(path: str) -> bool:
    return path in ("/login", "/setup", "/api/login", "/api/setup", "/api/status", "/style.css",
                    "/logo.svg", "/apple-touch-icon.png") \
        or path.startswith("/fonts/")




# ---------- web ----------
# No /docs or /openapi.json: they would show the API without a login.
# Proven: tests/test_security.py "no /openapi.json".
app = FastAPI(title="Scribe-YT", version=VERSION, docs_url=None, redoc_url=None, openapi_url=None)


# A Host header is a name or address with at most a port. Anything after that is refused, not cut off.
HOST_V6 = re.compile(r"\[([0-9a-f:.]+)\](?::\d{1,5})?\Z")
HOST_NAME = re.compile(r"([a-z0-9._-]+)(?::\d{1,5})?\Z")


def host_ok(host_header: str) -> bool:
    """The Host header names localhost, an IP address or SCRIBE_YT_ALLOWED_HOSTS, with at most a numeric port."""
    host = host_header.strip().lower()
    m = HOST_V6.match(host)
    if m:
        try:
            ipaddress.IPv6Address(m.group(1))
            return True
        except ValueError:
            return False
    m = HOST_NAME.match(host)
    if not m:
        return False
    name = m.group(1)
    if name == "localhost" or name in ALLOWED_HOSTS:
        return True
    try:
        ipaddress.IPv4Address(name)
        return True
    except ValueError:
        return False


# Every answer, refusals too, carries the browser protections. Proven: tests/test_security.py "protection headers on every answer".
@app.middleware("http")
async def guard(request: Request, call_next):
    return headers(await checked(request, call_next))


async def checked(request: Request, call_next):
    """Checks every request before any handler runs, in this order:
    1. the page answers only under an IP, localhost or SCRIBE_YT_ALLOWED_HOSTS (DNS rebinding);
    2. every change needs the X-Scribe-YT header, which a foreign web page can't send without a CORS preflight
       that this app never allows (CSRF);
    3. size limit: every request body here is small (64 KB), except a file sent to POST /api/upload by someone who is
       already signed in (checked first, so nobody else can send more than 64 KB; the route has its own limit);
    4. the login: everything except the few public paths needs a valid session cookie.
    The worker API skips 1, 2 and 4: it has its own token, checked here first (so nobody else can make the server
    read a body) and again in each worker route."""
    path = request.scope["path"]   # decoded, as the static files see it (request.url.path re-encodes "\\" as %5C)
    request.state.signed_in = False
    # "/fonts/../index.html": the prefix checks below would see /fonts/, the static files would serve index.html
    if "\\" in path or any(seg in (".", "..") for seg in path.split("/")) or "//" in path:
        return JSONResponse({"detail": "Bad path."}, status_code=400)
    worker = path.startswith("/api/worker/")
    if worker:
        try:
            worker_auth(request.headers.get("x-worker-token"))
        except HTTPException as e:
            await asyncio.sleep(1)   # guessing the (32+ character) token stays slow
            return JSONResponse({"detail": e.detail}, status_code=e.status_code)
    else:
        if not host_ok(request.headers.get("host", "")):
            return JSONResponse({"detail": "Unknown host name. Add it to SCRIBE_YT_ALLOWED_HOSTS."}, status_code=421)
        if request.method not in ("GET", "HEAD") and request.headers.get("x-scribe-yt") != "1":
            return JSONResponse({"detail": "Missing X-Scribe-YT header."}, status_code=403)
    # A chunked body has no length to check up front and would be read whole before any limit applies.
    if "transfer-encoding" in request.headers:
        return JSONResponse({"detail": "Send a Content-Length (chunked bodies are not accepted)."}, status_code=411)
    upload = not worker and request.method == "POST" and path == "/api/upload"
    if upload and not session_ok(request.cookies.get(COOKIE), get_login()):   # close: don't read the file behind it
        return headers(JSONResponse({"detail": "Sign in first."}, status_code=401, headers={"Connection": "close"}))
    try:
        size = int(request.headers.get("content-length") or 0)
        too_big = size < 0 or (size > MAX_SMALL_BODY and not upload)
    except ValueError:
        too_big = True
    if too_big:
        return JSONResponse({"detail": "Request is too large."}, status_code=413, headers={"Connection": "close"})
    if worker:
        return await call_next(request)
    login = get_login()
    request.state.signed_in = session_ok(request.cookies.get(COOKIE), login)
    if request.state.signed_in or is_public(path):
        return headers(await call_next(request))
    if path.startswith("/api/"):
        return headers(JSONResponse({"detail": "Sign in first."}, status_code=401))
    return headers(RedirectResponse("/setup" if login is None else "/login", status_code=303))


def headers(resp):
    """Pages can't be framed by other sites, types aren't guessed, links don't leak the address."""
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Content-Security-Policy"] = ("default-src 'self'; script-src 'self' 'unsafe-inline'; "
                                               "style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; object-src 'none'; "
                                               "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
    return resp


# --- Checks shared by the job routes
# What the page sends for a link. Uploads send the same options in the address (add_upload).
class UrlJob(BaseModel):
    url: str
    language: str = "auto"
    start: str = ""   # "", "90", "1:30" or "1:02:30"
    end: str = ""
    profile: str = "standard"   # standard | careful (a second model checks the first and marks where they differ)
    extras: bool = False        # also save .json, .srt and .vtt


# 'auto' or a language code. It ends up as an argument of the speech-to-text program, so nothing else passes.
# Proven: tests/test_security.py "bad language refused -> 400".
def check_language(lang: str) -> str:
    lang = (lang or "auto").strip()
    if not LANG.match(lang):
        raise HTTPException(400, "Language: 'auto' or a code such as en, es, pt-BR.")
    return lang


# A job as the page sees it, without the lease time.
def public(job: dict) -> dict:
    return {k: v for k, v in job.items() if k != "lease"}


@app.get("/api/status")
def status(request: Request):
    """Public health check: only the version unless signed in (the worker's name may be a person's name)."""
    if not request.state.signed_in:
        return {"version": VERSION}
    online = time.time() - worker_seen["at"] < 60
    proto = worker_seen["protocol"]
    return {"version": VERSION, "worker": {"name": WORKER_NAME, "online": online, "device": worker_seen["device"],
                                           "outdated": online and (proto or 0) < WORKER_PROTOCOL,
                                           "uploads": not online or (proto or 0) >= UPLOAD_PROTOCOL},
            "max_upload_mb": MAX_UPLOAD_MB}


# ---------- sign-in routes ----------
class Credentials(BaseModel):
    user: str = ""
    password: str = ""
    password2: str = ""


# Set (or with max_age 0, clear) the session cookie. HttpOnly: page scripts can't read it. SameSite=strict: other
# sites can't use it. Secure when the page came over https, so it never travels over plain http.
# Proven: tests/test_login.py "cookie HttpOnly + SameSite=strict".
def session_cookie(response: JSONResponse, request: Request, value: str, max_age: int) -> None:
    secure = scheme(request) == "https"
    response.set_cookie(COOKIE, value, max_age=max_age, path="/", httponly=True, samesite="strict", secure=secure)


@app.get("/login")
@app.get("/setup")
def login_page(request: Request):
    """One page for both: it reads the address to know which form to show."""
    want = "/setup" if get_login() is None else "/login"
    if request.url.path != want:
        return RedirectResponse(want, status_code=303)
    return FileResponse(APP_DIR / "static" / "login.html")


@app.post("/api/setup")
def setup(body: Credentials, request: Request):
    """Create the one admin login. Only while none exists; the first one wins."""
    if get_login() is not None:
        raise HTTPException(409, "A login already exists. Sign in instead.")
    user = body.user.strip()
    if not USER_RE.fullmatch(user):
        raise HTTPException(400, "User name: 1-64 letters, digits, dot, dash, underscore or @.")
    if len(body.password) < MIN_PW:
        raise HTTPException(400, f"The password needs at least {MIN_PW} characters.")
    if body.password != body.password2:
        raise HTTPException(400, "The two passwords are different.")
    key = create_login(user, body.password)
    if not key:
        raise HTTPException(409, "A login already exists. Sign in instead.")  # someone else was a moment faster
    print(f"web login created for user {user}", flush=True)
    r = JSONResponse({"ok": True})
    session_cookie(r, request, make_session(user, key), SESSION_DAYS * 86400)
    return r


# Sign in. The attempt is counted before the password is checked. Proven: tests/test_login.py
# "11th attempt blocked even with the right password -> 429".
@app.post("/api/login")
def login(body: Credentials, request: Request):
    current = get_login()
    if current is None:
        raise HTTPException(409, "No login exists yet. Open the page to create one.")
    addr = request.client.host if request.client else "?"
    if not take_attempt(addr):
        raise HTTPException(429, "Too many failed sign-ins. Wait 15 minutes.")
    # both compares always run (& not and): the answer time does not tell whether the user name was right
    if hmac.compare_digest(body.user.strip().encode(), current["user"].encode()) & check_pw(body.password, current["pw_hash"]):
        with fails_lock:
            fails.pop(addr, None)
        r = JSONResponse({"ok": True})
        session_cookie(r, request, make_session(current["user"], current["session_key"]), SESSION_DAYS * 86400)
        return r
    print(f"web sign-in failed from {addr}", flush=True)
    raise HTTPException(401, "Wrong user name or password.")


@app.post("/api/logout")
def logout(request: Request):
    """Signs out every browser (new session key), not only this one. Needs a signed-in browser (middleware)."""
    end_all_sessions()
    r = JSONResponse({"ok": True})
    session_cookie(r, request, "", 0)
    return r


# ---------- job routes (login needed, checked in guard) ----------
# All jobs, newest first. The page and the History page both read this.
@app.get("/api/jobs")
def list_jobs():
    with lock:
        return [public(j) for j in sorted(jobs.values(), key=lambda j: j["created"], reverse=True)]


def check_options(language: str, start_text: str, end_text: str, profile: str) -> tuple[str, int | None, int | None]:
    """(language, start, end) for a new job, the same rules for links and uploads; 400 with a plain message if not."""
    lang = check_language(language)
    try:
        start, end = parse_time(start_text), parse_time(end_text)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    if end == 0:
        raise HTTPException(400, "End must be after the start of the video.")
    if start is not None and end is not None and end <= start:
        raise HTTPException(400, "End must be after Start.")
    if end is not None and end - (start or 0) > MAX_HOURS * 3600:
        raise HTTPException(400, f"The part to transcribe is longer than {MAX_HOURS:g} hours.")
    if profile not in PROFILES:
        raise HTTPException(400, "Quality: Standard or Careful.")
    return lang, start or None, end


# Add a YouTube link. The real title replaces "Fetching title" once the details are read.
@app.post("/api/jobs")
def add_url(body: UrlJob):
    vid = video_id(body.url)
    if not vid:
        if "instagram.com/" in body.url.lower():
            raise HTTPException(400, "Instagram doesn't let Scribe-YT fetch its videos. Save the reel, then choose the file here.")
        raise HTTPException(400, "Paste the link of one YouTube video (youtube.com/watch?v=…, youtu.be/…, /shorts/ or /live/).")
    lang, start, end = check_options(body.language, body.start, body.end, body.profile)
    return public(new_job(vid, lang, start, end, capped=True, profile=body.profile, extras=body.extras))


def reserve_upload(size: int) -> str:
    """Every limit, checked before a byte of the file is read; returns the id of a fresh job folder. The folder has no
    job.json until the file is complete, so load_jobs() removes it if the server stops halfway.
    Proven: tests/test_upload.py "none of these left a folder or a job" and "restart: a half-received file is removed"."""
    if size <= 0:
        raise HTTPException(400, "That file is empty.")
    if size > MAX_UPLOAD_MB << 20:
        raise HTTPException(413, f"That file is larger than {MAX_UPLOAD_MB} MB.")
    if time.time() - worker_seen["at"] < 60 and (worker_seen["protocol"] or 0) < UPLOAD_PROTOCOL:
        raise HTTPException(409, f"Scribe-YT on {WORKER_NAME} needs updating before it can take uploaded files.")
    with lock:
        if len(uploads) >= MAX_UPLOADS:
            raise HTTPException(429, f"{MAX_UPLOADS} files are already being uploaded. Try again when one is done.")
        active = sum(1 for j in jobs.values() if j["status"] in ACTIVE) + len(uploads)
        if active >= MAX_ACTIVE:
            raise HTTPException(429, f"{active} videos are already waiting. Try again when some are done.")
        if shutil.disk_usage(JOBS).free - sum(uploads.values()) - size < DISK_RESERVE:
            raise HTTPException(507, "The server does not have enough free disk space for this file.")
        jid = uuid.uuid4().hex[:12]
        job_dir(jid).mkdir(parents=True)
        uploads[jid] = size
    return jid


async def receive(request: Request, dest: Path, size: int) -> str:
    """Stream the request body to dest (never the whole file in memory) and return its sha256. Exactly `size` bytes or
    an error. Disk writes run in a thread, so the page and the worker keep being answered."""
    digest, got, buf = hashlib.sha256(), 0, bytearray()

    def write(data: bytes) -> None:
        fh.write(data)
        digest.update(data)

    stream = request.stream().__aiter__()
    deadline = time.monotonic() + UPLOAD_SECONDS
    with dest.open("xb") as fh:
        while True:
            try:
                chunk = await asyncio.wait_for(stream.__anext__(), min(UPLOAD_IDLE_SECONDS, max(0.0, deadline - time.monotonic())))
            except StopAsyncIteration:
                break
            except (asyncio.TimeoutError, ClientDisconnect):
                raise HTTPException(400, "The upload stopped before the file was complete. Choose the file again.") from None
            got += len(chunk)
            if got > size:
                raise HTTPException(400, "The upload was longer than announced.")
            buf += chunk
            if len(buf) >= 1 << 20:
                await run_in_threadpool(write, bytes(buf))
                buf.clear()
        if buf:
            await run_in_threadpool(write, bytes(buf))
    if got != size:
        raise HTTPException(400, "The upload stopped before the file was complete. Choose the file again.")
    return digest.hexdigest()


@app.post("/api/upload")
async def add_upload(request: Request, title: str = "", language: str = "auto", start: str = "", end: str = "",
                     profile: str = "standard", extras: bool = False):
    """A video or audio file as the raw request body (signed in only: see guard). The options are in the address, so
    they are checked before the file is read."""
    lang, s, e = check_options(language, start, end, profile)
    size = int(request.headers.get("content-length") or 0)   # a number: the guard checked it
    jid = reserve_upload(size)
    kept = False
    try:
        sha = await receive(request, job_dir(jid) / UPLOAD_NAME, size)
        # an 11-character id like a YouTube one (it goes into the file name); the same file always gets the same id
        # not capped: its place was counted in reserve_upload(); links added meanwhile must not cost a received file
        job = new_job("u" + sha[:10], lang, s, e, profile=profile, extras=extras, upload=jid,
                      title=one_line(title, 200) or "Uploaded video")
        kept = True
        return public(job)
    finally:   # also when the browser goes away: no half file, no slot that stays taken
        with lock:
            uploads.pop(jid, None)
        if not kept:
            shutil.rmtree(job_dir(jid), ignore_errors=True)


# Find a job by id, or 404. The pattern check keeps "../" out of folder names.
# Proven: tests/test_security.py "bad job id never reaches a job folder".
def get_job(jid: str) -> dict:
    if not JOB_ID.match(jid) or jid not in jobs:
        raise HTTPException(404, "No such job.")
    return jobs[jid]


# Run again = a new job with the same video and options. The history record is checked like new input, because it may
# come from an older version.
@app.post("/api/jobs/{jid}/rerun")
def rerun(jid: str):
    job = get_job(jid)
    if job["status"] not in ("done", "failed"):
        raise HTTPException(409, "This video is still being worked on.")
    if is_upload(job):
        raise HTTPException(400, UPLOAD_AGAIN)
    if not VIDEO_ID.match(str(job.get("video_id"))):
        raise HTTPException(400, "This history entry has no valid video.")
    lang = str(job.get("requested_language") or "auto")   # what the owner chose, not the caption track found
    start, end = job.get("start"), job.get("end")   # the same section; prep checks it against the video again
    start = start if isinstance(start, int) and start > 0 else None
    end = end if isinstance(end, int) and end > 0 else None
    # rows from before 0.3.0 have no profile/extras: Standard, no extra files (and they are now transcribed from audio)
    profile = job.get("profile") if job.get("profile") in PROFILES else "standard"
    return public(new_job(job["video_id"], lang if LANG.match(lang) else "auto", start, end, capped=True,
                          profile=profile, extras=job.get("extras") is True))


@app.delete("/api/jobs/{jid}")
def delete_job(jid: str):
    """Removes the job (or the history entry). Never touches a transcript saved in MyDrive."""
    get_job(jid)
    with lock:   # check and remove in one step: the worker may be claiming it right now
        job = jobs.get(jid)
        if job and job["status"] in ("prep", "working"):
            raise HTTPException(409, "This video is being worked on. Remove it when it is finished.")
        jobs.pop(jid, None)
    shutil.rmtree(job_dir(jid), ignore_errors=True)
    return {"ok": True}


# ---------- worker API (GPU PC) ----------
def claimed(jid: str, attempt: int) -> dict:
    """The job, if this worker still holds it: same attempt number (fences late answers from a claim that was handed out
    again since). A job that went back to 'ready' with the same attempt (the server restarted, or the lease ran out
    moments before) is still this worker's: nobody else has claimed it, and it goes on instead of starting over.
    The caller holds `lock`. Proven: tests/test_security.py "restart: the same worker goes on"."""
    job = get_job(jid)
    if job["status"] == "ready" and attempt > 0 and attempt == job.get("attempt"):
        job.update(status="working", lease=time.time() + LEASE_SECONDS)
        save(job)
    if job["status"] != "working" or attempt != job.get("attempt"):
        raise HTTPException(409, "Job is no longer assigned.")
    return job


# The worker's shared secret. No token set on the server = nobody gets in. Compared in constant time.
# Proven: tests/test_security.py "worker route bad token -> 401".
def worker_auth(token: str | None) -> None:
    if not WORKER_TOKEN or not token or not secrets.compare_digest(token.encode("utf-8", "replace"), WORKER_TOKEN.encode()):
        raise HTTPException(401, "Bad worker token.")


# The worker asks for work every few seconds; this also shows it is online. Hands out the oldest ready job it can handle,
# with a lease and a new attempt number.
@app.post("/api/worker/next")
def worker_next(x_worker_token: str | None = Header(None), x_worker_device: str | None = Header(None),
                x_worker_protocol: str | None = Header(None)):
    worker_auth(x_worker_token)
    # protocol 3 (0.3.0) knows profiles, extra files and the new text layout; an older worker would ignore them (and
    # protocol 1 would write a section with wrong times), so it gets no jobs and the page says it needs updating
    raw = (x_worker_protocol or "").strip()
    proto = int(raw) if raw.isascii() and raw.isdigit() and len(raw) < 4 else 0
    worker_seen.update(at=time.time(), device=re.sub(r"[^A-Za-z0-9._-]", "", x_worker_device or "")[:40] or None,
                       protocol=proto)
    if proto < WORKER_PROTOCOL:
        return {"job": None}
    with lock:
        # an upload waits for a worker that knows uploads; it never holds up the YouTube videos behind it
        ready = sorted((j for j in jobs.values() if j["status"] == "ready"
                        and (proto >= UPLOAD_PROTOCOL or not is_upload(j))), key=lambda j: j["created"])
        if not ready:
            return {"job": None}
        job = ready[0]
        attempt = int(job.get("attempt") or 0) + 1
        job.update(status="working", lease=time.time() + LEASE_SECONDS, attempt=attempt, percent=None,
                   stage=f"Writing the transcript on {WORKER_NAME}" if job["kind"] == "captions" else f"Starting speech-to-text on {WORKER_NAME}")
        save(job)
    keys = ("id", "video_id", "url", "title", "channel", "uploaded", "duration", "kind", "source", "language", "start", "end", "origin")
    return {"job": {**{k: job.get(k) for k in keys}, "attempt": attempt,
                    "profile": job.get("profile") if job.get("profile") in PROFILES else "standard",
                    "extras": job.get("extras") is True}}


# A sign of life with a line and a percentage for the page. Renews the lease.
@app.post("/api/worker/jobs/{jid}/progress")
def worker_progress(jid: str, stage: str = Form(...), device: str = Form(""), percent: str = Form(""),
                    attempt: int = Form(...), x_worker_token: str | None = Header(None)):
    worker_auth(x_worker_token)
    worker_seen["at"] = time.time()
    with lock:   # checked and changed in one step: a late heartbeat can't touch a job that finished meanwhile
        job = claimed(jid, attempt)
        stage = one_line(stage, 120) or job["stage"]
        # never goes back within one stage; the next one (the second pass, the processor after the card) starts anew
        before = job.get("percent") if stage == job["stage"] else None
        try:
            pct = max(0, min(100, int(float(percent))), before or 0)
        except (ValueError, OverflowError):
            pct = before
        job.update(stage=stage, device=device if device in ("gpu", "cpu") else job.get("device"),
                   percent=pct, lease=time.time() + LEASE_SECONDS)
        save(job)
    return {"ok": True}


@app.get("/api/worker/jobs/{jid}/input")
def worker_input(jid: str, attempt: int, x_worker_token: str | None = Header(None)):
    """audio.flac (speech-to-text jobs; audio.opus if prepared by 0.2.x) or segments.json (creator captions)."""
    worker_auth(x_worker_token)
    with lock:
        job = claimed(jid, attempt)
    name = "segments.json" if job["kind"] == "captions" else "audio.flac"
    if name == "audio.flac" and not (job_dir(jid) / name).exists() and (job_dir(jid) / "audio.opus").exists():
        name = "audio.opus"
    f = job_dir(jid) / name
    if not f.exists():
        raise HTTPException(410, "The prepared file is missing. " + (UPLOAD_AGAIN if is_upload(job) else "Use Run again."))
    return FileResponse(f, filename=name)


@app.post("/api/worker/jobs/{jid}/result")
def worker_result(jid: str, saved: str = Form(...), language: str = Form(""), device: str = Form(""),
                  attempt: int = Form(...), note: str = Form(""), x_worker_token: str | None = Header(None)):
    """The worker saved the transcript into its synced MyDrive folder; only the file name comes back. The prepared
    audio/captions are removed only now, when the save is confirmed for the current attempt."""
    worker_auth(x_worker_token)
    worker_seen["at"] = time.time()
    with lock:   # checked and finished in one step: lease expiry can't requeue or fail it in between
        job = claimed(jid, attempt)
        lang = language if LANG.match(language or "") else job.get("language")
        job.update(status="done", stage="Saved to MyDrive", saved=one_line(saved, 300), language=lang, percent=100,
                   note=one_line(note, 200),
                   device=device if device in ("gpu", "cpu") else job.get("device"), lease=None, finished=time.time())
        save(job)
        try:
            clear_files(jid)   # only after "done" is on disk: a crash in between would lose the input of an unfinished job
        except OSError as e:   # the video is done all the same; load_jobs() clears it at the next start
            print(f"{jid}: could not remove its prepared files: {e}", flush=True)
    return {"ok": True}


# The worker gave up on this job; its message goes to the page.
@app.post("/api/worker/jobs/{jid}/fail")
def worker_fail(jid: str, error: str = Form(...), attempt: int = Form(...),
                x_worker_token: str | None = Header(None)):
    worker_auth(x_worker_token)
    with lock:
        job = claimed(jid, attempt)
        fail_locked(job, f"Failed on {WORKER_NAME}: {one_line(error, 400) or 'unknown error'}")
    return {"ok": True}


# ---------- command line ----------
# `python scribe_yt.py reset-login` (in Docker: docker exec scribe-yt python scribe_yt.py reset-login) removes the
# web login; the next person to open the page creates a new one. The server itself runs under uvicorn.
if __name__ == "__main__":
    if sys.argv[1:] == ["reset-login"]:
        reset_login()
        print("Web login removed. The next person to open the page creates a new one.")
        sys.exit(0)
    sys.exit("Usage: python scribe_yt.py reset-login   (the server runs with: uvicorn scribe_yt:app)")

# ---------- start (uvicorn imports this file) ----------
# The static files are mounted last, so they never hide an API route.
load_jobs()
for target in (prep_loop, housekeeping_loop):
    threading.Thread(target=target, daemon=True, name=target.__name__).start()
app.mount("/", StaticFiles(directory=APP_DIR / "static", html=True), name="static")
