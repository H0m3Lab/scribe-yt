<p align="center"><img src="app/static/logo.svg" alt="Scribe-YT logo" width="120"></p>

# Scribe-YT

Paste a YouTube link, or upload a video or audio file, and get the **full transcript with timestamps** as a text file, saved into a folder your
sync app already watches (OneDrive, Nextcloud, Syncthing...), so it shows up on your other PCs by itself.
Good for talks, lectures, sermons and interviews you want to search, quote, print or study.

Two parts:

- **Server** (`app/`, Docker, always on): the web page, the queue, and the download (yt-dlp + deno). It downloads
  the audio and converts it to 16 kHz mono FLAC (lossless, about 50 MB per hour; compressed audio cost accuracy). Creator captions are not used by default:
  they are often edited (false starts and even whole sentences left out), and the transcript should say what was
  said. `SCRIBE_YT_USE_CAPTIONS=1` uses a video's own captions when they fit (faster, less faithful). YouTube's
  automatic captions are never used.
- **GPU worker** (`worker/`, a Windows PC with an NVIDIA GPU): asks the server for videos, does speech-to-text
  with [faster-whisper](https://github.com/SYSTRAN/faster-whisper) (`large-v3-turbo`, about a minute per hour of
  video on an RTX 3080, ~2.5 GB of graphics memory), writes the transcript into `SCRIBE_YT_SAVE_DIR` and reports
  the file name. It only makes outgoing connections.

The file is named `<title> [<video id>].txt`: a short header (title, channel, upload date, link, length, where the
text came from, quality profile, settings, language, places to check), then paragraphs of 15-30 seconds, each
starting with its time as `[h:mm:ss]`. The words are exactly what the model recognized: nothing is summarized,
corrected or reworded (a misquoted verse stays misquoted).

**Quality:** *Standard* is one pass with `large-v3-turbo` (about a minute per hour of video). *Careful* adds a second
pass with full `large-v3` (about 5 minutes per hour in all; the first Careful video downloads it, ~3 GB) and marks
every place the two models heard something different. The first model's words are always kept (a second model is
not more often right: see `bench/README.md`); the other wording is shown as "unverified". Differences made only of small
common words ("and", "you know") or a stutter are not marked; a different content word, or one pronoun heard as
another ("he" / "they"), always is. Careful is optional work:
if the graphics card is busy or runs out of memory, the check pass is skipped, the transcript is saved anyway, and
its header says so. Both profiles also flag places from the model's own scores: a piece that repeats itself, text
where the model heard no speech, two or more words in a row it was unsure of, and a pause of more than 2 s inside a
piece (words may be missing). A flagged span ends with ` [?]` and has a `Check:` line in the header. These are hints
for a person to look at, not a measured accuracy.

**Extra files** (tick box, off by default): `.json` (every piece and word with its time and score, the checks, the
models and settings; schema `scribe-yt/1`), `.srt` and `.vtt` subtitles, with the same name as the `.txt`.

### Transcript file format (`Format: scribe-yt-text/2`)

Other apps read this file, so it is a contract. A change needs a new `Format:` value.

```
<title>                                  first line
                                         blank line
Label: value                             header lines; label = letters and spaces only: Channel, Uploaded, Link,
                                         Length (whole video), Section, Transcript, Profile, Settings, Language,
                                         Made, Format, then Check (repeated, one per place to check)
                                         blank line
[h:mm:ss] paragraph text                 regex ^\[\d+:\d\d:\d\d\] ; times are the video's own clock; paragraphs are
                                         separated by a blank line; " [?]" ends a span named in a Check line
```

`Check:` lines: `Check: N. [h:mm:ss] "words as in the text" | second model heard (unverified): "..." | reason`, or
`Check: none`, or `Check: not run (...)` when a Careful check pass was skipped. At most 100 lines (the rest are
counted; all are in the `.json`). Files from before 0.3.0 have no `Format:`, `Profile:` or `Check:` lines and
30-60 s paragraphs.

