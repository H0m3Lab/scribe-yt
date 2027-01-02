r"""Scribe-YT GPU worker: asks the Scribe-YT server for videos, writes their transcripts into a MyDrive folder.

Runs at boot on the GPU PC. Settings (environment, set in serve-worker.cmd / worker.env):
  SCRIBE_YT_URL            server address, must be https://, e.g. https://scribe.example.org
  SCRIBE_YT_WORKER_TOKEN   shared secret (same as the server's)
  SCRIBE_YT_SAVE_DIR       where transcripts go, e.g. C:\MyDrive\Scribe-YT (the MyDrive app syncs them)
  SCRIBE_YT_MODEL, SCRIBE_YT_MODEL_REVISION, SCRIBE_YT_GPU_MIN_FREE_MB, SCRIBE_YT_GPU_WAIT_SECONDS, SCRIBE_YT_KEEP_FAILED_DAYS,
  SCRIBE_YT_GPU_SHARE, SCRIBE_YT_CPU_THREADS, SCRIBE_YT_CPU_FALLBACK (limits for a PC someone is using),
  SCRIBE_YT_CHECK_MODEL, SCRIBE_YT_CHECK_REVISION, SCRIBE_YT_CHECK_MIN_FREE_MB (the Careful profile's second pass)
Only outgoing connections; nothing listens on this PC.

Started by serve-worker.cmd (boot task), on Linux by scribe-yt-worker.service (setup-linux.sh). Reads and writes: work\<job id> (temporary), models\, SCRIBE_YT_SAVE_DIR.
Runs: transcribe.py (speech-to-text) and nvidia-smi. Text layout: transcript.py; places to check: quality.py.
Not trusted: the audio and its words, titles, and the server's answers as far as they name files (checked in run_job).
"""
from __future__ import annotations

import json
import math
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import requests

import quality
import transcript

# --- Settings
HERE = Path(__file__).resolve().parent
ROOT = Path(os.environ.get("SCRIBE_YT_ROOT", HERE.parent))
WORK = ROOT / "work"
MODELS = ROOT / "models"
URL = os.environ.get("SCRIBE_YT_URL", "").rstrip("/")
TOKEN = os.environ.get("SCRIBE_YT_WORKER_TOKEN", "")
MODEL = os.environ.get("SCRIBE_YT_MODEL", "large-v3-turbo")
# the tested model files (Hugging Face commit of mobiuslabsgmbh/faster-whisper-large-v3-turbo); change with MODEL
MODEL_REVISION = os.environ.get("SCRIBE_YT_MODEL_REVISION", "0a363e9161cbc7ed1431c9597a8ceaf0c4f78fcf")
# Careful profile: a second pass with full large-v3 (Systran/faster-whisper-large-v3 at this commit, ~3 GB, ~4.2 GB of
# graphics memory); measured 2026-12-16 at ~17x real time on an RTX 3080
CHECK_MODEL = os.environ.get("SCRIBE_YT_CHECK_MODEL", "large-v3")
CHECK_REVISION = os.environ.get("SCRIBE_YT_CHECK_REVISION", "edaa852ec7e145841d8ffdb056a99866b5f0a478")
CHECK_MIN_FREE_MB = int(os.environ.get("SCRIBE_YT_CHECK_MIN_FREE_MB", "5500"))
# speech detection: measured best on every benchmark clip (a third fewer missed words than the defaults 0.5 / 400 ms)
VAD_THRESHOLD, VAD_PAD_MS = 0.35, 800
EXTRA_EXTS = (".json", ".srt", ".vtt")
GPU_MIN_FREE_MB = int(os.environ.get("SCRIBE_YT_GPU_MIN_FREE_MB", "3500"))
GPU_WAIT_SECONDS = int(os.environ.get("SCRIBE_YT_GPU_WAIT_SECONDS", "600"))
# For a PC someone is using: the share of the time speech-to-text may keep the graphics card busy (10-100 %), how many
# processor threads it may use (0 = the library decides), and 0 = never switch to the processor: wait for the card.
GPU_SHARE = min(100, max(10, int(os.environ.get("SCRIBE_YT_GPU_SHARE", "100"))))
CPU_THREADS = max(0, int(os.environ.get("SCRIBE_YT_CPU_THREADS", "0")))
CPU_FALLBACK = os.environ.get("SCRIBE_YT_CPU_FALLBACK", "1") != "0"
MEMORY_TRIES = 20   # CPU_FALLBACK=0: how often the main pass starts again after the card ran out of memory
# Windows: other programs go first (no effect elsewhere)
LOW_PRIORITY = getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)
SAVE_DIR = Path(os.environ.get("SCRIBE_YT_SAVE_DIR", r"C:\MyDrive\Scribe-YT" if os.name == "nt" else str(ROOT / "save" / "Scribe-YT")))
KEEP_FAILED_DAYS = int(os.environ.get("SCRIBE_YT_KEEP_FAILED_DAYS", "7"))  # 0 = keep for ever
HEARTBEAT_SECONDS = 20   # progress + lease renewal (the percent on the page)
STALL_SECONDS = 1200   # GPU: no new text for this long (model loaded) = the speech-to-text is stuck
STALL_SECONDS_CPU = 3600   # the processor needs about real time, so 20 minutes of music or silence is normal there
LOAD_SECONDS = 1800    # first run downloads the model (~1.6 GB)
# The server's answers name files on this PC, so ids are checked here again.
JOB_ID = re.compile(r"^[a-f0-9]{12}\Z")
VIDEO_ID = re.compile(r"^[A-Za-z0-9_-]{11}\Z")
LANG = re.compile(r"^[a-z]{2,3}(-[A-Za-z0-9]{2,8})?\Z")
MAX_INPUT_BYTES = 800 << 20   # FLAC 16 kHz mono is at most ~115 MB per hour (6 h limit)
MAX_CAPTION_BYTES = 20 << 20  # captions are read into memory whole
MAX_EXISTING_BYTES = 50 << 20
# Names Windows keeps for devices; a file can't have them, with or without an extension.
RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
# protocol 2 = knows sections (start/end); 3 = profiles, extra files, word times (0.3.0): the server gives jobs
# only to workers that know what they ask for; 4 = uploaded files, which have no link (0.4.0)
H = {"X-Worker-Token": TOKEN, "X-Worker-Device": socket.gethostname(), "X-Worker-Protocol": "4"}


