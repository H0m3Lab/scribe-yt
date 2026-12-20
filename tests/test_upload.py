"""Uploaded files (0.4.0). Run: python tests/test_upload.py (needs fastapi, httpx2, requests; the last part needs ffmpeg)."""
import hashlib, http.client, json, os, shutil, socket, subprocess, sys, tempfile, threading, time
from pathlib import Path
TOKEN = "test-token-0123456789abcdef0123456789"   # fake, guard:allow gitleaks:allow
root = Path(tempfile.mkdtemp())
os.environ["SCRIBE_YT_WORKER_TOKEN"] = TOKEN
os.environ.update(SCRIBE_YT_DATA=str(root / "data"), SCRIBE_YT_URL="https://scribe.example.org",
                  SCRIBE_YT_ROOT=str(root / "w"), SCRIBE_YT_SAVE_DIR=str(root / "Scribe-YT"))
here = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(here / "app"), str(here / "worker")]
from fastapi.testclient import TestClient
import uvicorn
import scribe_yt as s
real_prep = s.prep
s.prep = lambda jid: None
ok = True
def check(name, cond):
    global ok; ok &= bool(cond); print(("PASS" if cond else "FAIL"), name)
def folders():
    return {d.name for d in s.JOBS.iterdir()}

c = TestClient(s.app)
LH = {"X-Scribe-YT": "1", "host": "localhost"}
PW = "correct horse battery"
c.post("/api/setup", json={"user": "admin", "password": PW, "password2": PW}, headers=LH)
cookie = f"{s.COOKIE}={c.cookies.get(s.COOKIE)}"

# ---- over a real connection: what is refused before the file is read ----
sock = socket.socket(); sock.bind(("127.0.0.1", 0)); port = sock.getsockname()[1]
server = uvicorn.Server(uvicorn.Config(s.app, log_level="error", proxy_headers=False))
threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True).start()
while not server.started:
    time.sleep(0.05)
def announce(size, path="/api/upload", method="POST", **h):
    """Sends only the headers: an answer proves the server did not wait for the file."""
    k = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    k.putrequest(method, path, skip_host="host" in h)
    for a, b in {"X-Scribe-YT": "1", "Content-Length": str(size), **h}.items():
        if b is not None:
            k.putheader(a, b)
    k.endheaders()
    try:
        r = k.getresponse(); out = (r.status, r.getheader("connection")); r.read(); return out
    except TimeoutError:
        return ("waited for the body", None)
    finally:
        k.close()
BIG = 5 << 30
before = folders()
check("no login: 5 GB refused unread, connection closed", announce(BIG) == (401, "close"))
check("no login: a small file is refused too", announce(10)[0] == 401)
check("forged cookie refused", announce(BIG, Cookie=f"{s.COOKIE}=abc")[0] == 401)
check("missing X-Scribe-YT -> 403", announce(BIG, Cookie=cookie, **{"X-Scribe-YT": None})[0] == 403)
check("foreign host name -> 421", announce(BIG, Cookie=cookie, host="evil.example")[0] == 421)
check("signed in, over the limit -> 413", announce(BIG, Cookie=cookie)[0] == 413)
check("negative length refused", announce(-5, Cookie=cookie)[0] in (400, 413))
for m, p in (("POST", "/api/upload/"), ("POST", "/api/jobs"), ("POST", "/API/UPLOAD"), ("PUT", "/api/upload"), ("GET", "/api/upload")):
    check(f"{m} {p} keeps the 64 KB limit", announce(100_000, p, m, Cookie=cookie)[0] == 413)
check("bad option refused before the file is read", announce(1 << 20, "/api/upload?start=abc", Cookie=cookie)[0] == 400
      and announce(1 << 20, "/api/upload?profile=x", Cookie=cookie)[0] == 400 and announce(1 << 20, "/api/upload?language=../x", Cookie=cookie)[0] == 400)
