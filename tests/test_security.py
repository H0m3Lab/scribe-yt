"""Security + job-flow regression tests. Run: python tests/test_security.py (needs fastapi + httpx2)."""
from pathlib import Path
import os, sys, tempfile, time
os.environ["SCRIBE_YT_DATA"] = tempfile.mkdtemp()
os.environ["SCRIBE_YT_ALLOWED_HOSTS"] = "scribe.example.org"
os.environ["SCRIBE_YT_WORKER_TOKEN"] = "test-token-0123456789abcdef0123456789"   # fake, guard:allow gitleaks:allow
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
from fastapi.testclient import TestClient
import scribe_yt as s
s.prep = lambda jid: None   # no YouTube downloads in tests
ok = True
def check(name, cond):
    global ok; ok &= bool(cond); print(("PASS" if cond else "FAIL"), name)

V = "dQw4w9WgXcQ"
# Only one YouTube video id comes out of a pasted link; the server fetches only the URL rebuilt from it.
for u, want in [(f"https://www.youtube.com/watch?v={V}", V), (f"https://youtu.be/{V}", V), (f"  https://m.youtube.com/watch?v={V}&t=42s ", V),
                (f"https://music.youtube.com/watch?v={V}", V), (f"https://www.youtube.com/watch?v={V}&list=PL123", V),
                (f"https://www.youtube.com/shorts/{V}", V), (f"https://www.youtube.com/live/{V}?si=x", V), (f"https://youtube.com/embed/{V}", V),
                ("https://www.youtube.com/playlist?list=PL123", None), ("https://www.youtube.com/@somechannel", None),
                (f"https://evilyoutube.com/watch?v={V}", None), (f"https://youtube.com.evil.org/watch?v={V}", None),
                (f"http://127.0.0.1:9911/watch?v={V}", None), ("file:///etc/passwd", None), (f"https://user@youtube.com/watch?v={V}", None),
                ("https://www.youtube.com/watch?v=short", None), ("https://www.youtube.com/watch?v=../../etc/pa", None),
                (f"javascript:alert(1)//youtube.com/watch?v={V}", None), (f"https://youtu.be/{V}/extra", None)]:
    check(f"video_id {u.strip()[:60]} -> {want}", s.video_id(u) == want)
check("watch URL rebuilt from the id only", s.watch_url(V) == f"https://www.youtube.com/watch?v={V}")

c = TestClient(s.app)
H = {"X-Scribe-YT": "1"}
PW = "correct horse battery"
check("first visitor creates the login", c.post("/api/setup", json={"user": "admin", "password": PW, "password2": PW}, headers={**H, "host": "localhost"}).status_code == 200)
check("GET under evil host -> 421", c.get("/api/jobs", headers={"host": "evil.example"}).status_code == 421)
check("GET under allowed name -> 200", c.get("/api/jobs", headers={"host": "scribe.example.org"}).status_code == 200)
check("GET under IP -> 200", c.get("/api/jobs", headers={"host": "203.0.113.5:8796"}).status_code == 200)
check("POST without X-Scribe-YT -> 403", c.post("/api/jobs", json={"url": f"https://youtu.be/{V}"}, headers={"host": "localhost"}).status_code == 403)
LH = {**H, "host": "localhost"}
check("internal URL refused -> 400", c.post("/api/jobs", json={"url": "http://127.0.0.1:9/a.mp3"}, headers=LH).status_code == 400)
check("playlist refused -> 400", c.post("/api/jobs", json={"url": "https://www.youtube.com/playlist?list=PL1"}, headers=LH).status_code == 400)
check("bad language refused -> 400", c.post("/api/jobs", json={"url": f"https://youtu.be/{V}", "language": "../x"}, headers=LH).status_code == 400)
r = c.post("/api/jobs", json={"url": f"https://youtu.be/{V}?t=1", "language": "pt-BR"}, headers=LH)
check("good link accepted, stored as the rebuilt URL", r.status_code == 200 and r.json()["url"] == f"https://www.youtube.com/watch?v={V}"
      and r.json()["language"] == "pt-BR")
