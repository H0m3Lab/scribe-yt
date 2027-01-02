# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.4.4] - 2027-01-02

### Added
- GPU worker on Linux: `deploy/setup-linux.sh` installs it as a systemd service under its own low-rights account.

## [0.4.3] - 2027-01-01

### Added
- Worker limits for a PC someone is using: `SCRIBE_YT_GPU_SHARE` (share of the time on the graphics card),
  `SCRIBE_YT_CPU_THREADS`, and `SCRIBE_YT_CPU_FALLBACK=0` (wait for the graphics card, never use the processor).
- `setup-env.ps1 -Python <python.exe>`: use a Python 3.12 in another place.

### Changed
- Speech-to-text runs at below-normal priority on Windows, so other programs go first.

## [0.4.2] - 2026-12-22

### Fixed
- After a server restart the worker goes on with its video; its work was thrown away and the transcript started over.
- Careful: the percentage stood still near 99% during the whole second pass. Each pass counts from the start now.
- A crash at the moment a transcript was reported could leave the video unfinished without its audio.

## [0.4.1] - 2026-12-22

### Security
- A session cookie with a non-ASCII signature gave an error page (500). It is refused like any other wrong cookie.
- The browser protections (no framing, no foreign content) are on refusals too, not only on pages.

### Changed
- The Compose example runs the container locked down: read-only file system, no Linux capabilities, no new privileges,
  logs capped at 30 MB. **If you copy these lines into your own compose file, copy all of them**: `read_only` needs the
  `tmpfs: [/tmp]` line. Keep the data folder writable for user 99:100.
- The Docker health check no longer goes through a proxy set for the container, and reads the whole answer.

### Docs
- Plain-English code comments, section by section.

## [0.4.0] - 2026-12-20

### Added
- **Upload a video or audio file** instead of pasting a link: for an Instagram reel you saved (Instagram refuses downloads
  without a login), a phone recording or any other file. With a title, upload progress and Cancel; language, Start/End,
  quality and extra files work as for links. The server deletes the file once its audio is ready, so **Run again** is
  not offered for uploads. Limit: `SCRIBE_YT_MAX_UPLOAD_MB` (2000).
- An Instagram link is answered with what to do instead.

### Changed
- Worker protocol 4. Update the worker too: a 0.3.x worker keeps getting YouTube videos, but no uploaded files (the page
  says so).

### Security
- Only `POST /api/upload` takes more than 64 KB, and only after the host, header **and login** checks; size, free disk
  space, queue and two-at-a-time limits are checked before the file is read. ffmpeg reads uploads only as plain media
  files (no playlists, which could open other files).
- Audit before this release: preparing audio checks the free disk space first and keeps only the end of ffmpeg's
  messages; an upload has an hour in all. `setup-env.ps1` (runs as administrator) no longer uses the user's pip cache,
  temp folder, proxy or certificate settings, which another program of that user could have changed.

## [0.3.1] - 2026-12-16

### Added
- App logo: browser tab icon, iPhone home-screen icon, and the logo beside the name on the main and sign-in pages.

## [0.3.0] - 2026-12-16

Transcription quality, measured first: 12 settings x 6 real clips scored against human captions (`bench/`).

### Added
- **Quality profiles**: *Standard* (one pass) and *Careful* (a second pass with full large-v3 that marks every place
  the two models disagree; the first model's words are always kept, the other wording is shown as unverified). The
  check pass never fails a video: a busy graphics card, running out of memory or a failed model download skips it,
  and the header says so.
- **Places to check** in both profiles, from the model's own scores (repeating text, text where it heard no speech,
  two or more unsure words in a row, a pause of more than 2 s inside a piece): a ` [?]` after the span and a `Check:`
  header line with its time and words.
- **Extra files** (optional): `.json` with every piece and word, its time and score, the checks, models and settings
  (schema `scribe-yt/1`), plus `.srt` and `.vtt` subtitles, all with the transcript's name.
- `bench/`: the benchmark scripts, to measure any future model or setting change the same way.
- Header lines `Profile:`, `Settings:`, `Format: scribe-yt-text/2`, `Check:`. The page says when the worker PC needs
  updating.

### Changed
- **Creator captions are no longer used by default** (they are edited, not word for word): every video is
  transcribed from its audio. `SCRIBE_YT_USE_CAPTIONS=1` brings the old behavior back.
- The worker gets the audio as 16 kHz mono FLAC (lossless, about 50 MB per hour) instead of 32 kbit/s Opus: with the
  new speech detection the compressed audio lost the gain and made one clip worse. Jobs prepared by 0.2.x still work. Prepared
  audio waiting on the server is about 3x larger (a 6-hour video about 300 MB).
- Speech detection threshold 0.35 with 0.8 s padding (measured best on every clip: a third fewer missed words);
  word timestamps on.
- Paragraphs of 15-30 s (were 30-60 s).
- Worker protocol 3: the server gives jobs only to 0.3.0 workers. **Update the worker first, then the server** (a 0.3.0
  worker runs Standard jobs for a 0.2.x server; a 0.2.x worker gets no jobs from a 0.3.0 server and the page says it
  needs updating).