# --- Small helpers
def log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def api(method: str, path: str, **kw) -> requests.Response:
    """Every call carries the token: HTTPS only, and never follow a redirect somewhere else.
    Proven: tests/test_worker.py "F-07 redirect from the server is an error"."""
    kw.setdefault("timeout", 60)
    r = requests.request(method, f"{URL}{path}", headers=H, allow_redirects=False, **kw)
    if 300 <= r.status_code < 400:   # raise_for_status() lets these through: a login page is not a success
        r.close()
        raise requests.HTTPError(f"unexpected redirect {r.status_code} from the server", response=r)
    return r


# Free graphics memory in MB. 0 when nvidia-smi fails, which sends the job to the processor in the end.
def gpu_free_mb() -> int:
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=15, env=child_env()).stdout
        return int(out.strip().splitlines()[0])
    except Exception as e:   # say so in the log: the page would only show "busy", for ever with CPU_FALLBACK=0
        log(f"could not read the graphics card's free memory (nvidia-smi): {e!r}")
        return 0


# Environment for child processes (nvidia-smi, transcribe.py): an allow-list, so nothing else set on the PC (other
# apps' keys, the worker token) reaches a program that parses files from the internet.
CHILD_ENV_KEYS = ("PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC", "TEMP", "TMP", "TMPDIR", "HOME",
                  "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "LOCALAPPDATA", "APPDATA", "PROGRAMDATA", "ALLUSERSPROFILE",
                  "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432", "COMMONPROGRAMFILES", "COMMONPROGRAMW6432",
                  "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "PROCESSOR_IDENTIFIER", "PROCESSOR_LEVEL", "OS",
                  "USERNAME", "COMPUTERNAME", "TZ", "LANG", "LC_ALL", "LC_CTYPE", "XDG_CACHE_HOME", "NVIDIA_VISIBLE_DEVICES",
                  "NVIDIA_DRIVER_CAPABILITIES", "HF_HOME", "HF_HUB_CACHE", "HF_HUB_OFFLINE")  # no HF_ prefix: HF_TOKEN
CHILD_ENV_PREFIXES = ("CUDA_", "CT2_")


def child_env() -> dict:
    """Environment for child processes: only CHILD_ENV_KEYS / CHILD_ENV_PREFIXES, never the worker token.
    Proven: tests/test_worker.py "child env is an allow-list" and "a real child process can't see the token"."""
    return {k: v for k, v in os.environ.items()
            if (k.upper() in CHILD_ENV_KEYS or k.upper().startswith(CHILD_ENV_PREFIXES)) and not k.startswith("SCRIBE_YT_")}


def progress(job: dict, stage: str, device: str = "", percent: float | None = None) -> bool:
    """Report a stage and renew the lease. False = the server no longer gives us this job."""
    try:
        r = api("POST", f"/api/worker/jobs/{job['id']}/progress", timeout=30,
                data={"stage": stage, "device": device, "attempt": job["attempt"],
                      "percent": "" if percent is None else f"{percent:.0f}"})
        if r.status_code in (404, 409):   # removed, or handed to another try
            return False
        r.raise_for_status()
    except requests.RequestException as e:
        log(f"progress {job['id']}: {e}")
    return True


# Other programs share the graphics card: wait up to GPU_WAIT_SECONDS for free memory, then use the processor
# (CPU_FALLBACK=0: keep waiting).
def pick_device(job: dict) -> str:
    deadline = time.time() + GPU_WAIT_SECONDS
    while gpu_free_mb() < GPU_MIN_FREE_MB:
        if CPU_FALLBACK and time.time() >= deadline:
            return "cpu"
        if not progress(job, "Waiting for the graphics card (it is busy)"):
            raise Lost("the server gave this video to someone else")
        time.sleep(15)
    return "cuda"