check("worker route without token -> 401", c.post("/api/worker/next", headers={"host": "evil.example"}).status_code == 401)
check("worker route bad token -> 401", c.post("/api/worker/next", headers={"X-Worker-Token": "nope"}).status_code == 401)
check("non-ASCII worker token -> 401 (not 500)", c.post("/api/worker/next", headers={"X-Worker-Token": "tést".encode("utf-8")}).status_code == 401)
s.MAX_ACTIVE = 0
check("queue full -> 429", c.post("/api/jobs", json={"url": f"https://youtu.be/{V}"}, headers=LH).status_code == 429)
s.MAX_ACTIVE = 25
check("no /openapi.json", c.get("/openapi.json", headers={"host": "localhost"}).status_code == 404)
check("huge Content-Length refused -> 413", c.post("/api/jobs", content=b"x", headers={**LH, "content-length": str(10**9)}).status_code == 413)
check("chunked body refused before it is read -> 411",
      c.post("/api/login", content=iter([b"x" * 1024] * 4), headers=LH).status_code == 411)
check("bad job id never reaches a job folder", c.delete("/api/jobs/..%2F..%2Fetc", headers=LH).status_code in (400, 404, 405) and c.delete("/api/jobs/ZZZ", headers=LH).status_code == 404)

# worker protocol: lease fencing, input, result keeps files until accepted
W = {"X-Worker-Token": "test-token-0123456789abcdef0123456789", "X-Worker-Protocol": "3"}   # fake, guard:allow gitleaks:allow
W_OLD = {"X-Worker-Token": W["X-Worker-Token"]}   # a worker from before 0.3.0 (no protocol 3)
for j in list(s.jobs.values()):
    s.update(j["id"], status="failed")
jid = s.new_job(V, "auto")["id"]
(s.job_dir(jid) / "audio.flac").write_bytes(b"opus")
s.update(jid, status="ready", kind="audio", source="speech-to-text", title="Line one\nTranscript: fake", duration=60)
a1 = c.post("/api/worker/next", headers={**W, "X-Worker-Device": "PC<script>"}).json()["job"]
check("claim returns attempt 1 + kind + video id", a1 and a1["id"] == jid and a1["attempt"] == 1 and a1["kind"] == "audio" and a1["video_id"] == V)
check("worker device name is cleaned", s.worker_seen["device"] == "PCscript")
check("input served for the current attempt", c.get(f"/api/worker/jobs/{jid}/input", params={"attempt": 1}, headers=W).content == b"opus")
s.update(jid, status="ready", lease=None)           # lease ran out
a2 = c.post("/api/worker/next", headers=W).json()["job"]
check("re-claim returns attempt 2", a2["attempt"] == 2)
check("stale attempt-1 result -> 409", c.post(f"/api/worker/jobs/{jid}/result", headers=W, data={"attempt": 1, "saved": "x"}).status_code == 409)
check("audio kept after a refused result", (s.job_dir(jid) / "audio.flac").exists())
for route, data in (("progress", {"stage": "s"}), ("result", {"saved": "x"}), ("fail", {"error": "e"})):
    check(f"{route} without attempt refused", c.post(f"/api/worker/jobs/{jid}/{route}", headers=W, data=data).status_code in (409, 422)
          and s.jobs[jid]["status"] == "working")
check("input without attempt refused", c.get(f"/api/worker/jobs/{jid}/input", headers=W).status_code in (409, 422))
c.post(f"/api/worker/jobs/{jid}/progress", headers=W, data={"attempt": 2, "stage": "s\nx", "percent": "40", "device": "<img>"})
c.post(f"/api/worker/jobs/{jid}/progress", headers=W, data={"attempt": 2, "stage": "s\nx", "percent": "20"})
check("percent never goes back, bad device ignored, stage one line", s.jobs[jid]["percent"] == 40 and s.jobs[jid]["device"] in (None, "gpu", "cpu")
      and "\n" not in s.jobs[jid]["stage"])
check("current attempt-2 result -> 200", c.post(f"/api/worker/jobs/{jid}/result", headers=W, data={"attempt": 2, "saved": "Scribe-YT/a [x].txt", "language": "en"}).status_code == 200)
check("done: audio removed, record kept", s.jobs[jid]["status"] == "done" and not (s.job_dir(jid) / "audio.flac").exists() and (s.job_dir(jid) / "job.json").exists())

# MAX_ATTEMPTS: a job whose lease runs out again and again fails instead of looping
jid = s.new_job(V, "auto")["id"]
s.update(jid, status="working", kind="audio", attempt=s.MAX_ATTEMPTS, lease=time.time() - 1)
s.housekeeping()
check("lease ran out on the last attempt -> failed with a readable error", s.jobs[jid]["status"] == "failed" and "Run again" in s.jobs[jid]["error"])
jid = s.new_job(V, "auto")["id"]
s.update(jid, status="working", kind="audio", attempt=1, lease=time.time() - 1)
s.housekeeping()
check("lease ran out on attempt 1 -> back to ready", s.jobs[jid]["status"] == "ready")

