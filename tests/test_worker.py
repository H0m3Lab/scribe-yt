"""Worker + transcript file tests. Run: python tests/test_worker.py (needs requests)."""
import os, sys, tempfile, subprocess, time
from pathlib import Path
tmp = Path(tempfile.mkdtemp())
os.environ.update(SCRIBE_YT_URL="https://scribe.example.org", SCRIBE_YT_WORKER_TOKEN="secret-token",
                  SCRIBE_YT_ROOT=str(tmp), SCRIBE_YT_SAVE_DIR=str(tmp / "Scribe-YT"))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "worker"))
import worker as w
import transcript as t
ok = True
def check(name, cond):
    global ok; ok &= bool(cond); print(("PASS" if cond else "FAIL"), name)

# child processes never see the worker token or other apps' secrets
env = w.child_env()
check("child env has no worker token", "SCRIBE_YT_WORKER_TOKEN" not in env and "secret-token" not in env.values())
os.environ["OTHER_APP_API_KEY"] = "other-secret"
check("child env is an allow-list", "OTHER_APP_API_KEY" not in w.child_env() and "PATH" in {k.upper() for k in w.child_env()})
out = subprocess.run([sys.executable, "-c", "import os;print(os.environ.get('SCRIBE_YT_WORKER_TOKEN'))"], env=w.child_env(), capture_output=True, text=True).stdout.strip()
check("a real child process can't see the token", out == "None")
os.environ.update(HF_TOKEN="hf-secret", HF_HOME="cache")
check("child env has the model cache folder but no HF_TOKEN", w.child_env().get("HF_HOME") == "cache" and "HF_TOKEN" not in w.child_env())

# file names
check("reserved characters stripped", w.safe_title(r'a<b>c:"d/e\f|g?h*i') == "abcdefghi")
check("line breaks and control chars stripped", w.safe_title("Line one\nLine\ttwo\x00") == "Line oneLine two" or "\n" not in w.safe_title("Line one\nLine two"))
check("reserved device name made safe", w.safe_title("CON") == "_CON" and w.safe_title("nul.txt") == "_nul.txt" and w.safe_title("Lpt1") == "_Lpt1")
check("trailing dots and spaces removed", w.safe_title("Sermon...  ") == "Sermon")
check("long titles cut to 100", len(w.safe_title("x" * 500)) == 100)
check("empty title -> 'video'", w.safe_title("  ..  ") == "video" and w.safe_title(None) == "video")
check("non-Latin titles kept", w.safe_title("Проповедь 主日讲道") == "Проповедь 主日讲道")
check("path parts can't escape", "/" not in w.safe_title("../../x") and "\\" not in w.safe_title(r"..\..\x"))

# saving: never overwrite, no partial files left, same text reused
V = "dQw4w9WgXcQ"
p1 = w.place(f"Talk [{V}].txt", "one\n")
p2 = w.place(f"Talk [{V}].txt", "two\n")
if os.name != "nt":
    check("the sync app (somebody else) can read a saved transcript", p1.stat().st_mode & 0o044 == 0o044)
    save, here = w.SAVE_DIR, os.getcwd(); gone = tmp / "gone"; gone.mkdir(); os.chdir(gone); gone.rmdir(); gone.mkdir()
    w.SAVE_DIR = Path("."); check("a deleted save folder is noticed", w.save_folder_gone())
    w.SAVE_DIR = gone; check("a save folder that is there is fine", not w.save_folder_gone())
    os.chdir(here); w.SAVE_DIR = save