- `setup-env.ps1` stops the worker's task before replacing `serve-worker.cmd` (replacing it under the running cmd
  started a second worker outside the task).

### Security
Fixes from the pre-release audit by a second model (Gemini via Antigravity); each has a regression test
(`tests/test_quality.py`, "F-xx").
- Worker installer: `setup-env.ps1` (run as administrator) clears `PYTHON*` / `PIP_*` variables and runs Python with
  `-I` and pip with `--isolated`, so settings from the unelevated account can't run code as administrator.
- Comparing the two passes can't stall the worker (a window is cut every 400 words; oversized windows are skipped).
- `.srt` / `.vtt` cues are one safe line (no fake cues or style blocks from the text); times and scores that are not
  finite numbers are dropped; the `.json` never contains `NaN`.
- A title can't pose as a paragraph or a header line; `|` can't add a field to a `Check:` line; the worker writes the
  YouTube link itself; caption input is limited to 20 MB; dangling links in the save folder count as taken names.

### Fixed
- **Saved transcripts were hidden on Windows** (since 0.2.0): the hidden flag of the temporary file stayed on the
  saved file. Files are now visible; an existing one needs its flag cleared once (`attrib -h`).
- A Careful **Run again** that did check could reuse an earlier file whose check pass was skipped; a whole-video
  transcript could reuse a section file with the same words.
- Two identical pieces of speech in a row (a congregation's "Amen." "Amen.") were merged into one: now only creator
  captions (which repeat lines) are merged.

## [0.2.1] - 2026-12-16

### Security
Fixes from the pre-release audit by a second model (Gemini via Antigravity); each has a regression test
(`tests/test_audit.py`, `tests/test_worker.py`).
- Worker PC: the worker account may only read `worker.env` (it had full control, so it could add `PYTHONPATH` and
  run code at the next start); `serve-worker.cmd` takes only `SCRIBE_YT_*` lines and starts Python with `-E -s`.
- Worker installer: `C:\Scribe-YT` is created already locked; an existing folder is trusted only when its owner and
  every rule match (by SID, any Windows language), otherwise it is moved aside, never deleted recursively;
  `lock-folder.ps1` no longer follows links (no `takeown /R`: links inside the folder are removed); updates keep the
  worker account's write access to `work\`, `models\` and `worker.log`.
- Caption download: https YouTube addresses only (no user name, backslash, other port), no redirects, no proxy from
  the environment, content type checked, files over 20 MB refused instead of cut.
- Paths with `..`, `.`, `//` or a backslash are refused before the login check (`/fonts/../index.html` served
  pages without a login).
- The worker token is removed from the server's environment after it is read (yt-dlp's deno and ffmpeg children
  copied it) and must be at least 32 characters; wrong worker tokens are answered after a second.
- Caption tags: unclosed `<` no longer takes quadratic time (one hostile caption file could stall all preparing).
- Ids, languages and times no longer accept a trailing newline (`$` -> `\Z`), on the server and the worker.
- `X-Forwarded-Proto`: the proxy's (last) value counts; strict `Host` parsing (brackets, numeric port).
- Worker: a redirect from the server is an error (it counted as success); the prepared file has a byte cap; saving
  uses a fresh `O_EXCL` temp file and a hard link, so nothing is overwritten on any system; a transcript in another
  encoding no longer breaks saving.
- Race fixes: stale `fail`/`progress` calls, lease expiry and the queue limit are checked and changed under one lock.
- Downloads have a wall-clock limit (`SCRIBE_YT_PREP_TIMEOUT`) and a byte count that also covers HLS/DASH; ffmpeg
  is asked to stop before it is killed; security headers on pages; control characters stripped from transcripts.

## [0.2.0] - 2026-12-16

### Added
- **Part of a video**: optional Start and End (`90`, `1:30` or `1:02:30`). Times in the file stay the video's own,
  the header gets a `Section:` line and the file name says the part (`0.12.30-0.45.00`, `from 0.12.30`,
  `to 0.45.00`). Run again keeps the part; History and the running card show it.
- Worker protocol header `X-Worker-Protocol: 2`: parts of videos go only to workers that send it. Update the
  worker before the server.

### Changed
- `SCRIBE_YT_MAX_HOURS` now limits the part being transcribed, not the whole video (the download size limit still
  applies to the whole audio).
- The caption rule (70% coverage, 20 words a minute) is measured on the part.

## [0.1.0] - 2026-12-15

### Added
- First version: paste a YouTube link, get the full transcript with `[h:mm:ss]` paragraphs as a text file in a
  synced folder. Creator captions when they fit the video, otherwise speech-to-text (faster-whisper
  `large-v3-turbo`) on a GPU worker PC, with a processor fallback when the graphics card is busy or runs out of
  memory.
- Web page with login (first visitor creates it), running videos with percent, History with Run again and Remove.
- Built from the Splitarr design: guard middleware (host allowlist, CSRF header, body limit), worker token, lease +
  attempt number, never-overwrite saving. New: a job fails after `SCRIBE_YT_MAX_ATTEMPTS` lost leases instead of
  looping; time limits follow the video's length; a lost result report reuses the saved file instead of a copy.