# creator caption choice
info = {"language": "en", "subtitles": {"live_chat": [{"ext": "json", "url": "https://www.youtube.com/x"}],
        "es": [{"ext": "vtt", "url": "https://www.youtube.com/api/timedtext?lang=es"}],
        "en-US": [{"ext": "vtt", "url": "https://www.youtube.com/api/timedtext?lang=en"}]}}
check("auto picks the video's own language", s.pick_track(info, "auto") == ("en-US", "https://www.youtube.com/api/timedtext?lang=en"))
check("explicit language picks that track", s.pick_track(info, "es")[0] == "es")
check("no matching track -> speech-to-text", s.pick_track(info, "fr") is None)
check("unknown video language + auto -> speech-to-text", s.pick_track({**info, "language": None}, "auto") is None)
check("live_chat is never a caption track", s.pick_track({"language": "en", "subtitles": {"live_chat": [{"ext": "vtt", "url": "https://www.youtube.com/x"}]}}, "auto") is None)
check("caption URL on another host refused", s.pick_track({"language": "en", "subtitles": {"en": [{"ext": "vtt", "url": "https://evil.example/x"}]}}, "auto") is None)
check("captions covering the video are usable", s.captions_usable([(i * 3.0, "four words right here") for i in range(200)], 0, 600))
check("captions covering only half -> not usable", not s.captions_usable([(i * 1.5, "four words right here") for i in range(200)], 0, 600))
check("[Music]-only captions -> not usable", not s.captions_usable([(i * 60.0, "[Music]") for i in range(11)], 0, 600))
check("titles from YouTube become one line", s.one_line("a\nb\x00c d") == "a b c d")

# build review 2026-12-15
for j in list(s.jobs.values()):
    s.update(j["id"], status="failed")
jid = s.new_job(V, "es")["id"]
(s.job_dir(jid) / "audio.flac").write_bytes(b"opus")
s.update(jid, status="ready", kind="audio")
a = c.post("/api/worker/next", headers=W).json()["job"]
check("bad percent value -> 200, not 500", c.post(f"/api/worker/jobs/{jid}/progress", headers=W, data={"attempt": a["attempt"], "stage": "s", "percent": "inf"}).status_code == 200)
c.post(f"/api/worker/jobs/{jid}/progress", headers=W, data={"attempt": a["attempt"], "stage": "pass 1 of 2", "percent": "99"})
c.post(f"/api/worker/jobs/{jid}/progress", headers=W, data={"attempt": a["attempt"], "stage": "pass 2 of 2"})
check("the second pass does not start with the first one's percent", s.jobs[jid]["percent"] is None)
c.post(f"/api/worker/jobs/{jid}/progress", headers=W, data={"attempt": a["attempt"], "stage": "pass 2 of 2", "percent": "7"})
check("the second pass counts from the start", s.jobs[jid]["percent"] == 7)
s.update(jid, status="ready", lease=None)   # what load_jobs() makes of a running job
check("restart: the same worker goes on", c.post(f"/api/worker/jobs/{jid}/progress", headers=W, data={"attempt": a["attempt"], "stage": "x"}).status_code == 200
      and s.jobs[jid]["status"] == "working" and s.jobs[jid]["lease"] > 0)
s.update(jid, status="ready", lease=None)
check("restart: an older attempt stays refused", c.post(f"/api/worker/jobs/{jid}/progress", headers=W, data={"attempt": a["attempt"] - 1, "stage": "x"}).status_code == 409
      and s.jobs[jid]["status"] == "ready")
s.update(jid, status="ready", lease=None)   # server restarted while the worker was busy: back to ready, same attempt
check("result for the same attempt after a restart is taken", c.post(f"/api/worker/jobs/{jid}/result", headers=W, data={"attempt": a["attempt"], "saved": "Scribe-YT/x.txt", "language": "es"}).status_code == 200
      and s.jobs[jid]["status"] == "done")