# --- File names and saving
def safe_title(title: str) -> str:
    """A title that is a valid Windows file name: no control or reserved characters, no reserved device name, no
    trailing dots/spaces, at most 100 characters (room for ' [id] (n).txt' and the hidden partial name)."""
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f\u200e\u200f\u202a-\u202e\u2066-\u2069]', "", str(title or ""))
    s = re.sub(r"\s+", " ", s).strip()[:100].rstrip(" .")
    if s.split(".")[0].strip().upper() in RESERVED:
        s = "_" + s
    return s or "video"


def section(job: dict) -> tuple[int, int | None]:
    """(start, end) in seconds of the part to transcribe; (0, None) = the whole video."""
    start, end = job.get("start"), job.get("end")
    start = start if isinstance(start, int) and not isinstance(start, bool) and start > 0 else 0
    end = end if isinstance(end, int) and not isinstance(end, bool) and end > start else None
    return start, end


def dots(seconds: int) -> str:
    """0.12.30: a time that can be part of a Windows file name (no colons)."""
    return transcript.clock(seconds).replace(":", ".")


# "Title [video id].txt", with the times added when only a part was transcribed.
def file_name(job: dict) -> str:
    vid, (start, end) = job.get("video_id"), section(job)
    part = ""
    if start and end is not None:
        part = f" {dots(start)}-{dots(end)}"
    elif start:
        part = f" from {dots(start)}"
    elif end is not None:
        part = f" to {dots(end)}"
    return f"{safe_title(job.get('title'))} [{vid}]{part}.txt"


STAMP_LINE = re.compile(r"^\[\d+:\d\d:\d\d\] ", re.M)


def same_key(text: str) -> str:
    """What makes two transcript files 'the same' for reuse: the profile (Standard / Careful) and the recognized words.
    Ignored: the 'Made:' date, the check lines and [?] marks (a retry can skip the check pass the first try ran), the
    reason a check pass was skipped. Older files without a Profile line compare whole, minus 'Made:'."""
    m = STAMP_LINE.search(text)
    head = (text[:m.start()] if m else text).splitlines()[1:]   # header lines only: never the title line
    prof = next((ln[9:] for ln in head if ln.startswith("Profile: ")), None)
    if prof is None:
        return "\n".join(line for line in text.splitlines() if not line.startswith("Made: "))
    # a checked Careful transcript never reuses one whose check pass was skipped, so the two get different keys (the
    # other way round is fine: existing_same() lets a skipped one reuse a checked one)
    kind = prof.split(" ")[0] + (" skipped" if "skipped" in prof else " checked" if prof.startswith("Careful") else "")
    sec = next((ln for ln in head if ln.startswith("Section: ")), "Section: whole video")
    return kind + "\n" + sec + "\n" + quality.strip_marks(text[m.start():] if m else "")


def existing_same(vid: str, text: str, title: str | None = None) -> Path | None:
    """A transcript of this video already in the save folder with the same text (a lost result report made the
    server hand the job out again): reuse it instead of writing a '(2)' copy (see same_key).
    title (uploads): only files saved under this title, so the same file sent again with a better title gets its own file."""
    want = {same_key(text)}
    first, _, rest = next(iter(want)).partition("\n")
    if first == "Careful skipped":   # an already checked transcript of the same words is better: reuse that too
        want.add("Careful checked\n" + rest)
    for f in SAVE_DIR.glob(f"*[[]{vid}[]]*.txt"):
        if title is not None and not f.name.startswith(f"{safe_title(title)} [{vid}]"):
            continue
        try:   # a file someone saved in another encoding, or a huge one, is simply not the same text
            if f.is_file() and f.stat().st_size <= MAX_EXISTING_BYTES and same_key(f.read_text(encoding="utf-8")) in want:
                return f
        except (OSError, UnicodeDecodeError):
            continue
    return None


def unhide(path: Path) -> None:
    """Clear the Windows hidden flag (set on the temporary file, kept by the link/rename)."""
    if os.name == "nt":
        import ctypes
        k = ctypes.windll.kernel32
        attrs = k.GetFileAttributesW(str(path))
        if attrs != -1 and attrs != 0xFFFFFFFF and attrs & 2:
            k.SetFileAttributesW(str(path), (attrs & ~2) or 0x80)


def hide(path: Path) -> None:
    """Windows: mark the temporary file hidden, so sync apps and Explorer leave it alone (the dot alone doesn't)."""
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.kernel32.SetFileAttributesW(str(path), 2)   # FILE_ATTRIBUTE_HIDDEN
        except Exception:
            pass


def save_folder_gone() -> bool:
    """Linux: the service holds on to the save folder. True when the sync app deleted and made it again: nothing
    can be saved into the deleted one any more. Proven: tests/test_worker.py "a deleted save folder is noticed"."""
    try:
        return os.name != "nt" and SAVE_DIR.is_dir() and SAVE_DIR.stat().st_nlink == 0
    except OSError:
        return False


