# CLAUDE.md: Scribe-YT

Guide for AI coding agents (and humans) working on this repository. Organization rules:
https://github.com/H0m3Lab/.github/blob/main/STANDARDS.md

## Purpose

Paste a YouTube link (or upload a video/audio file) and get the full transcript with timestamps as a text file, saved into a folder a sync app
already watches (so it appears on every PC). For one household on a home network. General purpose (talks,
lectures, sermons for Bible study, interviews): nothing topic-specific.

## Architecture

Two programs that talk over HTTPS; the worker only makes outgoing calls. Built on the Splitarr pattern.

- **Server** `app/scribe_yt.py` (FastAPI, Docker, always on): web page + JSON API, job queue, yt-dlp. Jobs are JSON
  files in `/data/jobs/<id>/job.json`. Threads: `prep_loop` (details, then creator captions -> `segments.json`
  or audio -> `audio.flac`, 16 kHz mono lossless), `housekeeping_loop` (lease expiry, MAX_ATTEMPTS, history expiry). One prep thread:
  a long download holds up the jobs behind it (accepted for v1).
- **Worker** `worker/worker.py` (Windows PC with an NVIDIA GPU, boot task): polls `/api/worker/next`, fetches
  the input, runs `worker/transcribe.py` (faster-whisper) in a child process for audio jobs, formats with
  `worker/transcript.py`, writes the file into `SCRIBE_YT_SAVE_DIR`, reports the file name.
- `worker/transcript.py` is the ONE formatter (VTT parser + paragraphs + header). The Dockerfile copies it into
  the server image; in the repository the server imports it from `worker/`.

Job states: `queued` -> `prep` -> `ready` (kind `captions` or `audio`) -> `working` (claimed, lease + attempt
number) -> `done` / `failed`. Caption rule (only with `SCRIBE_YT_USE_CAPTIONS=1`): creator captions (never automatic ones, never `live_chat`) in the
chosen language; with "auto" only when YouTube reports the video's language; they must cover 70% of the length
and have 20+ words a minute, else speech-to-text.

Sections (0.2.0): a job may carry `start`/`end` (seconds, `None` = from the beginning / to the end; both `None` =
whole video). `parse_time` (server) and `parseTime` (index.html) share one rule. `resolve_section` checks them
against the real length in prep. Audio is cut with `-ss` before `-i` plus `-t <length>` (never `-to`), so the
worker adds `start` to speech-to-text times; caption times are already the video's and are not moved. `duration`
is always the whole video. Section jobs go only to workers sending `X-Worker-Protocol: 2`.