**Part of a video:** fill in **Start** and/or **End** (`90`, `1:30` or `1:02:30`; empty = whole video). The times in
the file stay the video's own times, the header gets a `Section:` line, and the file name says which part:
`<title> [<id>] 0.12.30-0.45.00.txt`, `... from 0.12.30.txt` or `... to 0.45.00.txt`. A section is a separate file
from the whole video or another section. The whole audio is still downloaded (then cut), so a short part of a very
long video is not faster to download. `SCRIBE_YT_MAX_HOURS` limits the part, not the video.

**Uploading a file** (an Instagram reel you saved, a phone recording): choose it on the main page, or drop it there on a PC,
and give it a title. Instagram links themselves don't work: Instagram refuses downloads without a login. Keep the page
open and the phone's screen on until the upload is finished. MP4, MOV, WebM, MKV, AVI, MP3, M4A, WAV, OGG, FLAC, AAC and
AMR, up to `SCRIBE_YT_MAX_UPLOAD_MB`; a reverse proxy in front may have its own, lower limit. The server deletes the file as
soon as its audio is ready, so there is no Run again. The transcript has no Channel, Uploaded or Link line (those lines
are always optional), and the id in its name is made from the file's content (`u` + 10 characters).

The main page shows the videos in progress (with a percent); when one finishes it tells you where it was saved.
The History page lists every video with its link, result and time taken, with **Run again** and **Remove**
(removing never touches the saved file).

When the worker PC is off, videos wait ("Waiting for <PC>") and finish when it is back. If the GPU is busy (less
than `SCRIBE_YT_GPU_MIN_FREE_MB` free), the worker waits `SCRIBE_YT_GPU_WAIT_SECONDS`, then uses the processor
(much slower). If the graphics card runs out of memory partway, it starts that video again on the processor. The
server keeps no transcripts, only the history (`SCRIBE_YT_KEEP_DAYS`).

Only transcribe what you have the right to. Respect YouTube's terms and the creators' rights.

## Install

### Server (Docker)

```sh
cp docker-compose.example.yml docker-compose.yml   # set SCRIBE_YT_ALLOWED_HOSTS + the data path
cp .env.example .env                               # SCRIBE_YT_WORKER_TOKEN=$(openssl rand -hex 32)
mkdir -p data && sudo chown 99:100 data             # or your data path; the app runs as user 99, group 100
docker network create apps                         # skip if it exists; your reverse proxy joins it too
docker compose up -d --build
```

Put it behind your reverse proxy with HTTPS (container port 8796; the worker refuses plain `http://`), and open the page under a
name listed in `SCRIBE_YT_ALLOWED_HOSTS`. Open it right away: the first visitor creates the admin login.

### GPU worker (Windows, as admin)

Needs an NVIDIA card with a current driver, Python 3.12 for all users (`C:\Program Files\Python312`, or `setup-env.ps1 -Python <python.exe>`) and the
Microsoft Visual C++ Redistributable (x64). No CUDA install: the CUDA libraries come as pip packages.

1. `deploy\setup-env.ps1` (from the repository's `deploy` folder): locks `C:\Scribe-YT` (only Administrators +
   SYSTEM may change it, see `deploy\lock-folder.ps1`), makes the venv with the versions in
   `worker-constraints.txt`, and copies `worker\*.py` and `serve-worker.cmd` into place. Worker packages are pinned by
   version and downloaded from PyPI over TLS (not by hash, unlike the server image).