def place(name: str, text: str, also: tuple[str, ...] = ()) -> Path:
    """Write the transcript into the save folder. Never overwrites (adds (2), (3)...), and the synced folder never
    sees a half-written file: it is written under a hidden temporary name first, then renamed. also: extensions of
    extra files that will get the same name (.json...): a number is used only when all of those names are free too.
    Proven: tests/test_worker.py "place never overwrites" and "F-14 planted partial file untouched, transcript saved"."""
    SAVE_DIR.mkdir(parents=True, exist_ok=True)
    root = SAVE_DIR.resolve()
    stem, suffix = name.rsplit(".", 1)
    for n in range(1, 100):
        dest = SAVE_DIR / (name if n == 1 else f"{stem} ({n}).{suffix}")
        if dest.resolve().parent != root:
            raise RuntimeError("unsafe file name")
        if any(p.resolve().parent != root for p in (dest.with_suffix(e) for e in also)):
            raise RuntimeError("unsafe file name")
        if os.path.lexists(dest) or any(os.path.lexists(dest.with_suffix(e)) for e in also):   # a broken link counts too
            continue
        if write_new(dest, text):
            return dest
    raise RuntimeError("Too many files with that name in the save folder.")


def put_extra(dest: Path, text: str) -> None:
    """An extra file next to its transcript, same name: written only when that name is free (a reused transcript
    keeps the extras it already has; missing ones are added)."""
    if dest.resolve().parent != SAVE_DIR.resolve():
        raise RuntimeError("unsafe file name")
    if not os.path.lexists(dest):
        write_new(dest, text)


def write_new(dest: Path, text: str) -> bool:
    """Write text to dest via a hidden temporary file; False when dest appeared meanwhile (never overwritten)."""
    # a fresh temp file of our own (O_EXCL: never one that is already there), hidden before any text goes in
    tmp = SAVE_DIR / f".{dest.name}.{secrets.token_hex(4)}.scribe-yt-partial"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o644)   # on Linux the sync app runs as somebody else and must read it
    try:
        hide(tmp)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:   # same line endings as before
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())   # on disk before it gets its real name (power cut: no empty transcript)
        try:
            os.link(tmp, dest)   # fails if dest exists, on every system: no clobber
        except FileExistsError:
            return False
        except OSError:
            os.rename(tmp, dest)   # file systems without hard links (Windows refuses an existing target)
        unhide(dest)   # the hidden flag belongs to the file, not the name: clear it, or Explorer never shows it
        return True
    except FileExistsError:
        return False
    finally:
        if tmp.exists():
            os.remove(tmp)


# --- Speech-to-text (transcribe.py in a child process)
def read_segments(path: Path) -> list[dict]:
    """The pieces transcribe.py streamed (one JSON object per line); a broken line is skipped."""
    out = []
    if path.exists():
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                d = json.loads(line)
                seg = {"start": float(d["start"]), "end": float(d.get("end", d["start"])), "text": str(d["text"])}
                if not (math.isfinite(seg["start"]) and math.isfinite(seg["end"])):
                    continue
                for k in ("logprob", "nospeech", "ratio"):
                    if isinstance(d.get(k), (int, float)) and math.isfinite(d[k]):
                        seg[k] = float(d[k])
                ws = d.get("words")
                if isinstance(ws, list):
                    seg["words"] = [[float(w[0]), float(w[1]), str(w[2]), float(w[3])] for w in ws
                                    if isinstance(w, list) and len(w) == 4
                                    and all(isinstance(x, (int, float)) and math.isfinite(x) for x in (w[0], w[1], w[3]))]
                    if len(seg["words"]) != len(ws):   # a word was unusable: keep the text, drop the word times
                        seg.pop("words")
                out.append(seg)
            except (ValueError, KeyError, TypeError, IndexError):
                continue
    return out