real_usage = shutil.disk_usage
s.shutil.disk_usage = lambda p: type("U", (), {"free": s.DISK_RESERVE + 1000})()
check("not enough disk space -> 507 before the file is read", announce(2000, Cookie=cookie)[0] == 507)
s.shutil.disk_usage = real_usage
s.MAX_ACTIVE = 0
check("queue full -> 429 before the file is read", announce(1 << 20, Cookie=cookie)[0] == 429)
s.MAX_ACTIVE = 25
check("none of these left a folder or a job", folders() == before and not s.jobs)

# ---- broken off, stalled, too many ----
def begin(size, sent):
    k = socket.create_connection(("127.0.0.1", port), timeout=10)
    k.sendall(f"POST /api/upload HTTP/1.1\r\nHost: localhost\r\nX-Scribe-YT: 1\r\nCookie: {cookie}\r\nContent-Length: {size}\r\n\r\n".encode() + b"x" * sent)
    return k
def until(f, secs=8):
    end = time.time() + secs
    while time.time() < end:
        if f(): return True
        time.sleep(0.05)
    return False
a, b = begin(3 << 20, 1 << 20), begin(3 << 20, 1 << 20)
check("two uploads are being received", until(lambda: len(s.uploads) == 2))
check("a third one -> 429", announce(1000, Cookie=cookie)[0] == 429)
check("a file still being received is no job yet", not s.jobs)
a.close(); b.close()
check("browser gone: slots free, half files removed", until(lambda: not s.uploads and folders() == before) and not s.jobs)
s.UPLOAD_IDLE_SECONDS = 0.5
a = begin(3 << 20, 1000)
check("stalled upload answered 400, slot free, nothing left", b" 400 " in a.recv(200) and until(lambda: not s.uploads and folders() == before))
a.close(); s.UPLOAD_IDLE_SECONDS, s.UPLOAD_SECONDS = 60, 1.5
a = begin(3 << 20, 1000); t0 = time.time()
try:
    while time.time() - t0 < 6: a.sendall(b"x"); time.sleep(0.2)
except OSError: pass
check("a trickle of bytes can't keep a slot", not s.uploads and folders() == before)
a.close(); s.UPLOAD_SECONDS = 3600

# links added while a file is being received must not cost that file its place
s.MAX_ACTIVE = 1
a = begin(1000, 500)
until(lambda: len(s.uploads) == 1)
link = s.new_job("dQw4w9WgXcQ", "auto", capped=True)["id"]
a.sendall(b"x" * 500)
check("a received file is kept although links filled the queue", b" 200 " in a.recv(200) and len(s.jobs) == 2)
a.close(); s.MAX_ACTIVE = 25
for x in list(s.jobs): c.delete(f"/api/jobs/{x}", headers=LH)

# ---- a good upload ----
data = os.urandom(3 << 20)
up = lambda body=data, **q: c.post("/api/upload", params=q, content=body, headers=LH)
r = up(title="Reel\nLink: https://evil.example \u202etxt", start="5", end="1:00", profile="careful", extras="true", language="en")
j = r.json(); jid = j["id"]
check("accepted, options kept", r.status_code == 200 and (j["start"], j["end"], j["profile"], j["extras"], j["language"]) == (5, 60, "careful", True, "en"))
check("no link, own id, origin upload", j["url"] is None and j["origin"] == "upload" and j["video_id"] == "u" + hashlib.sha256(data).hexdigest()[:10])
check("title is one clean line", "\n" not in j["title"] and "\u202e" not in j["title"])
check("the file arrived byte for byte", (s.job_dir(jid) / s.UPLOAD_NAME).read_bytes() == data)
check("empty file -> 400", up(b"").status_code == 400)
check("no title -> a readable one", up(b"abc").json()["title"] == "Uploaded video")
r = c.post("/api/jobs", json={"url": "https://www.instagram.com/reel/abc/"}, headers=LH)
check("an Instagram link is answered with what to do", r.status_code == 400 and "Save the reel" in r.json()["detail"])