2. Copy `deploy\restart.ps1` to `C:\Scribe-YT\`.
3. Copy `deploy\worker.env.example` to `C:\Scribe-YT\worker.env`: server URL, the same token, and optionally
   `SCRIBE_YT_SAVE_DIR` (default `C:\MyDrive\Scribe-YT`).
4. `deploy\install-task.ps1 [-User <account>]`: boot task "Scribe-YT Worker", and locks `worker.env` to that
   account, SYSTEM and Administrators. The account may write only to `work\`, `models\` and `worker.log` (and the
   save folder, which is its own).

**On a PC someone is using**, limit it in `worker.env`: `SCRIBE_YT_GPU_SHARE=50` rests as long as it works,
`SCRIBE_YT_CPU_THREADS=2` keeps the processor free, `SCRIBE_YT_CPU_FALLBACK=0` waits for a busy card instead of using the
processor. The text stays the same; it only takes longer. It always runs at below-normal priority.

**Update the worker before the server.** Uploaded files need a 0.4.0 worker; YouTube links also work with a 0.3.x one. A 0.3.0 server gives jobs only to a 0.3.0 worker (an older one gets none,
and the page says it needs updating); a 0.3.0 worker also works with an older server (Standard only). The first
Careful video downloads large-v3 (~3 GB) on the worker. Prepared audio waits on the server as FLAC (about 50 MB per
hour of video) until the worker has saved the transcript.

Update the worker: run `setup-env.ps1` again (it copies the new files and keeps the worker account's write access), then `C:\Scribe-YT\restart.ps1` (it stops
only Scribe-YT's own Python processes). The model (1.6 GB, a fixed revision) downloads itself on the first video.

### GPU worker (Linux with systemd)

`sudo bash deploy/setup-linux.sh --url https://scribe.example.org --save-dir /home/me/MyDrive/Scribe-YT` (`--dir` picks the program
folder, default `/opt/scribe-yt`; it must belong to root). It asks for the worker token, brings its own Python 3.12 with the same package
versions, checks the graphics card and starts the service `scribe-yt-worker` (log: `journalctl -u scribe-yt-worker`). The service runs
under its own low-rights account: it can add files to the save folder, can't change or delete the files of others there, and can't see
anything else next to it. Settings from `worker.env.example` go into `extra.env` in the program folder. Update: run it again from
the new version.

## Settings

| Server | Default | Worker | Default |
|---|---|---|---|
| SCRIBE_YT_WORKER_TOKEN | (required, 32+ characters) | SCRIBE_YT_URL | (required, https) |
| SCRIBE_YT_ALLOWED_HOSTS | (none: only IPs + localhost) | SCRIBE_YT_WORKER_TOKEN | (required) |
| SCRIBE_YT_WORKER_NAME | the GPU PC | SCRIBE_YT_SAVE_DIR | C:\MyDrive\Scribe-YT |
| SCRIBE_YT_MAX_HOURS | 6 | SCRIBE_YT_MODEL | large-v3-turbo |
| SCRIBE_YT_MAX_AUDIO_MB | 2000 | SCRIBE_YT_MODEL_REVISION | (tested commit) |
| SCRIBE_YT_MAX_UPLOAD_MB | 2000 (one uploaded file) | | |
| SCRIBE_YT_PREP_TIMEOUT | 3600 (one download, seconds) | SCRIBE_YT_CHECK_MODEL | large-v3 (Careful) |
| SCRIBE_YT_USE_CAPTIONS | 0 (1 = creator captions when they fit) | SCRIBE_YT_CHECK_REVISION | (tested commit) |
| | | SCRIBE_YT_CHECK_MIN_FREE_MB | 5500 (else the check pass is skipped) |
| SCRIBE_YT_MAX_ACTIVE | 25 | SCRIBE_YT_GPU_MIN_FREE_MB | 3500 |
| SCRIBE_YT_FFMPEG_TIMEOUT | 1800 | SCRIBE_YT_GPU_WAIT_SECONDS | 600 |
| SCRIBE_YT_LEASE_SECONDS | 1800 | SCRIBE_YT_KEEP_FAILED_DAYS | 7 (0 = for ever) |
| SCRIBE_YT_MAX_ATTEMPTS | 3 | SCRIBE_YT_GPU_SHARE | 100 (% of the time on the graphics card) |
| SCRIBE_YT_KEEP_DAYS | 365 | SCRIBE_YT_CPU_THREADS | 0 (no limit) |
| SCRIBE_YT_TRUSTED_PROXIES | (none) | SCRIBE_YT_CPU_FALLBACK | 1 (0 = wait for the graphics card) |