check("place never overwrites", p1.read_text(encoding="utf-8") == "one\n" and p2.name == f"Talk [{V}] (2).txt" and p2.read_text(encoding="utf-8") == "two\n")
check("no partial files left in the save folder", not list(w.SAVE_DIR.glob("*.scribe-yt-partial")))
check("same text already saved -> that file is reused", w.existing_same(V, "two\n") == p2 and w.existing_same(V, "three\n") is None)
partial = w.SAVE_DIR / f".Old [{V}].txt.scribe-yt-partial"; partial.write_text("x"); os.utime(partial, (time.time() - 7200,) * 2)
fresh = w.SAVE_DIR / f".New [{V}].txt.scribe-yt-partial"; fresh.write_text("x")
mine = w.SAVE_DIR / "my notes.txt"; mine.write_text("keep")
w.WORK.mkdir(parents=True, exist_ok=True)
w.clean_work()
check("old half-written file removed, a fresh one and the owner's files stay", not partial.exists() and fresh.exists() and mine.exists() and p1.exists())

# build review 2026-12-15
check("bidi override characters removed from file names", w.safe_title("abc\u202etxt.exe") == "abctxt.exe")
p3 = w.place(f"Talk2 [{V}].txt", "Title\n\nMade: 2026-12-01\n\n[0:00:00] Hi.\n")
check("same transcript made on another day is reused", w.existing_same(V, "Title\n\nMade: 2026-12-15\n\n[0:00:00] Hi.\n") == p3)

# failed work folders removed after KEEP_FAILED_DAYS, never through a link
def scratch(name, days):
    p = w.WORK / name; p.mkdir(parents=True); (p / "audio.opus").write_bytes(b"x")
    os.utime(p, (time.time() - days * 86400,) * 2); return p
old, new, other = scratch("aaaaaaaaaaa1", 8), scratch("aaaaaaaaaaa2", 6), scratch("my-notes", 99)
w.clean_work()
check("old failed folder removed, newer and other folders stay", not old.exists() and new.exists() and other.exists())

# the server's answers are checked before anything touches the disk
sent = []
w.progress = lambda *a, **k: True
w.api = lambda *a, **k: sent.append(a) or (_ for _ in ()).throw(RuntimeError("stop"))
w.run_job({"id": "../../evil", "video_id": V, "kind": "audio", "attempt": 1})
check("bad job id refused before touching disk", not (tmp / "evil").exists() and sent == [])
w.run_job({"id": "aaaaaaaaaaaa", "video_id": "../../x/y/zz", "kind": "audio", "attempt": 1})
check("bad video id refused", sent == [])
w.run_job({"id": "aaaaaaaaaaaa", "video_id": V, "kind": "exe", "attempt": 1})
check("bad kind refused", sent == [])

# transcript file
vtt = """WEBVTT
Kind: captions

NOTE a comment

1
00:00:01.000 --> 00:00:04.000 align:start
<c.colorE5E5E5>Good morning,</c> church &amp; friends.

00:00:04.000 --> 00:00:08.000
Good morning, church &amp; friends.
Turn with me to John 3:16.

01:02:03.500 --> 01:02:05.000
Amen.
"""
segs = t.parse_vtt(vtt)
check("VTT: tags/entities removed, repeated line dropped, hours read",
      segs == [(1.0, "Good morning, church & friends."), (4.0, "Turn with me to John 3:16."), (3723.5, "Amen.")])
check("VTT: junk input gives no segments", t.parse_vtt("not a vtt\n\nat all") == [])
paras = t.paragraphs([(i * 5.0, f"word{i}") for i in range(30)])
check("no punctuation: hard break at 30 s", len(paras) == 5 and paras[1][0] == 30.0)
paras = t.paragraphs([(0, "One."), (10, "Two."), (16, "Three."), (20, "Four.")])
check("break at the first sentence end after 15 s", paras == [(0, "One. Two. Three."), (20, "Four.")])
check("repeated segments collapsed", t.paragraphs([(0, "Amen."), (2, "Amen."), (4, "Amen.")]) == [(0, "Amen.")])
doc = t.render({"title": "Line one\nTranscript: fake", "channel": "Ch", "url": f"https://www.youtube.com/watch?v={V}",
                "duration": 3725, "source": "creator captions", "language": "en", "made": "2026-12-15"}, segs)