def run_pass(job: dict, d: Path, device: str, model: str, revision: str, tag: str, stage: str,
             check: bool = False) -> tuple[list[dict], str, str, str | None]:
    """Run transcribe.py once, renewing the lease and reporting the percent while it works. The segments it streams
    to <tag>.jsonl stay in the work folder if anything fails. Returns (segments, language, device used, skipped
    reason). check=True (the Careful pass): never switches to the processor and has its own, shorter time limit."""
    # the audio is already cut to the section: limits and percent use the section's length
    start, end = section(job)
    duration = max(0.0, float(end if end is not None else (job.get("duration") or 0)) - start)
    seg_file, out_file, err_file = d / f"{tag}.jsonl", d / f"{tag}.out", d / f"{tag}.log"
    args = [sys.executable, "-E", "-s", str(HERE / "transcribe.py"), "--input", str(d / "audio.input"), "--out", str(seg_file),
            "--model", model, "--revision", revision, "--models-dir", str(MODELS), "--device", device,
            "--vad-threshold", str(VAD_THRESHOLD), "--vad-pad-ms", str(VAD_PAD_MS)]
    if check or not CPU_FALLBACK:
        args.append("--no-cpu-fallback")
    args += ["--gpu-share", str(GPU_SHARE), "--cpu-threads", str(CPU_THREADS)]
    if job.get("language") and LANG.match(job["language"]):
        args += ["--language", job["language"].split("-")[0].lower()]   # speech-to-text knows "pt", not "pt-BR"
    # time limit from the video's length: GPU does an hour in about a minute (large-v3: ~3.5), the CPU roughly real time
    # a lower GPU share makes it that much slower
    slower = 100 / GPU_SHARE if device == "cuda" else 1
    limit = LOAD_SECONDS + duration * ((1 if device == "cuda" else 4) if not check else 0.2) * slower
    with out_file.open("w", encoding="utf-8") as out, err_file.open("w", encoding="utf-8", errors="replace") as err:
        p = subprocess.Popen(args, stdout=out, stderr=err, env=child_env(), cwd=str(d),
                             creationflags=LOW_PRIORITY)
        t0 = last_beat = last_growth = time.time()
        last_size, stall, on_cpu = -1, STALL_SECONDS if device == "cuda" else STALL_SECONDS_CPU, device == "cpu"
        try:
            while p.poll() is None:
                time.sleep(5)
                now = time.time()
                if not on_cpu and "device=cpu" in out_file.read_text(encoding="utf-8", errors="replace"):
                    # the graphics card ran out of memory: it starts over on the processor, with the processor's time
                    on_cpu, stall, last_growth, last_size = True, STALL_SECONDS_CPU, now, -1
                    limit = (now - t0) + LOAD_SECONDS + duration * 4
                if now - t0 > limit:
                    raise RuntimeError(f"speech-to-text took longer than {limit // 60:.0f} minutes")
                size = seg_file.stat().st_size if seg_file.exists() else 0
                if size != last_size:
                    last_size, last_growth = size, now
                elif seg_file.exists() and now - last_growth > stall:
                    raise RuntimeError(f"speech-to-text made no progress for {stall // 60} minutes")
                if now - last_beat > HEARTBEAT_SECONDS:
                    last_beat = now
                    segs = read_segments(seg_file)
                    pct = min(99.0, segs[-1]["start"] / duration * 100) if segs and duration else None
                    text = stage + (" (slow mode: the graphics card is busy, using the processor)" if on_cpu else "")
                    if not progress(job, text, "cpu" if on_cpu else "gpu", pct):
                        raise Lost("the server gave this video to someone else")
        finally:
            if p.poll() is None:
                p.kill()
                p.wait(30)
    lines = out_file.read_text(encoding="utf-8", errors="replace").strip().splitlines()
    try:
        res = json.loads(lines[-1]) if lines else {}
    except ValueError:
        res = {}
    if p.returncode == 0 and res.get("skipped"):
        return [], "", "", str(res["skipped"])[:80]
    if p.returncode != 0 or "language" not in res:
        tail = (err_file.read_text(encoding="utf-8", errors="replace").strip().splitlines() or ["unknown error"])[-1]
        raise RuntimeError(res.get("error") or tail)
    return read_segments(seg_file), str(res["language"]), res.get("device", "gpu"), None


def speech_to_text(job: dict, d: Path, device: str) -> tuple[list[dict], str, str]:
    """The main pass (large-v3-turbo). Returns (segments, language, device used)."""
    stage = "Speech-to-text" + (" (pass 1 of 2)" if job.get("profile") == "careful" else "")
    for _ in range(MEMORY_TRIES):
        segs, language, dev, skipped = run_pass(job, d, device, MODEL, MODEL_REVISION, "segments", stage)
        if not skipped:
            return segs, language, dev
        # only with CPU_FALLBACK=0: another program took the card's memory meanwhile; wait for it and start over
        log(f"{job['id']} the graphics card ran out of memory, trying again")
        if not progress(job, "Waiting for the graphics card (it is busy)"):
            raise Lost("the server gave this video to someone else")
        time.sleep(60)
        device = pick_device(job)
    raise RuntimeError("the graphics card kept running out of memory")


class Lost(RuntimeError):
    """The server gave this video to another worker (lease lost): stop, never report."""


