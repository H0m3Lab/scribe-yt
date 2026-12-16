"""Regression tests for the 2026-12-16 security audit (0.2.1). Run: python tests/test_audit.py (needs the server
packages + httpx2). Each check fails on 0.2.0 and passes after the fix."""
import os, sys, socket, tempfile, threading, time, http.server
os.environ["SCRIBE_YT_DATA"] = tempfile.mkdtemp()
os.environ["SCRIBE_YT_WORKER_TOKEN"] = "audit-token-0123456789abcdef01234567"   # fake, guard:allow gitleaks:allow
os.environ["SCRIBE_YT_TRUSTED_PROXIES"] = "127.0.0.1"
APP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app")
sys.path.insert(0, APP)
from fastapi.testclient import TestClient
import scribe_yt as s
import transcript as t
s.prep = lambda jid: None   # no YouTube downloads in tests
ok = True
def check(name, cond):
    global ok; ok &= bool(cond); print(("PASS" if cond else "FAIL"), name)

TOKEN = "audit-token-0123456789abcdef01234567"   # fake, guard:allow gitleaks:allow
V = "dQw4w9WgXcQ"
c = TestClient(s.app)
LH = {"X-Scribe-YT": "1", "host": "localhost"}
PW = "correct horse battery"
c.post("/api/setup", json={"user": "admin", "password": PW, "password2": PW}, headers=LH)

# F-05: the token is not left in the environment that yt-dlp's children (deno, ffmpeg) copy
check("F-05 worker token removed from os.environ", "SCRIBE_YT_WORKER_TOKEN" not in os.environ and s.WORKER_TOKEN == TOKEN)

# F-02: caption addresses: strict https YouTube only; no redirects; no downgrade; size refused, not cut
for u, want in [("https://www.youtube.com/api/timedtext?v=x&lang=en", True), ("https://youtube.com/api/timedtext", True),
                ("https://www.youtube.com:443/api/timedtext", True), ("http://www.youtube.com/api/timedtext", False),
                ("https://127.0.0.1:9\\@www.youtube.com/x", False), ("https://user:pw@www.youtube.com/x", False),
                ("https://www.youtube.com.evil.org/x", False), ("https://evilyoutube.com/x", False),
                ("https://www.youtube.com:8443/x", False), ("https://www.youtube.com/x\n", False), ("https://www.you tube.com/x", False)]:
    check(f"F-02 youtube_https {u!a} -> {want}", s.youtube_https(u) == want)
check("F-02 pick_track refuses a backslash/userinfo caption URL",
      s.pick_track({"language": "en", "subtitles": {"en": [{"ext": "vtt", "url": "https://127.0.0.1:9\\@www.youtube.com/x"}]}}, "auto") is None)