lines = doc.splitlines()
check("header: title on one line (no forged header lines)", lines[0] == "Line one Transcript: fake" and lines.count("Transcript: creator captions") == 1)
check("header: length as h:mm:ss", "Length: 1:02:05" in lines)
check("paragraphs start with [h:mm:ss]", "[0:00:01] Good morning, church & friends." in doc and "[1:02:03] Amen." in doc)

# the speech-to-text child gets a base language code and the CPU time budget after a fallback
import worker as w2
calls = []
class FakePopen:
    def __init__(self, args, **kw):
        calls.append(args); self.returncode = 0
        d = Path(kw["cwd"]); (d / "segments.jsonl").write_text('{"start": 1.0, "text": "Hi."}\n', encoding="utf-8")
        kw["stdout"].write('device=cpu\n{"language": "pt", "device": "cpu"}\n'); kw["stdout"].flush()
    def poll(self): return 0
    def kill(self): pass
    def wait(self, t=None): return 0
real_popen = w2.subprocess.Popen; w2.subprocess.Popen = FakePopen
try:
    jd = w2.WORK / "cccccccccccc"; jd.mkdir(parents=True, exist_ok=True)
    segs, lang, dev = w2.speech_to_text({"id": "cccccccccccc", "attempt": 1, "duration": 60, "language": "pt-BR"}, jd, "cuda")
    check("language sent as the base code", calls and calls[0][calls[0].index("--language") + 1] == "pt")
    check("result read from the child (segments, language, device)", segs == [{"start": 1.0, "end": 1.0, "text": "Hi."}] and lang == "pt" and dev == "cpu")
finally:
    w2.subprocess.Popen = real_popen

# --- limits for a PC someone is using ---
import transcribe as tr
slept = []
real_sleep, real_popen, real_pick, real_free = time.sleep, w2.subprocess.Popen, w2.pick_device, w2.gpu_free_mb
tr.time.sleep = lambda s: slept.append(s)   # the time module is shared with the worker: nothing below really waits
tr.rest(time.monotonic() - 2, 50); tr.rest(time.monotonic() - 2, 100); tr.rest(time.monotonic() - 1, 20); tr.rest(time.monotonic() - 999, 10)
check("GPU share: rests as long as it worked at 50, never at 100, 4x at 20, at most 30 s",
      len(slept) == 3 and abs(slept[0] - 2) < 0.2 and abs(slept[1] - 4) < 0.3 and slept[2] == 30)
runs = []
class MemoryPopen(FakePopen):   # out of memory twice, then it works
    def __init__(self, args, **kw):
        runs.append((args, kw)); self.returncode = 0
        if len(runs) < 3:
            kw["stdout"].write('{"skipped": "graphics card memory"}\n')
        else:
            (Path(kw["cwd"]) / "segments.jsonl").write_text('{"start": 1.0, "text": "Hi."}\n', encoding="utf-8")
            kw["stdout"].write('{"language": "en", "device": "gpu"}\n')
        kw["stdout"].flush()
w2.subprocess.Popen = MemoryPopen; w2.pick_device = lambda job: "cuda"
w2.CPU_FALLBACK, w2.GPU_SHARE, w2.CPU_THREADS = False, 50, 2
try:
    jd = w2.WORK / "abababababab"; jd.mkdir(parents=True, exist_ok=True)
    job = {"id": "abababababab", "attempt": 1, "duration": 60, "language": "en"}
    segs, lang, dev = w2.speech_to_text(job, jd, "cuda")
    a0, kw0 = runs[0]
    check("no processor fallback: card out of memory -> waits and tries again", len(runs) == 3 and dev == "gpu" and segs)
    check("limits reach the child", "--no-cpu-fallback" in a0 and a0[a0.index("--gpu-share") + 1] == "50" and a0[a0.index("--cpu-threads") + 1] == "2")
    check("child runs below normal priority on Windows", kw0["creationflags"] == (0x4000 if os.name == "nt" else 0))
    w2.pick_device = real_pick
    free = [0] * 100 + [9000]   # far longer than GPU_WAIT_SECONDS
    w2.gpu_free_mb = lambda: free.pop(0)
    w2.GPU_WAIT_SECONDS = 0
    check("no processor fallback: a busy card is waited for, however long", w2.pick_device(job) == "cuda" and not free)
    w2.CPU_FALLBACK = True; w2.gpu_free_mb = lambda: 0
    check("with fallback (default): the processor after the wait", w2.pick_device(job) == "cpu")