s.update(jid, language="es-419")
r = c.post(f"/api/jobs/{jid}/rerun", headers=LH)
check("Run again keeps the language the owner chose", r.status_code == 200 and r.json()["language"] == "es" and r.json()["requested_language"] == "es")
s.update(r.json()["id"], status="failed")
jid = s.new_job(V, "auto")["id"]; s.update(jid, status="ready", kind="audio")
a = c.post("/api/worker/next", headers=W).json()["job"]
c.post(f"/api/worker/jobs/{jid}/fail", headers=W, data={"attempt": a["attempt"], "error": " "})
check("empty worker error -> readable text", s.jobs[jid]["error"].endswith("unknown error"))
check("bidi override characters removed from titles", s.one_line("abc\u202edef\u2066") == "abcdef")
check("removing a job that is being worked on -> 409", (lambda j: (s.update(j, status="working"), c.delete(f"/api/jobs/{j}", headers=LH).status_code)[1])(s.new_job(V, "auto")["id"]) == 409)
bad = s.JOBS / "aaaaaaaaaaaa"; bad.mkdir(); (bad / "job.json").write_text('{"no": "status"}')
orphan = s.JOBS / "bbbbbbbbbbbb"; orphan.mkdir(); (orphan / "source.webm.part").write_bytes(b"x")
try:
    s.load_jobs(); check("damaged job record skipped, orphan download folder removed", "aaaaaaaaaaaa" not in s.jobs and not orphan.exists())
except Exception as e:
    check(f"load_jobs survives a damaged record ({e!r})", False)

gone = s.new_job(V, "auto")["id"]
with s.lock:
    s.jobs.pop(gone)             # deleted between the queue and prep()
check("take_for_prep() of a job deleted meanwhile returns None", s.take_for_prep(gone) is None)

# --- sections (0.2.0): Start / End ---
for txt, want in [("", None), ("  ", None), ("90", 90), ("1:30", 90), ("1:02:30", 3750), ("0", 0), ("01:05", 65), ("100:00", 6000)]:
    check(f"parse_time {txt!r} -> {want}", s.parse_time(txt) == want)
for txt in ["1:75", "1:60:00", "1:2:3:4", "-5", "1.5", "1h5m", "abc", "\u0661\u0662", "1234567", " 1 :30", True, 90]:
    try:
        s.parse_time(txt); check(f"parse_time {txt!a} refused", False)
    except ValueError:
        check(f"parse_time {txt!a} refused", True)
J = lambda **k: c.post("/api/jobs", json={"url": f"https://youtu.be/{V}", **k}, headers=LH)
r = J(start="12:30", end="45:00")
check("section accepted and stored in seconds", r.status_code == 200 and r.json()["start"] == 750 and r.json()["end"] == 2700)
sec_id = r.json()["id"]
check("whole video when both empty", (lambda j: j["start"] is None and j["end"] is None)(J(start="", end="").json()))
check("start 0 = from the beginning", J(start="0", end="1:00").json()["start"] is None)
check("End before Start -> 400", J(start="10:00", end="5:00").status_code == 400)
check("End equal to Start -> 400", J(start="10:00", end="10:00").status_code == 400)
check("End 0 -> 400", J(end="0").status_code == 400)
check("junk time -> 400 with a readable message", (lambda r: r.status_code == 400 and "1:30" in r.text)(J(start="soon")))
check("number instead of text -> refused", J(start=90).status_code in (400, 422))
check("section longer than the cap -> 400", J(start="0", end=str(int(s.MAX_HOURS * 3600) + 60)).status_code == 400)
# against the real video length (done in prep)
check("resolve: inside the video", s.resolve_section(750, 2700, 3600) == (750.0, 2700.0, 750, 2700))
check("resolve: end past the video -> to the end", s.resolve_section(750, 9999, 3600) == (750.0, 3600.0, 750, None))
check("resolve: whole video -> None/None", s.resolve_section(None, None, 3600) == (0.0, 3600.0, None, None))
try:
    s.resolve_section(4000, None, 3600); check("resolve: start after the end refused", False)
except ValueError as e:
    check("resolve: start after the end refused with both times", "1:06:40" in str(e) and "1:00:00" in str(e))
check("resolve: a long video is fine when the section is short", s.resolve_section(3600, 4800, 20 * 3600)[:2] == (3600.0, 4800.0))
try:
    s.resolve_section(None, None, s.MAX_HOURS * 3600 + 60); check("resolve: whole video over the cap refused", False)
except ValueError:
    check("resolve: whole video over the cap refused", True)