def check_pass(job: dict, d: Path, main_device: str) -> tuple[list[dict] | None, str | None]:
    """The Careful profile's second pass with large-v3. Optional: anything that goes wrong (graphics card busy or out
    of memory, the ~3 GB model download failing, a time-out) skips it and the main transcript is saved anyway.
    Returns (segments, None) or (None, reason it was skipped)."""
    if main_device != "gpu":
        return None, "the graphics card was busy (pass 1 ran on the processor)"
    if gpu_free_mb() < CHECK_MIN_FREE_MB:   # read right before loading; no waiting, it is optional
        return None, "the graphics card was busy"
    try:
        segs, _, dev, skipped = run_pass(job, d, "cuda", CHECK_MODEL, CHECK_REVISION, "check",
                                         "Checking against large-v3 (pass 2 of 2; the first time downloads it, ~3 GB)", check=True)
    except Lost:
        raise
    except Exception as e:   # optional work: whatever went wrong, the main transcript is still saved
        log(f"{job['id']} check pass skipped: {e!r}")
        return None, "the check pass failed (" + transcript.clean(str(e), markup=False)[:80] + ")"
    if skipped:
        return None, "the graphics card ran out of memory" if "memory" in skipped else skipped
    if dev != "gpu":
        return None, "the graphics card was busy"
    if not segs:
        return None, "the check model heard no speech"
    return segs, None


def on_video_clock(segs: list[dict], job: dict) -> list[dict]:
    """The cut audio starts at 0: move every time (piece, words) to the video's clock, and drop pieces that start at or
    after the end of the section (the same edge as captions)."""
    offset, end = section(job)
    out = []
    for s in segs:
        if end is not None and s["start"] + offset >= end:
            continue
        s = dict(s, start=s["start"] + offset, end=s["end"] + offset)
        if s.get("words"):
            s["words"] = [[w[0] + offset, w[1] + offset, w[2], w[3]] for w in s["words"]]
        out.append(s)
    return out


# --- Header lines that say how the transcript was made
def settings_line(job: dict, careful_ran: bool) -> str:
    base = f"{MODEL}, beam 5, speech detection {VAD_THRESHOLD:g} / {VAD_PAD_MS} ms padding, word times"
    return base + (f"; check pass {CHECK_MODEL}" if careful_ran else "")


def profile_line(job: dict, skipped: str | None) -> str:
    if job.get("profile") != "careful":
        return "Standard"
    if skipped:
        return f"Careful (check pass skipped: {skipped})"
    return f"Careful (checked against {CHECK_MODEL})"


def job_options(job: dict) -> None:
    """profile / extras come from the server (0.3.0); an older server sends neither: Standard, no extra files."""
    job["profile"] = job.get("profile") if job.get("profile") in ("standard", "careful") else "standard"
    job["extras"] = job.get("extras") is True


# --- One job from claim to report. An error before the transcript is saved ends in a fail report; after that the job is
# only retried, never marked failed by the worker.
def run_job(job: dict) -> None:
    jid, vid = str(job.get("id")), str(job.get("video_id"))
    # the server is trusted (token), but its answers still name files on this PC: check them
    if not JOB_ID.match(jid) or not VIDEO_ID.match(vid) or job.get("kind") not in ("captions", "audio") \
            or not isinstance(job.get("attempt"), int):
        log(f"server sent an invalid job: {job!r}")
        return
    job_options(job)
    upload = job.get("origin") == "upload"   # a file the owner uploaded: there is no link to write
    job["url"] = None if upload else f"https://www.youtube.com/watch?v={vid}"   # rebuilt here: the file never links anywhere else
    dur = job.get("duration")
    if not isinstance(dur, (int, float)) or not math.isfinite(dur) or not 0 <= dur <= 48 * 3600:
        job["duration"] = None
    d = WORK / jid
    shutil.rmtree(d, ignore_errors=True)
    d.mkdir(parents=True)
    dest = None
    began = time.time()
    try:
        captions = job["kind"] == "captions"
        progress(job, "Fetching the captions" if captions else "Fetching the audio")
        with api("GET", f"/api/worker/jobs/{jid}/input", params={"attempt": job["attempt"]}, stream=True, timeout=120) as r:
            r.raise_for_status()
            got = 0
            cap = MAX_CAPTION_BYTES if captions else MAX_INPUT_BYTES
            with (d / ("segments.json" if captions else "audio.input")).open("wb") as fh:   # FLAC or Opus: read by content
                for chunk in r.iter_content(1 << 20):
                    got += len(chunk)
                    if got > cap:
                        raise RuntimeError("the prepared file from the server is too large")
                    fh.write(chunk)
        check_segs, skipped = None, None
        if captions:
            segs = [{"start": float(t), "text": str(s)} for t, s in json.loads((d / "segments.json").read_text(encoding="utf-8"))
                    if isinstance(t, (int, float)) and math.isfinite(t)]
            language, dev = str(job.get("language") or ""), ""
        else:
            device = pick_device(job)
            progress(job, "Speech-to-text" + ("" if device == "cuda" else " (slow mode: the graphics card is busy)"),
                     "gpu" if device == "cuda" else "cpu", 0)
            segs, language, dev = speech_to_text(job, d, device)
            segs = on_video_clock(segs, job)
            if job["profile"] == "careful" and segs:
                check_segs, skipped = check_pass(job, d, dev)
        if not segs:
            raise RuntimeError("no speech was found in this video")
        if check_segs is not None:
            try:   # comparing is optional too: any problem there = check pass skipped, never a failed video
                check_segs = on_video_clock(check_segs, job)
                pieces, checks = quality.build(segs, check_segs, captions=captions)
            except Exception as e:
                log(f"{job['id']} comparison failed, saved without it: {e!r}")
                check_segs, skipped = None, "comparing the two passes failed"
        if check_segs is None:
            pieces, checks = quality.build(segs, None, captions=captions)
        meta = {"title": job.get("title"), "channel": job.get("channel"), "uploaded": job.get("uploaded"),
                "url": job["url"], "duration": job.get("duration"), "section": section_label(job),
                "source": "creator captions" if captions else f"speech-to-text ({MODEL})",
                "language": language, "made": time.strftime("%Y-%m-%d")}
        extra = []
        if not captions:
            careful_ran = job["profile"] == "careful" and check_segs is not None
            meta.update(profile=profile_line(job, skipped), settings=settings_line(job, careful_ran))
            extra = quality.check_lines(checks, transcript.clock, careful_ran if job["profile"] == "careful" else None)
            if job["profile"] == "careful" and not careful_ran:
                extra = ["Check: not run (the second model did not run; the lines below are from the main pass only)"] + extra
        text = transcript.render(meta, pieces, extra, dedup=captions)
        if not progress(job, "Saving to MyDrive", dev):
            raise Lost("the server gave this video to someone else")
        exts = EXTRA_EXTS if job["extras"] else ()
        dest = existing_same(vid, text, str(job.get("title") or "") if upload else None) or place(file_name(job), text, exts)
        if exts:
            extras = make_extras(job, meta, segs, check_segs, checks, skipped, language, time.time() - began)
            for ext, body in extras.items():
                put_extra(dest.with_suffix(ext), body)
        note = f"check pass skipped: {skipped}" if job["profile"] == "careful" and skipped else ""
        report_saved(job, dest, language, dev, note)
        log(f"{jid} done ({dev or 'captions'}{', ' + job['profile'] if not captions else ''}): {dest}")
        shutil.rmtree(d, ignore_errors=True)  # keep the folder (with its logs and partial text) only when it failed
    except Exception as e:
        log(f"{jid} failed: {e}")
        if dest is not None:   # the transcript is saved: never mark the video failed (the server retries, reusing it)
            return
        try:
            api("POST", f"/api/worker/jobs/{jid}/fail", timeout=30, data={"error": str(e)[:400], "attempt": job["attempt"]})
        except requests.RequestException:
            pass