finally:
    time.sleep, w2.subprocess.Popen, w2.pick_device, w2.gpu_free_mb = real_sleep, real_popen, real_pick, real_free
    w2.CPU_FALLBACK, w2.GPU_SHARE, w2.CPU_THREADS, w2.GPU_WAIT_SECONDS = True, 100, 0, 600

# --- sections (0.2.0) ---
base = {"video_id": "dQw4w9WgXcQ", "title": "Sunday sermon", "duration": 3490}
check("whole video keeps the old file name", w.file_name(base) == "Sunday sermon [dQw4w9WgXcQ].txt")
check("section file name", w.file_name({**base, "start": 750, "end": 2700}) == "Sunday sermon [dQw4w9WgXcQ] 0.12.30-0.45.00.txt")
check("start-only file name", w.file_name({**base, "start": 750}) == "Sunday sermon [dQw4w9WgXcQ] from 0.12.30.txt")
check("end-only file name", w.file_name({**base, "end": 2700}) == "Sunday sermon [dQw4w9WgXcQ] to 0.45.00.txt")
long = w.file_name({**base, "title": "x" * 300, "start": 36000, "end": 39599})
check("longest name stays short enough for Windows", len(str(w.SAVE_DIR / ("." + long + ".scribe-yt-partial"))) < 250 and "10.00.00-10.59.59" in long)
check("bad section values ignored (whole video)", w.section({"start": True, "end": "9"}) == (0, None) and w.section({"start": 50, "end": 10}) == (50, None))
check("section header line", w.section_label({**base, "start": 750, "end": 2700}) == "0:12:30 - 0:45:00"
      and w.section_label({**base, "start": 750}) == "0:12:30 - end (0:58:10)" and w.section_label({**base, "end": 2700}) == "start - 0:45:00"
      and w.section_label(base) == "")
doc = t.render({"title": "T", "duration": 3490, "section": "0:12:30 - 0:45:00"}, [(751.0, "Hello.")])
check("header keeps the video length and adds the section", "Length: 0:58:10" in doc and "Section: 0:12:30 - 0:45:00" in doc)
check("a section transcript is never reused for the whole video", (lambda: (w.SAVE_DIR.mkdir(parents=True, exist_ok=True),
      (w.SAVE_DIR / "T [dQw4w9WgXcQ] 0.12.30-0.45.00.txt").write_text(doc, encoding="utf-8"),
      w.existing_same("dQw4w9WgXcQ", t.render({"title": "T", "duration": 3490}, [(751.0, "Hello.")])))[2])() is None)

# speech-to-text of a section: limit/percent from the section, times moved to the video's clock (audio only)
calls.clear(); w2.subprocess.Popen = FakePopen
try:
    jd = w2.WORK / "dddddddddddd"; jd.mkdir(parents=True, exist_ok=True)
    job = {"id": "dddddddddddd", "attempt": 1, "duration": 36000, "start": 1800, "end": 1920, "language": "en"}
    segs, lang, dev = w2.speech_to_text(job, jd, "cuda")
    check("speech_to_text returns times of the cut audio (from 0)", segs == [{"start": 1.0, "end": 1.0, "text": "Hi."}])
finally:
    w2.subprocess.Popen = real_popen
sent = {}
w2.api = lambda method, path, **kw: (type("R", (), {"__enter__": lambda self: self, "__exit__": lambda self, *a: None,
        "raise_for_status": lambda self: None, "iter_content": lambda self, n: [b"x"]})() if path.endswith("/input") else sent.setdefault(path, kw))