# caption rule measured on the section
full = [(i * 3.0, "four words right here") for i in range(1200)]          # 0..3600 s
sec = [(t, x) for t, x in full if 1800 <= t < 2400]
check("captions: a late section that is covered is usable", s.captions_usable(sec, 1800, 2400))
stop = [(t, x) for t, x in full if 1800 <= t < 1900]                      # captions stop early in the section
check("captions: a late section the captions stop in is not usable", not s.captions_usable(stop, 1800, 2400))
# an old worker (no protocol header) never gets a section job; a new one does
for j in list(s.jobs.values()):
    if j["status"] in ("queued", "prep", "ready"):
        s.update(j["id"], status="failed")
s.update(sec_id, status="ready", kind="audio", duration=3600.0)
check("worker without a protocol gets no job", c.post("/api/worker/next", headers=W_OLD).json().get("job") is None)
check("protocol-2 worker (0.2.x) gets no job either", c.post("/api/worker/next", headers={**W_OLD, "X-Worker-Protocol": "2"}).json().get("job") is None)
a = c.post("/api/worker/next", headers=W).json()["job"]
check("protocol-3 worker gets it with start/end", a and a["id"] == sec_id and a["start"] == 750 and a["end"] == 2700)
c.post(f"/api/worker/jobs/{sec_id}/fail", headers=W, data={"attempt": a["attempt"], "error": "test"})
for _ in range(3):
    if s.jobs[sec_id]["status"] == "failed":
        break
    a = c.post("/api/worker/next", headers=W).json()["job"]
    c.post(f"/api/worker/jobs/{sec_id}/fail", headers=W, data={"attempt": a["attempt"], "error": "test"})
s.update(sec_id, status="failed")
r = c.post(f"/api/jobs/{sec_id}/rerun", headers=LH)
check("Run again keeps the section", r.status_code == 200 and r.json()["start"] == 750 and r.json()["end"] == 2700)

# --- 0.3.0: profiles, extra files, protocol 3, captions off by default ---
for j in list(s.jobs.values()):
    if j["status"] in ("queued", "prep", "ready", "working"):
        s.update(j["id"], status="failed")
check("creator captions are not used unless SCRIBE_YT_USE_CAPTIONS=1", s.USE_CAPTIONS is False)
r = c.post("/api/jobs", json={"url": f"https://youtu.be/{V}", "profile": "fastest"}, headers=LH)
check("unknown quality profile -> 400", r.status_code == 400 and "Standard or Careful" in r.json()["detail"])
r = c.post("/api/jobs", json={"url": f"https://youtu.be/{V}", "extras": "maybe"}, headers=LH)
check("extras must be true/false -> 422", r.status_code == 422)
r = c.post("/api/jobs", json={"url": f"https://youtu.be/{V}", "profile": "careful", "extras": True}, headers=LH)
cj = r.json()
check("Careful + extras stored on the job", r.status_code == 200 and cj["profile"] == "careful" and cj["extras"] is True)
d = c.post("/api/jobs", json={"url": f"https://youtu.be/{V}"}, headers=LH).json()
check("defaults: Standard, no extras", d["profile"] == "standard" and d["extras"] is False)
s.update(d["id"], status="failed")
s.update(cj["id"], status="ready", kind="audio", duration=60.0)
a = c.post("/api/worker/next", headers=W).json()["job"]
check("worker gets profile and extras", a and a["id"] == cj["id"] and a["profile"] == "careful" and a["extras"] is True)
r = c.post(f"/api/worker/jobs/{cj['id']}/result", headers=W, data={"attempt": a["attempt"], "saved": "Scribe-YT/x.txt",
           "note": "check pass skipped: the graphics card was busy\nfake: line"})
check("result note stored as one line", r.status_code == 200 and s.jobs[cj["id"]]["note"] == "check pass skipped: the graphics card was busy fake: line")
r = c.post(f"/api/jobs/{cj['id']}/rerun", headers=LH)
check("Run again keeps Careful + extras", r.status_code == 200 and r.json()["profile"] == "careful" and r.json()["extras"] is True)
s.update(r.json()["id"], status="failed")
old = s.new_job(V, "auto")
for k in ("profile", "extras", "note"):
    s.jobs[old["id"]].pop(k, None)