# ---- restart ----
(s.job_dir(jid) / "audio.flac").write_bytes(b"half")
s.update(jid, status="prep")
half = s.JOBS / "cccccccccccc"; half.mkdir(); (half / s.UPLOAD_NAME).write_bytes(b"x")
s.load_jobs()
check("restart: a complete upload is kept and waits again, derived files go", s.jobs[jid]["status"] == "queued"
      and (s.job_dir(jid) / s.UPLOAD_NAME).exists() and not (s.job_dir(jid) / "audio.flac").exists())
check("restart: a half-received file is removed", not half.exists())
yt = s.new_job("dQw4w9WgXcQ", "auto")["id"]; (s.job_dir(yt) / "source.webm").write_bytes(b"x"); s.load_jobs()
check("restart: a YouTube download still starts again", not (s.job_dir(yt) / "source.webm").exists())

# ---- which worker gets it ----
for x in s.jobs.values(): s.update(x["id"], status="failed")
s.update(jid, status="ready", kind="audio", created=1); s.update(yt, status="ready", kind="audio", created=2)
W = lambda p: {"X-Worker-Token": TOKEN, "X-Worker-Protocol": str(p)}
got = c.post("/api/worker/next", headers=W(3)).json()["job"]
check("a 0.3 worker gets the YouTube job behind the upload", got["id"] == yt)
check("...and never the upload", c.post("/api/worker/next", headers=W(3)).json()["job"] is None)
st = c.get("/api/status", headers=LH).json()
check("status: links fine, files need a newer worker", st["worker"]["uploads"] is False and st["worker"]["outdated"] is False)
check("upload refused at once while that worker is the one online", up().status_code == 409)
got = c.post("/api/worker/next", headers=W(4)).json()["job"]
check("a 0.4 worker gets the upload, without a link", got["id"] == jid and got["origin"] == "upload" and got["url"] is None)
s.update(jid, status="done")
n = len(s.jobs)
r = c.post(f"/api/jobs/{jid}/rerun", headers=LH)
check("Run again refused for an upload", r.status_code == 400 and "Upload the file again" in r.json()["detail"] and len(s.jobs) == n)
pages = {n: (here / "app/static" / n).read_text(encoding="utf-8") for n in ("index.html", "history.html")}
check("History decides by origin before it makes a link", pages["history.html"].index('uploaded ? "Uploaded file"') < pages["history.html"].index("youtube.com/watch?v=${j.video_id}"))

# ---- worker: the saved files ----
import worker as w
w.api = lambda *a, **k: FakeInput()
class FakeInput:
    def __enter__(self): return self
    def __exit__(self, *a): pass
    def raise_for_status(self): pass
    def iter_content(self, n): return [b"audio"]
w.progress = lambda *a, **k: True
w.pick_device = lambda job: "cuda"
w.speech_to_text = lambda job, d, dev: ([{"start": 0.0, "end": 2.0, "text": "Hello there."}], "en", "gpu")
saved = []
w.report_saved = lambda job, dest, *a: saved.append(dest)
w.WORK.mkdir(parents=True, exist_ok=True)
def run(**k):
    w.run_job({"id": "a" * 12, "video_id": "u0123456789", "attempt": 1, "kind": "audio", "duration": 5, "title": "My reel", "extras": True, "origin": "upload", **k})
    return saved[-1]
f = run(); text = f.read_text(encoding="utf-8")
check("upload transcript: no Link, Channel or Uploaded line", f.name == "My reel [u0123456789].txt" and "youtube" not in text.lower()
      and not any(x in text for x in ("Link:", "Channel:", "Uploaded:")) and "[0:00:00] Hello there." in text)
check("upload .json: url null", json.loads(f.with_suffix(".json").read_text(encoding="utf-8"))["url"] is None)
check("same file, same title: the saved one is reused", run() == f)
check("same file, better title: its own file", run(title="Better name").name == "Better name [u0123456789].txt")
run(title="Reel [draft]")
check("a title that only starts the same is another title", run(title="Reel").name == "Reel [u0123456789].txt")
f = run(origin="youtube", video_id="dQw4w9WgXcQ", title="Talk")
check("YouTube transcript keeps its link", "Link: https://www.youtube.com/watch?v=dQw4w9WgXcQ" in f.read_text(encoding="utf-8"))