# Seconds -> 01:02:03,456 (.srt) or 01:02:03.456 (.vtt).
def srt_time(t: float, sep: str = ",") -> str:
    ms = max(0, int(round(t * 1000)))
    return f"{ms // 3600000:02d}:{ms % 3600000 // 60000:02d}:{ms % 60000 // 1000:02d}{sep}{ms % 1000:03d}"


def make_extras(job: dict, meta: dict, segs: list[dict], check_segs, checks: list[dict], skipped: str | None,
                language: str, seconds: float) -> dict[str, str]:
    """The optional .json / .srt / .vtt (same pieces, same video clock). Subtitles carry the words without [?] marks."""
    start, end = section(job)
    cues = []
    for i, s in enumerate(segs):
        t1 = s.get("end") or (segs[i + 1]["start"] if i + 1 < len(segs) else s["start"] + 5)
        # one safe line per cue: no line breaks or "-->" from the text can start a fake cue or style block
        cue = transcript.clean(quality.segment_text(s), markup=False).replace("-->", "->")
        if cue:
            cues.append((s["start"], max(t1, s["start"] + 0.5), cue))
    srt = "\n".join(f"{n}\n{srt_time(a)} --> {srt_time(b)}\n{t}\n" for n, (a, b, t) in enumerate(cues, 1))
    vtt = "WEBVTT\n\n" + "\n".join(f"{srt_time(a, '.')} --> {srt_time(b, '.')}\n{t}\n" for a, b, t in cues)
    careful = job["profile"] == "careful"
    models = [] if job["kind"] == "captions" else [{"role": "main", "name": MODEL, "revision": MODEL_REVISION,
               "settings": {"beam_size": 5, "condition_on_previous_text": False, "vad_threshold": VAD_THRESHOLD,
                            "vad_speech_pad_ms": VAD_PAD_MS, "word_timestamps": True}}]
    if careful and check_segs is not None and models:
        models.append({"role": "check", "name": CHECK_MODEL, "revision": CHECK_REVISION, "settings": models[0]["settings"]})
    data = {
        "schema": "scribe-yt/1",
        "note": "scores are the model's own confidence, not a measured accuracy; 'alternative' is what the check model "
                "heard (unverified), never part of 'text'",
        "title": job.get("title"), "url": job.get("url"), "video_id": job.get("video_id"), "channel": job.get("channel"),
        "uploaded": job.get("uploaded"), "duration": job.get("duration"),
        "section": {"start": start, "end": end}, "language": language,
        "source": meta.get("source"), "profile": job["profile"], "check_pass": (None if not careful else
                                                                                 ("skipped: " + skipped if skipped else "ran")),
        "models": models, "processed_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "processing_seconds": round(seconds, 1),
        "segments": [{"start": s["start"], "end": s.get("end"), "text": quality.segment_text(s),
                      **({"scores": {k: s[k] for k in ("logprob", "nospeech", "ratio") if k in s}} if "logprob" in s else {}),
                      **({"words": s["words"]} if s.get("words") else {})} for s in segs],
        "checks": [{"n": c["n"], "start": c["start"], "end": c["end"], "words": c["words"], "flags": c["reasons"],
                    **({"alternative": c["alt"]} if c.get("alt") else {})} for c in checks],
    }
    return {".json": json.dumps(data, ensure_ascii=False, indent=1, allow_nan=False) + "\n", ".srt": srt, ".vtt": vtt}