hits = []
class Redirector(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        hits.append(self.path)
        self.send_response(302); self.send_header("Location", "/internal-secret"); self.end_headers()
    def log_message(self, *a): pass
srv = http.server.HTTPServer(("127.0.0.1", 0), Redirector)
threading.Thread(target=srv.serve_forever, daemon=True).start()
real_check = s.youtube_https
s.youtube_https = lambda url: url.startswith("http://127.0.0.1")   # let the test server pass the address check only
try:
    s.fetch_captions(f"http://127.0.0.1:{srv.server_port}/captions"); check("F-02 redirect refused", False)
except Exception as e:
    check("F-02 redirect is refused, its target never requested", hits == ["/captions"] and "another address" in str(e))
class Big(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"WEBVTT\n" + b"x" * (s.MAX_VTT_BYTES + 10) if self.path == "/big" else b"WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nHi\n"
        self.send_response(200); self.send_header("Content-Type", "text/vtt"); self.send_header("Content-Length", str(len(body))); self.end_headers()
        self.wfile.write(body)
    def log_message(self, *a): pass
srv2 = http.server.HTTPServer(("127.0.0.1", 0), Big)
threading.Thread(target=srv2.serve_forever, daemon=True).start()
try:
    s.fetch_captions(f"http://127.0.0.1:{srv2.server_port}/big"); check("F-02 caption file over 20 MB refused", False)
except ValueError as e:
    check("F-02 caption file over 20 MB refused (not cut)", "20 MB" in str(e))
os.environ["http_proxy"] = os.environ["HTTP_PROXY"] = "http://127.0.0.1:1"   # a proxy that doesn't exist
try:
    check("F-02 proxy settings from the environment are ignored", b"Hi" in s.fetch_captions(f"http://127.0.0.1:{srv2.server_port}/ok"))
except Exception as e:
    check(f"F-02 proxy settings from the environment are ignored ({e!r})", False)
finally:
    os.environ.pop("http_proxy", None); os.environ.pop("HTTP_PROXY", None)
srv2.shutdown()
s.youtube_https = real_check
srv.shutdown()
check("F-02 '@' in the query is fine, in the host part refused", s.youtube_https("https://www.youtube.com/api/timedtext?x=a@b")
      and not s.youtube_https("https://a@www.youtube.com/x"))

# F-04: unclosed "<" in captions no longer takes quadratic time
t0 = time.time(); t.parse_vtt("WEBVTT\n\n00:00:01.000 --> 00:00:02.000\n" + "<" * 400_000); took = time.time() - t0
check(f"F-04 400k unclosed '<' parsed in {took:.2f}s (was minutes)", took < 2)
# F-19: control and direction characters never reach a transcript
check("F-19 control/bidi characters removed", t.clean("a\x00b\x07c‮d") == "abcd")

# F-09: a trailing newline is not part of an id or language
check("F-09 video id with a newline refused", s.video_id(f"https://www.youtube.com/watch?v={V}%0A") is None
      and c.post("/api/jobs", json={"url": f"https://www.youtube.com/watch?v={V}\n"}, headers=LH).json().get("video_id") in (None, V))
check("F-09 JOB_ID/LANG/TIME refuse a trailing newline", not s.JOB_ID.match("a" * 12 + "\n") and not s.LANG.match("en\n")
      and not s.TIME.match("90\n"))

# F-08: X-Forwarded-Proto: the proxy's (last) value counts
from starlette.requests import Request
def req(hdrs):
    return Request({"type": "http", "scheme": "http", "client": ("127.0.0.1", 5), "headers": [(k.lower().encode(), v.encode()) for k, v in hdrs],
                    "method": "GET", "path": "/", "query_string": b"", "server": ("x", 80)})
check("F-08 'http, https' from the proxy -> https", s.scheme(req([("X-Forwarded-Proto", "http, https")])) == "https")
check("F-08 two headers http then https -> https", s.scheme(req([("X-Forwarded-Proto", "http"), ("X-Forwarded-Proto", "https")])) == "https")
check("F-08 client 'https' then proxy 'http' -> http", s.scheme(req([("X-Forwarded-Proto", "https, http")])) == "http")

# F-10: malformed Host headers refused
for h in ["[localhost]evil.com", "[127.0.0.1].evil.com", "[::1]evil.com", "localhost:evil.com", "127.0.0.1:notaport", "[::1]:x"]:
    check(f"F-10 Host {h!r} refused", not s.host_ok(h))
for h in ["localhost", "localhost:8796", "192.0.2.10", "192.0.2.10:8796", "[::1]", "[::1]:8796", "scribe.example.org"]:
    check(f"F-10 Host {h!r} still allowed", s.host_ok(h) if h != "scribe.example.org" else not s.host_ok(h))

# F-12: capacity counted and added in one step
s.MAX_ACTIVE = 2
for j in list(s.jobs.values()):
    s.update(j["id"], status="failed")
codes = []
th = [threading.Thread(target=lambda: codes.append(c.post("/api/jobs", json={"url": f"https://youtu.be/{V}"}, headers=LH).status_code)) for _ in range(6)]
[x.start() for x in th]; [x.join() for x in th]
check(f"F-12 parallel adds stop at MAX_ACTIVE ({codes.count(200)} accepted)", codes.count(200) == 2 and sum(1 for j in s.jobs.values() if j["status"] in s.ACTIVE) == 2)
s.MAX_ACTIVE = 25
# F-12: a stale /fail can't fail the current attempt; housekeeping can't overwrite a finished job
for j in list(s.jobs.values()):
    s.update(j["id"], status="failed")
jid = s.new_job(V, "auto")["id"]; s.update(jid, status="ready", kind="audio")
W = {"X-Worker-Token": TOKEN, "X-Worker-Protocol": "3"}
a1 = c.post("/api/worker/next", headers=W).json()["job"]
s.update(jid, status="ready", lease=None)
a2 = c.post("/api/worker/next", headers=W).json()["job"]
(s.job_dir(jid) / "audio.flac").write_bytes(b"x" * 10)
r = c.post(f"/api/worker/jobs/{jid}/fail", headers=W, data={"attempt": a1["attempt"], "error": "late"})
check("F-12 stale fail refused, current attempt and its audio kept", r.status_code == 409 and s.jobs[jid]["status"] == "working"
      and (s.job_dir(jid) / "audio.flac").exists())
c.post(f"/api/worker/jobs/{jid}/result", headers=W, data={"attempt": a2["attempt"], "saved": "Scribe-YT/x.txt"})
s.jobs[jid].update(lease=1, attempt=s.MAX_ATTEMPTS)
s.housekeeping()
check("F-12 housekeeping never fails a finished job", s.jobs[jid]["status"] == "done")

# F-11: wrong worker tokens are slowed down; short tokens refused at start
t0 = time.time(); c.post("/api/worker/next", headers={"X-Worker-Token": "nope"}); slow = time.time() - t0
check(f"F-11 wrong worker token answered after {slow:.1f}s", slow >= 0.9)
import subprocess
r = subprocess.run([sys.executable, "-c", "import scribe_yt"], cwd=APP, capture_output=True, text=True, timeout=60,
                   env={**os.environ, "SCRIBE_YT_WORKER_TOKEN": "short", "SCRIBE_YT_DATA": tempfile.mkdtemp()})
check("F-11 a short worker token stops the server with a message", r.returncode != 0 and "32 characters" in r.stderr)

# F-20: no temp file with the login secrets left behind
s.end_all_sessions()
check("F-20 end_all_sessions leaves no .login-*.tmp", not list(s.DATA.glob(".login-*.tmp")))

# F-16: security headers on pages
r = c.get("/login", headers={"host": "localhost"})
check("F-16 security headers", r.headers.get("x-frame-options") == "DENY" and r.headers.get("x-content-type-options") == "nosniff"
      and "frame-ancestors 'none'" in r.headers.get("content-security-policy", "") and r.headers.get("referrer-policy") == "no-referrer")

# F-06: raw requests to a real server: "/fonts/../index.html" and friends never serve a page without a login
import uvicorn
port = (lambda so: (so.bind(("127.0.0.1", 0)), so.getsockname()[1], so.close())[1])(socket.socket())
server = uvicorn.Server(uvicorn.Config(s.app, host="127.0.0.1", port=port, log_level="error", proxy_headers=False))
threading.Thread(target=server.run, daemon=True).start()
for _ in range(50):
    if server.started:
        break
    time.sleep(0.1)
def raw(path, extra=b""):
    so = socket.create_connection(("127.0.0.1", port)); so.sendall(b"GET " + path + b" HTTP/1.1\r\nHost: localhost\r\n" + extra + b"Connection: close\r\n\r\n")
    so.settimeout(5)
    try:
        d = so.recv(200)
    except ConnectionError:   # the server refused and closed: not served
        d = b"connection closed"
    so.close(); return d.split(b"\r\n")[0].decode()
for p in [b"/fonts/../index.html", b"/fonts/%2e%2e/index.html", b"/fonts/..%2findex.html", b"/fonts/../history.html", b"/fonts/..\\index.html",
          b"//index.html", b"/./index.html"]:
    line = raw(p)
    check(f"F-06 GET {p.decode()} without login -> not 200 ({line})", " 200 " not in line)
line = raw(b"/api/worker/../../index.html", b"X-Worker-Token: " + TOKEN.encode() + b"\r\nHost2: x\r\n")
check(f"F-06 worker token + ../ never serves a page ({line})", " 200 " not in line)
check("F-06 fonts still public", " 200 " in raw(b"/style.css"))
server.should_exit = True
time.sleep(0.5)
print("ALL PASS" if ok else "SOME FAILED"); sys.exit(0 if ok else 1)