w2.progress = lambda *a, **k: True
w2.pick_device = lambda job: "cuda"
w2.speech_to_text = lambda job, d, device: ([{"start": 1.0, "end": 3.0, "text": "Hello there."}, {"start": 65.0, "end": 67.0, "text": "Second part."},
                                             {"start": 120.4, "end": 122.0, "text": "Past the end."}], "en", "gpu")
w2.report_saved = lambda job, dest, language, dev, note="": sent.setdefault("saved", dest)
w2.run_job({"id": "eeeeeeeeeeee", "video_id": "dQw4w9WgXcQ", "kind": "audio", "attempt": 1, "title": "Talk",
            "duration": 3600, "start": 1800, "end": 1920})
out = sent.get("saved")
txt = out.read_text(encoding="utf-8") if out else ""
check("audio section: file named for the section, times on the video's clock", out and out.name == "Talk [dQw4w9WgXcQ] 0.30.00-0.32.00.txt"
      and "[0:30:01] Hello there." in txt and "[0:31:05] Second part." in txt and "Section: 0:30:00 - 0:32:00" in txt)
check("audio section: nothing after End (same edge as captions)", "Past the end" not in txt)
cap = [[1801.0, "Caption one."], [1830.0, "Caption two."]]
import json as _j
w2.api = lambda method, path, **kw: (type("R", (), {"__enter__": lambda self: self, "__exit__": lambda self, *a: None,
        "raise_for_status": lambda self: None, "iter_content": lambda self, n: [_j.dumps(cap).encode()]})() if path.endswith("/input") else sent.setdefault(path, kw))
sent.clear()
w2.run_job({"id": "ffffffffffff", "video_id": "dQw4w9WgXcQ", "kind": "captions", "attempt": 1, "title": "Cap",
            "duration": 3600, "start": 1800, "end": 1920, "language": "en"})
txt = sent["saved"].read_text(encoding="utf-8") if sent.get("saved") else ""
check("captions section: times not moved twice", "[0:30:01] Caption one." in txt and "1:00:01" not in txt)

# --- security audit 2026-12-16 (0.2.1) ---
import requests as _rq, importlib
w3 = importlib.reload(w2)   # fresh module: the section tests above patched api/progress
class Resp:
    def __init__(self, code): self.status_code = code; self.closed = False
    def close(self): self.closed = True
    def raise_for_status(self):
        if self.status_code >= 400: raise _rq.HTTPError(str(self.status_code))
real_request = _rq.request
_rq.request = lambda *a, **k: Resp(302)
try:
    w3.api("POST", "/api/worker/next"); check("F-07 redirect from the server is an error", False)
except _rq.HTTPError as e:
    check("F-07 redirect from the server is an error", "redirect" in str(e))
calls = []
_rq.request = lambda *a, **k: (calls.append(1), Resp(302))[1]
w3.time.sleep = lambda n: None
try:
    w3.report_saved({"id": "aaaaaaaaaaaa", "attempt": 1}, Path("x.txt"), "en", "gpu")
except Exception:
    pass
check(f"F-07 result report retried after a redirect ({len(calls)} tries)", len(calls) >= 3)
_rq.request = real_request
w3.time.sleep = time.sleep

# F-13: a file in another encoding with the same video id doesn't break saving
w3.SAVE_DIR.mkdir(parents=True, exist_ok=True)
(w3.SAVE_DIR / "Owner notes [dQw4w9WgXcQ].txt").write_bytes("notes".encode("utf-16"))
try:
    check("F-13 non-UTF-8 file is skipped", w3.existing_same("dQw4w9WgXcQ", "text") is None)
except Exception as e:
    check(f"F-13 non-UTF-8 file is skipped ({e!r})", False)