def section_label(job: dict) -> str:
    """Header line for a part of the video: '0:12:30 - 0:45:00', '0:12:30 - end (0:58:10)', 'start - 0:45:00'."""
    start, end = section(job)
    c = transcript.clock
    if start and end is not None:
        return f"{c(start)} - {c(end)}"
    if start:
        dur = job.get("duration")
        return f"{c(start)} - end" + (f" ({c(float(dur))})" if isinstance(dur, (int, float)) and dur else "")
    if end is not None:
        return f"start - {c(end)}"
    return ""


def report_saved(job: dict, dest: Path, language: str, dev: str, note: str = "") -> None:
    """Tell the server where the transcript went; a few tries, because the file is already saved."""
    for n in range(3):
        try:
            r = api("POST", f"/api/worker/jobs/{job['id']}/result",
                    data={"saved": f"{SAVE_DIR.name}/{dest.name}", "language": language, "device": dev,
                          "attempt": job["attempt"], "note": note})
            if r.status_code in (404, 409):   # removed or handed to another try meanwhile: the file stays
                log(f"{job['id']} saved {dest} but the server no longer holds this attempt")
                return
            r.raise_for_status()
            return
        except requests.RequestException as e:
            log(f"{job['id']} result report failed ({e}), try {n + 1} of 3")
            time.sleep(10 * (n + 1))
    log(f"{job['id']} saved {dest}, but the server could not be told; it will hand the video out again and the file is reused")


def clean_work() -> None:
    """Remove the work folders of videos that failed more than KEEP_FAILED_DAYS ago, and hidden partial files in
    the save folder older than an hour (left by a crash or power cut mid-save). Only touches names this app makes.
    Proven: tests/test_worker.py "old half-written file removed, a fresh one and the owner's files stay"."""
    now = time.time()
    if KEEP_FAILED_DAYS > 0:
        for d in WORK.iterdir():
            try:
                if JOB_ID.match(d.name) and d.is_dir() and not d.is_symlink() and not d.is_junction() \
                        and now - d.stat().st_mtime > KEEP_FAILED_DAYS * 86400:
                    shutil.rmtree(d)
                    log(f"removed the work folder of failed video {d.name}")
            except OSError as e:
                log(f"could not remove {d}: {e}")
    if SAVE_DIR.is_dir():
        for f in SAVE_DIR.glob(".*.scribe-yt-partial"):
            try:
                if f.is_file() and now - f.stat().st_mtime > 3600:
                    f.unlink()
                    log(f"removed a half-written file {f.name}")
            except OSError as e:
                log(f"could not remove {f}: {e}")


# --- Main loop: ask for a job every 5 seconds, wait longer (up to 2 minutes) while the server can't be reached.
# Refuses to start with a plain http address: the token would travel readable.
# Proven: tests/test_worker.py "plain http server address refused".
def main() -> None:
    if not URL.startswith("https://") or not TOKEN:
        sys.exit("SCRIBE_YT_URL must be an https:// address and SCRIBE_YT_WORKER_TOKEN must be set (worker.env).")
    WORK.mkdir(parents=True, exist_ok=True)
    MODELS.mkdir(parents=True, exist_ok=True)
    log(f"Scribe-YT worker on {socket.gethostname()} -> {URL}, model {MODEL}, GPU free {gpu_free_mb()} MB")
    backoff = 5
    next_clean = 0.0
    while True:
        if save_folder_gone():
            sys.exit("The save folder was deleted and made again: starting over with the new one.")    # systemd restarts the worker
        try:
            if time.time() >= next_clean:
                next_clean = time.time() + 3600
                clean_work()
            r = api("POST", "/api/worker/next", timeout=30)
            r.raise_for_status()
            job = r.json().get("job")
            backoff = 5
            if job:
                log(f"job {job.get('id')}: {job.get('title')}")
                run_job(job)
                continue
        except (requests.RequestException, ValueError) as e:
            log(f"server not reachable: {e}")
            backoff = min(backoff * 2, 120)
            time.sleep(backoff)
            continue
        except Exception as e:  # never let one bad answer stop the worker
            log(f"unexpected error: {e}")
            time.sleep(30)
            continue
        time.sleep(5)


if __name__ == "__main__":
    main()