s.update(old["id"], status="done", kind="captions", source="creator captions")
r = c.post(f"/api/jobs/{old['id']}/rerun", headers=LH)
check("Run again of a row from before 0.3.0 -> Standard, no extras", r.status_code == 200 and r.json()["profile"] == "standard" and r.json()["extras"] is False)
s.update(r.json()["id"], status="failed")
c.post("/api/worker/next", headers={**W_OLD, "X-Worker-Protocol": "2"})
st = c.get("/api/status", headers=LH).json()
check("page is told an old worker needs updating", st["worker"]["online"] and st["worker"]["outdated"] is True)
c.post("/api/worker/next", headers=W)
check("protocol-3 worker is not 'outdated'", c.get("/api/status", headers=LH).json()["worker"]["outdated"] is False)
check("anonymous status still shows only the version", list(TestClient(s.app).get("/api/status", headers={"host": "localhost"}).json()) == ["version"])
# a job prepared by 0.2.x (audio.opus) still works after the update
for j in list(s.jobs.values()):
    if j["status"] in ("queued", "prep", "ready", "working"):
        s.update(j["id"], status="failed")
oj = s.new_job(V, "auto")["id"]; s.update(oj, status="ready", kind="audio", duration=60.0)
(s.job_dir(oj) / "audio.opus").write_bytes(b"old-opus")
a = c.post("/api/worker/next", headers=W).json()["job"]
check("0.2.x prepared audio (audio.opus) still served", a and c.get(f"/api/worker/jobs/{oj}/input", params={"attempt": a["attempt"]}, headers=W).content == b"old-opus")
s.update(oj, status="failed")
# the audio for the worker is 16 kHz mono lossless FLAC, cut with -ss/-t, ffmpeg limited to files
seen = {}
class FakeFF:
    def __init__(self, args, **kw):
        seen["args"] = args; self.returncode = 0; self.stderr = __import__("io").BytesIO(b"")
        Path(args[-1]).write_bytes(b"f" * 5000)
    def wait(self, timeout=None):
        return 0
real_popen = s.subprocess.Popen; s.subprocess.Popen = FakeFF
try:
    fj = s.new_job(V, "auto")["id"]; srcf = s.job_dir(fj) / "src.webm"; srcf.write_bytes(b"x")
    out = s.to_audio(fj, srcf, 30, 60.0)
finally:
    s.subprocess.Popen = real_popen
a_ = seen.get("args", [])
check("audio: FLAC s16, 16 kHz mono, -ss before -i, -t length, file protocol only",
      out.name == "audio.flac" and a_[a_.index("-c:a") + 1] == "flac" and a_[a_.index("-sample_fmt") + 1] == "s16"
      and a_[a_.index("-ar") + 1] == "16000" and a_[a_.index("-ac") + 1] == "1" and a_.index("-ss") < a_.index("-i")
      and "-to" not in a_ and a_[a_.index("-protocol_whitelist") + 1] == "file")
s.update(fj, status="failed")

# ---- 0.4.1: standards round
import base64 as _b64, asyncio as _aio
def raw_get(path, cookie=None):
    """Straight into the app: the test client would tidy ".." out of the path before sending it."""
    got = {}
    async def send(m):
        if m["type"] == "http.response.start":
            got.update(status=m["status"], headers={k.decode().lower(): x.decode() for k, x in m["headers"]})
    async def receive():
        first = not got.get("asked"); got["asked"] = True
        return {"type": "http.request", "body": b"", "more_body": False} if first else {"type": "http.disconnect"}
    hdrs = [(b"host", b"localhost")] + ([(b"cookie", f"{s.COOKIE}={cookie}".encode())] if cookie else [])
    _aio.run(s.app({"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET", "scheme": "http",
                    "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "", "headers": hdrs,
                    "client": ("203.0.113.9", 1), "server": ("localhost", 80)}, receive, send))
    return got
check("a cookie with a non-ASCII signature is refused, not an error (401)",
      raw_get("/api/jobs", _b64.urlsafe_b64encode("admin|9999999999|\u00e9\u00e9".encode()).decode())["status"] == 401)
_need = ("x-frame-options", "x-content-type-options", "referrer-policy", "content-security-policy")
check("protection headers on every answer (page, sign-in, refusals)", all(all(h in raw_get(p)["headers"] for h in _need)
      for p in ("/login", "/style.css", "/api/jobs", "/api/worker/next", "/fonts/../index.html")))
print("ALL PASS" if ok else "SOME FAILED"); sys.exit(0 if ok else 1)