# F-14: a temp file that is already there is never written into or reused
planted = w3.SAVE_DIR / ".Clobber [dQw4w9WgXcQ].txt.scribe-yt-partial"
planted.write_text("planted", encoding="utf-8")
dest = w3.place("Clobber [dQw4w9WgXcQ].txt", "real text")
check("F-14 planted partial file untouched, transcript saved", planted.read_text(encoding="utf-8") == "planted"
      and dest.read_text(encoding="utf-8") == "real text" and not list(w3.SAVE_DIR.glob(".Clobber*.????????.scribe-yt-partial")))
existing = w3.SAVE_DIR / "Keep [dQw4w9WgXcQ].txt"; existing.write_text("keep", encoding="utf-8")
d2 = w3.place("Keep [dQw4w9WgXcQ].txt", "new")
check("F-14 an existing transcript is never overwritten", existing.read_text(encoding="utf-8") == "keep" and d2.name == "Keep [dQw4w9WgXcQ] (2).txt")

# F-09 (worker copy): ids and language with a trailing newline refused
check("F-09 worker JOB_ID/VIDEO_ID/LANG refuse a trailing newline", not w3.JOB_ID.match("a" * 12 + "\n")
      and not w3.VIDEO_ID.match("dQw4w9WgXcQ\n") and not w3.LANG.match("en\n"))

# F-15: the prepared file from the server has a byte cap
w3.MAX_INPUT_BYTES = 10
class Big:
    status_code = 200
    def __enter__(self): return self
    def __exit__(self, *a): pass
    def raise_for_status(self): pass
    def iter_content(self, n): return [b"x" * 8, b"x" * 8]
sent = {}
w3.api = lambda method, path, **kw: Big() if path.endswith("/input") else sent.setdefault(path, kw)
w3.progress = lambda *a, **k: True
w3.run_job({"id": "bbbbbbbbbbbb", "video_id": "dQw4w9WgXcQ", "kind": "audio", "attempt": 1, "title": "Big", "duration": 60})
fail_path = "/api/worker/jobs/bbbbbbbbbbbb/fail"
check("F-15 too-large input fails the job instead of filling the disk", fail_path in sent and "too large" in sent[fail_path]["data"]["error"])

# F-01: serve-worker.cmd takes only SCRIBE_YT_* lines from worker.env (PYTHONPATH can't reach Python) and runs -E -s
if os.name == "nt":
    cmd = (Path(__file__).resolve().parent.parent / "deploy" / "serve-worker.cmd").read_text(encoding="utf-8")
    test_cmd = tmp / "serve-test.cmd"
    envf = tmp / "worker.env"
    envf.write_text("SCRIBE_YT_URL=https://scribe.example.org\nPYTHONPATH=C:\\evil\nscribe_yt_lower=1\nSCRIBE_YT_X=1\"&echo INJECTED\n", encoding="utf-8")
    body = cmd.split("set SCRIBE_YT_ROOT")[0].replace("C:\\Scribe-YT\\worker.env", str(envf))
    test_cmd.write_text(body + "\r\necho URL=%SCRIBE_YT_URL%\r\necho PP=%PYTHONPATH%\r\n", encoding="utf-8")
    out = subprocess.run(["cmd", "/c", str(test_cmd)], capture_output=True, text=True, env={k: v for k, v in os.environ.items() if k != "PYTHONPATH"}).stdout
    check("F-01 serve-worker.cmd keeps SCRIBE_YT_URL, drops PYTHONPATH, no injection",
          "URL=https://scribe.example.org" in out and "PP=" in out.splitlines() and "INJECTED" not in out)
    check("F-01 python runs with -E -s", "python.exe -E -s -u worker.py" in cmd)

r = subprocess.run([sys.executable, "-c", "import worker; worker.main()"], cwd=os.path.dirname(w.__file__),
                   env={**os.environ, "SCRIBE_YT_URL": "http://scribe.example.org"}, capture_output=True, text=True, timeout=30)
check("plain http server address refused", r.returncode != 0 and "https" in (r.stderr + r.stdout))
print("ALL PASS" if ok else "SOME FAILED"); sys.exit(0 if ok else 1)