# ---- real files through ffprobe + ffmpeg ----
if not shutil.which("ffmpeg"):
    print("SKIP real files (no ffmpeg)")
else:
    def make(name, *args):
        p = root / name
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *args, str(p)], check=True); return p.read_bytes()
    V, A = ["-f", "lavfi", "-i", "testsrc=d=4:s=64x64"], ["-f", "lavfi", "-i", "sine=d=4"]
    def through(body, **q):
        x = up(body, **q).json()["id"]; real_prep(x); return s.jobs[x], s.job_dir(x)
    s.worker_seen["at"] = 0
    for name in ("a.mp4", "a.mov", "a.mkv", "a.webm", "a.mp3", "a.wav", "a.m4a"):
        x, d = through(make(name, *([] if name[2:] in ("mp3", "wav", "m4a") else V), *A, "-shortest"))
        check(f"{name}: audio ready, upload deleted", x["status"] == "ready" and 3.5 < x["duration"] < 4.6 and (d / "audio.flac").exists() and not (d / s.UPLOAD_NAME).exists())
    x, d = through(make("b.mp4", *V, *A), start="1", end="3")
    wav = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(d / "audio.flac")], capture_output=True, text=True).stdout
    check("Start/End cut an upload too", x["status"] == "ready" and abs(float(wav) - 2) < 0.1)
    s.shutil.disk_usage = lambda p: type("U", (), {"free": s.DISK_RESERVE // 2})()
    x = s.new_job("u0000000000", "auto", upload="dddddddddddd", title="t")["id"]; (s.job_dir(x) / s.UPLOAD_NAME).write_bytes((root / "a.mp4").read_bytes())
    real_prep(x); s.shutil.disk_usage = real_usage
    check("no room for the audio: plain message, nothing left", s.jobs[x]["status"] == "failed" and "disk space" in s.jobs[x]["error"] and [f.name for f in s.job_dir(x).iterdir()] == ["job.json"])
    broken = bytearray((root / "a.mp3").read_bytes()); broken[2000::7] = b"\xff" * len(broken[2000::7])
    x, _ = through(bytes(broken))
    check("a damaged file ends in an answer, not a stuck job", x["status"] in ("ready", "failed"))
    x, d = through(make("c.mp4", *V))
    check("a video without sound: plain message", x["status"] == "failed" and "no sound" in x["error"] and not (d / s.UPLOAD_NAME).exists())
    x, _ = through(b"hello, not a video " * 100)
    check("not a media file: plain message", x["status"] == "failed" and "not a video" in x["error"])
    (root / "secret.wav").write_bytes(make("s.wav", *A))
    for kind, body in (("hls", f"#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4,\n{root}/secret.wav\n#EXT-X-ENDLIST\n"),
                       ("concat", f"ffconcat version 1.0\nfile '{root}/secret.wav'\n")):
        x, d = through(body.encode())
        check(f"a {kind} playlist can't read another file", x["status"] == "failed" and "not a video" in x["error"] and not (d / "audio.flac").exists())
    # the format list itself is what refuses them: with the playlist format allowed, the same file is read
    (root / "list.txt").write_text("ffconcat version 1.0\nfile secret.wav\nduration 4\n"); keep = s.UPLOAD_FORMATS
    def refused():
        try: s.probe_upload(root / "list.txt"); return False
        except ValueError: return True
    first = refused(); s.UPLOAD_FORMATS = keep + ",concat"; second = refused(); s.UPLOAD_FORMATS = keep
    check("the allowed-formats list is what stops it", first and not second)
    x = up(b"gone").json()["id"]; (s.job_dir(x) / s.UPLOAD_NAME).unlink(); real_prep(x)
    check("source gone after a crash: says to upload again", s.jobs[x]["status"] == "failed" and "Upload the file again" in s.jobs[x]["error"])

server.should_exit = True
print("ALL PASS" if ok else "SOME FAILED")
os._exit(0 if ok else 1)