## Security model

The page has its own login. **The first person to open it creates the admin login**, so open it yourself right
after the first start. After that everyone gets a sign-in page; "Sign out" signs out every browser.

- Forgot the password? `docker exec scribe-yt python scribe_yt.py reset-login` removes the login (history stays);
  the next person to open the page creates a new one, so open it right away.
- The password is stored only as a PBKDF2 hash in `/data/login.json`. Sessions last 30 days. Ten wrong sign-ins
  lock that address out for 15 minutes (behind a reverse proxy everyone shares the proxy's address: open the page
  by IP meanwhile).
- Outside the login: the sign-in page, `/api/status` (version only, for health checks) and the worker API.
- Behind an https reverse proxy, set `SCRIBE_YT_TRUSTED_PROXIES` to the proxy's IP address or network so its
  `X-Forwarded-Proto` is believed and the sign-in cookie is marked Secure. Empty (default) = ignored from everyone.
- The page answers only under an IP address, `localhost` or a name in `SCRIBE_YT_ALLOWED_HOSTS` (DNS rebinding).
- Every change (add, run again, remove) needs the `X-Scribe-YT: 1` header, which the page sends and a foreign web
  page can't (CSRF).
- A pasted link is reduced to its 11-character video id; the server only ever fetches
  `https://www.youtube.com/watch?v=<id>` with yt-dlp's YouTube extractors, and caption files only from youtube.com
  (no SSRF). No cookies, no config files.
- The worker API (`/api/worker/*`) needs `SCRIBE_YT_WORKER_TOKEN` and the current attempt number; the worker talks
  HTTPS only, never follows redirects, checks every name the server sends, and its child processes never see the
  token.

Tests: `python tests/test_login.py`, `python tests/test_security.py` and `python tests/test_worker.py`.

## Troubleshooting

- **Locked out or forgot the password**: `docker exec scribe-yt python scribe_yt.py reset-login`, then open the page
  and create the login again.
- **"Unknown host name"**: add the name you open the page under to `SCRIBE_YT_ALLOWED_HOSTS`.
- **"YouTube refused or changed something"** on every link: yt-dlp needs an update. Install the newest Scribe-YT
  release, or update yt-dlp yourself: see "Updating the pinned versions".
- **Videos stay "Waiting for <PC>"**: the worker PC is off or asleep; otherwise read `C:\Scribe-YT\worker.log`.
- **A video failed**: the History page shows the error; the details (and any text done so far, in
  `segments.jsonl`) are in `C:\Scribe-YT\work\<id>\` on the worker, kept for `SCRIBE_YT_KEEP_FAILED_DAYS`.
- **Worker exits at once**: `SCRIBE_YT_URL` must start with `https://` and the token must be set.

## Updating the pinned versions

Server packages are fixed in `requirements.txt` (version + checksum), so a rebuild never pulls in something new by
itself. To get the newest yt-dlp, run this next to the Dockerfile and rebuild with `docker compose up -d --build`:

```sh
docker run --rm -v "$PWD:/w" -w /w python:3.12-slim sh -c "pip install -q uv && uv pip compile --universal \
  --python-version 3.12 --generate-hashes -P yt-dlp -P yt-dlp-ejs requirements.in -o requirements.txt"
```

Use `--upgrade` in place of the two `-P` options to update everything. The base images are fixed by digest in the
`Dockerfile`. The worker's versions are in `deploy/worker-constraints.txt`.

## Releases and contributing

Versions follow [Semantic Versioning](https://semver.org/); see [CHANGELOG.md](CHANGELOG.md). Contributions follow
the H0m3Lab [contributing guide](https://github.com/H0m3Lab/.github/blob/main/CONTRIBUTING.md); report security
issues privately through GitHub's "Report a vulnerability".

## License

[MIT](LICENSE)