Quality (0.3.0): always speech-to-text unless `SCRIBE_YT_USE_CAPTIONS=1`. Profiles `standard` / `careful` (job
fields `profile`, `extras`; jobs only to workers sending `X-Worker-Protocol: 3`). Careful = second pass with large-v3
(`--no-cpu-fallback`; any problem = skipped, never a failed job). **Faithfulness rule: the transcript text is the
recognized words; nothing may add, drop or change a word** (marks ` [?]` and `Check:` header lines only; the check
model's words are never swapped in). The text layout is read by other apps (README "Transcript file format"): keep
`[h:mm:ss] ` paragraphs and `Label: value` headers with letters-only labels. Model or setting changes: rerun `bench/`
first and keep them only with a measured gain.

Uploads (0.4.0): `POST /api/upload`, raw body, options in the query string. Job field `origin` = `upload` / `youtube`
(missing = YouTube): **always decide by `is_upload(job)`, never by the id** (an upload's id, `u` + 10 hex of the sha256,
looks like a YouTube one). The file is received into a job folder without `job.json` (removed at start if the server
stopped halfway); `prep_upload` uses ffprobe + `to_audio`, never yt-dlp. Upload jobs go only to workers sending
`X-Worker-Protocol: 4`; `url` is null and the transcript has no Link line. No rerun (the file is deleted).

## Stack

- Python 3.12; FastAPI + uvicorn, yt-dlp (+ deno for YouTube JS), ffmpeg; worker: requests, faster-whisper
  (CTranslate2, CUDA libraries as pip packages), PyAV < 17
- Storage: JSON files per job, no database; no transcripts kept on the server after `done`
- Packaging: Docker (`Dockerfile`), Compose example `docker-compose.example.yml`; worker scripts in `deploy/`

## Repository layout

```
app/scribe_yt.py          server: routes, guard middleware, login, queue, captions/audio prep
app/static/               index.html (running videos), history.html, login.html, style.css, fonts
worker/worker.py          GPU worker loop (claim, transcribe, format, save, report)
worker/transcribe.py      child process: faster-whisper, streams segments.jsonl, OOM -> CPU retry
worker/transcript.py      shared formatter: parse_vtt, paragraphs, render (the text layout is a contract: README)
worker/quality.py         places to check: flags, check-pass comparison, [?] marks (never changes a word)
bench/                    benchmark scripts + README (measure before changing model or settings)
deploy/setup-linux.sh     worker on Linux: everything in one (packages, account, systemd service; run again to update)
deploy/setup-env.ps1      worker PC: lock folder, venv, pinned packages, copy worker files
deploy/install-task.ps1   worker PC: boot task + token file ACL
deploy/lock-folder.ps1    worker PC: folder ACL (admins change, worker writes work/models/log only)
deploy/serve-worker.cmd   started by the task; reads C:\Scribe-YT\worker.env
deploy/restart.ps1        restart the worker (only Scribe-YT's own processes)
deploy/worker-constraints.txt  exact package versions for the worker PC
requirements.in / .txt    server packages / the same locked with versions + hashes (README: how to update)
tests/                    test_login.py + test_security.py + test_audit.py (server), test_worker.py (worker + formatter),
                          test_quality.py (0.3.0: faithfulness, flags, Careful, text layout, extra files),
                          test_upload.py (uploads: limits over a real connection, restart, worker files, ffmpeg)
```

## Commands

| Task | Command |
|---|---|
| Install (server deps) | `pip install --require-hashes -r requirements.txt` |
| Test | `pip install httpx2==2.18.1 requests==2.34.2 && python tests/test_login.py && python tests/test_security.py && python tests/test_worker.py && python tests/test_audit.py && python tests/test_quality.py && python tests/test_upload.py` |
| Lint | `ruff check --select E9,F63,F7,F82,F401,F841 .` |
| Run locally | `cd app && SCRIBE_YT_DATA=./data SCRIBE_YT_WORKER_TOKEN=dev-token-at-least-32-characters-long uvicorn scribe_yt:app --port 8796` | <!-- guard:allow -->
| Docker image | `docker build -t scribe-yt:local .` |

CI (`.github/workflows/ci.yml`) runs compile, ruff, the test files, docker build and gitleaks. Keep it green.

## Configuration

Environment variables are documented in the README settings table, `.env.example` and
`deploy/worker.env.example`. When you add or change one: update them, give it a safe default, and add a
CHANGELOG line.

## Conventions

- The container runs read-only without capabilities (`docker-compose.example.yml`): write only to `/data`; `/tmp` is small
  memory. `guard()` puts the browser protections on every answer; `checked()` holds the checks.
- Plain-language user messages; every failure ends in `failed` with a readable error (`friendly()` maps yt-dlp's).
- Each queue loop catches everything per job; one bad video never stops a thread.
- Child processes get `child_env()` (allow-list, never `SCRIBE_YT_*`) and a time limit from the video's length;
  a child that writes no new text for 20 minutes is stopped.
- Keep dependencies few; ask before adding one. Every download is pinned: server packages by hash, base images by
  digest, worker packages by version, the speech model by Hugging Face commit (`SCRIBE_YT_MODEL_REVISION`).
- The worker removes work folders of failed videos after `SCRIBE_YT_KEEP_FAILED_DAYS` and hidden partial files in
  the save folder older than an hour (`clean_work`).

## Data safety (do not break)

- The worker never overwrites a file in the save folder (adds `(2)`, `(3)`...) and never makes a half-written file
  visible there (hidden temp name, then rename). The same text already saved for that video is reused (a lost
  result report must not make duplicates).
- The server removes the prepared audio/captions only when the result for the current attempt is accepted.
- Removing a video from History never touches the saved file.
- `deploy/restart.ps1` must only stop Scribe-YT's own processes (by venv path): other apps on the same PC run
  worker scripts too. Never match on "worker.py".

## Security

- Built-in login: the first visitor creates it (`/data/login.json`, PBKDF2 hash), signed session cookie, attempt
  limit, `python scribe_yt.py reset-login`. The guard middleware checks, before any handler: host (IP,
  `localhost` or `SCRIBE_YT_ALLOWED_HOSTS`), `X-Scribe-YT: 1` on every non-GET, body size (64 KB; only `POST /api/upload` may be larger, and there the login is checked first), then the
  login. `X-Forwarded-Proto` counts only from `SCRIBE_YT_TRUSTED_PROXIES` (uvicorn runs with
  `--no-proxy-headers`).
- Links: `video_id()` takes only the 11-character id from youtube.com / youtu.be video links; yt-dlp gets only
  the rebuilt watch URL, YouTube extractors only, `noplaylist`, no cookies; caption files only from youtube.com
  hosts, at most 20 MB. Text from YouTube (title, channel) is made one line (`one_line`) and shown with `esc()`.
- Routes: public (host check, header on POST): GET `/login`, `/setup`, `/style.css`, `/fonts/*`, `/api/status`
  (version only unless signed in), POST `/api/setup` (only while no login exists), `/api/login`. Login + host +
  header: every page, GET `/api/jobs`, POST `/api/jobs`, POST `/api/upload`, `/api/jobs/{id}/rerun`, `/api/logout`, DELETE
  `/api/jobs/{id}`. `/api/worker/*`: worker token (constant-time, in the guard before any body is read) + required
  attempt number. No `/docs` or `/openapi.json`.
- Never hardcode credentials or private values (real IPs, host names, domains, keys, names). Use placeholders like
  `example.com` / `192.0.2.10` in code, tests, and docs.

## Releases

Semantic versioning. Version lives in `VERSION` in `app/scribe_yt.py`. Steps: CHANGELOG `[Unreleased]` -> new
version section, bump version, commit, tag `vX.Y.Z`, GitHub release with the changelog section as notes. Before a
minor release (`vX.Y.0`) a different model audits the whole repo (H0m3Lab AUDIT.md).
