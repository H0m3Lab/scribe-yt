"""0.3.0 transcription quality tests: faithfulness, flags, the Careful check pass, the text layout other apps read,
extra files. Run: python tests/test_quality.py (needs requests)."""
import json, os, re, sys, tempfile, time
from pathlib import Path
tmp = Path(tempfile.mkdtemp())
os.environ.update(SCRIBE_YT_URL="https://scribe.example.org", SCRIBE_YT_WORKER_TOKEN="secret-token",
                  SCRIBE_YT_ROOT=str(tmp), SCRIBE_YT_SAVE_DIR=str(tmp / "Scribe-YT"))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "worker"))
import worker as w
import transcript as t
import quality as q
ok = True
def check(name, cond):
    global ok; ok &= bool(cond); print(("PASS" if cond else "FAIL"), name)

def seg(start, words, logprob=-0.2, nospeech=0.01, ratio=1.5):
    """A segment as transcribe.py streams it; words = [(word, probability)], 0.4 s each."""
    ws, x = [], start
    for word, p in words:
        ws.append([round(x, 2), round(x + 0.4, 2), word, p]); x += 0.45
    return {"start": start, "end": ws[-1][1], "text": "".join(a[2] for a in ws).strip(), "logprob": logprob,
            "nospeech": nospeech, "ratio": ratio, "words": ws}

def W(text, p=0.9):
    return [(" " + x, p) for x in text.split()]

# --- faithfulness: the text is the recognized words, nothing added, removed or changed ---
segs = [seg(0, W("In Hebrews 2, verse 17, it says,")), seg(4, W("For this reason Jesus had to")),
        seg(8, [(" which", 0.9), (" which", 0.15), (" is", 0.1), (" the", 0.9)]), seg(12, W("Amen.")), seg(13, W("Amen."))]
check_segs = [seg(0, W("In Hebrews chapter 2 verse 17 it says")), seg(4, W("For this reason, Jesus had to")),
              seg(8, W("which is the")), seg(12, W("Amen.")), seg(13, W("Amen."))]
pieces, checks = q.build(segs, check_segs)
body = " ".join(q.strip_marks(x) for _, x in pieces)
check("body is the recognized words exactly (marks removed)", body == " ".join(s["text"] for s in segs))
doc = t.render({"title": "T", "profile": "Careful (checked against large-v3)", "source": "speech-to-text (large-v3-turbo)"},
               pieces, q.check_lines(checks, t.clock, True), dedup=False)
words_in = re.findall(r"[\w']+", " ".join(q.strip_marks(x) for x in re.findall(r"^\[\d+:\d\d:\d\d\] (.*)$", doc, re.M)))
check("rendered file keeps every word in order", words_in == re.findall(r"[\w']+", " ".join(s["text"] for s in segs)))
check("a congregation's second 'Amen.' is kept (speech-to-text)", doc.count("Amen.") == 2)
check("creator captions still drop the repeated rolling line", t.paragraphs([(0, "Amen."), (2, "Amen.")]) == [(0, "Amen.")])
check("a repeated word the speaker said ('which which') is kept", "which which" in q.strip_marks(doc))

# --- the check pass: disagreements are shown, never swapped in ---
c1 = next((c for c in checks if "disagree" in c["reasons"] and "Hebrews" in c["words"] + (c.get("alt") or "")), None)
check("disagreement found where the check model heard 'chapter'", c1 is not None and "chapter" in (c1.get("alt") or ""))
check("the main words stay in the text, the alternative only in the check line", "chapter" not in body and "chapter" in doc.split("\n\n[")[0])
check("check line labels the alternative unverified", "second model heard (unverified)" in doc)
check("punctuation, case and 'um' are not disagreements", not any("reason" in (c.get("alt") or "") for c in checks))
check("digits vs words are not disagreements", q.normalize("40") == ["forty"] and q.normalize("1984") == ["nineteen", "eighty", "four"])
check("every check has a [?] in the text", doc.count(" [?]") == len(checks))

# --- flags from the model's own scores ---
low = q.build([seg(0, [(" a", 0.9), (" b", 0.1), (" c", 0.9)])])[1]
check("one unsure word alone is not flagged", low == [])
low2 = q.build([seg(0, [(" a", 0.9), (" b", 0.1), (" c", 0.15), (" d", 0.9)])])[1]
check("two unsure words in a row are flagged 'low'", len(low2) == 1 and low2[0]["reasons"] == ["low"] and low2[0]["words"] == "b c")
rep = q.build([seg(0, W("go go go go go go"), ratio=3.1)])[1]
check("repeating piece flagged 'repeat'", rep and "repeat" in rep[0]["reasons"])
sil = q.build([seg(0, W("thank you"), nospeech=0.8, logprob=-1.2)])[1]
check("text where the model hears no speech flagged 'silence'", sil and "silence" in sil[0]["reasons"])
g = seg(0, W("and then")); g["words"][1][0] += 3.0; g["words"][1][1] += 3.0
gap = q.build([g])[1]
check("a 3 s pause inside a piece flagged 'gap'", gap and "gap" in gap[0]["reasons"])
check("clean speech gives no checks", q.build([seg(0, W("A clear sentence."))])[1] == [])
m = q.merge([{"a": 1, "b": 2, "reasons": {"low"}}, {"a": 3, "b": 3, "reasons": {"gap"}}, {"a": 9, "b": 9, "reasons": {"low"}}])
check("touching flags merge into one check", len(m) == 2 and m[0]["b"] == 3 and m[0]["reasons"] == {"low", "gap"})
check("[Music] style text is left as it is", "[Music]" in q.build([seg(0, [(" [Music]", 0.9)])])[0][0][1])
check("captions get no checks and keep their text", q.build([{"start": 1.0, "text": "Hi."}], captions=True) == ([(1.0, "Hi.")], []))

# small-word differences and stutters are not checks; a different content word always is
dis = lambda a, b: [c for c in q.build([seg(0, W(a))], [seg(0, W(b))])[1] if "disagree" in c["reasons"]]
check("an extra 'and' / 'you know' in the check pass is not a check", dis("we went home", "and we went home you know") == [])
check("'which' vs 'this' (small words both) is not a check", dis("which is good", "this is good") == [])
check("a stutter ('the the') is not a check", dis("into the house", "into the the house") == [])
check("'fill' vs 'fulfill' is a check", [c["alt"] for c in dis("came to fill it", "came to fulfill it")] == ["fulfill"])
check("an extra content word is shown with the word before it", [c["alt"] for c in dis("open Ephesians 5", "open Ephesians chapter 5")] == ["Ephesians chapter"])
mg = dis("he said lying idols here", "he said lighting idle here")
check("neighbouring differences become one check showing what the check pass heard there", len(mg) == 1 and mg[0]["alt"] == "lighting idle")

check("'he' heard as 'they' is a check (meaning)", [c["alt"] for c in dis("then he went", "then they went")] == ["they"])
check("'dogfight' vs 'dog fight' (same letters) is not a check", dis("a dogfight here", "a dog fight here") == [])
# robustness: odd word times never break the comparison
odd = [seg(i * 5.0, W("alpha beta gamma delta")) for i in range(40)]
odd2 = [dict(s, words=[list(w) for w in s["words"]]) for s in odd]
odd2[13]["words"][0][0] -= 4.0; odd2[13]["words"][0][1] -= 4.0   # one word timed back across a window cut
check("a word timed out of order does not flood the checks", len([c for c in q.build(odd, odd2)[1] if "disagree" in c["reasons"]]) <= 2)
ov = [seg(i * 0.5, W("same")) for i in range(400)]   # overlapping pieces: no pauses at all
check("speech with no pauses still compares (no window cut crash)", isinstance(q.build(ov, ov)[1], list))
bad = [dict(seg(0, W("one two three")), words=[[None, None, " one", 0.9]])]
check("a word list that doesn't spell the text: the text wins", q.build(bad)[0] == [(0, "one two three")])
check("recognized '<' and '&amp;' stay as heard (no decoding)", "x < y &amp; z" in t.render({"title": "T"}, [(0, "x < y &amp; z")], dedup=False))
check("creator captions still lose their tags", t.paragraphs([(0, "<i>Hi</i> &amp; bye")]) == [(0, "Hi & bye")])
import random as _r
_r.seed(7)
okf = True
for _ in range(200):
    segs_r = [seg(i * 3.0, [(" " + _r.choice(["a", "word", "Lord", "40", "it's", "[Music]", "&amp;"]), _r.random()) for _ in range(_r.randint(1, 6))],
                  nospeech=_r.random(), logprob=-_r.random() * 2, ratio=_r.choice([1.5, 3.0])) for i in range(_r.randint(1, 8))]
    for s_ in segs_r:
        if _r.random() < 0.2:
            s_.pop("words")
    other_r = [dict(s_, words=[[a, b, _r.choice([c, " other"]), p] for a, b, c, p in s_.get("words", [])]) for s_ in segs_r]
    for s_ in other_r:
        s_["text"] = "".join(w[2] for w in s_["words"]).strip()
    pcs, _ = q.build(segs_r, other_r if _r.random() < 0.5 else None)
    okf &= " ".join(q.strip_marks(x) for _, x in pcs) == " ".join(s_["text"] for s_ in segs_r)
check("faithfulness holds over 200 random cases (body without marks = recognized text)", okf)

# a three-hour service aligns quickly (difflib, not a full table)
import random
random.seed(1)
vocab = "the lord is my shepherd i shall not want he makes me lie down in green pastures".split()
big = [seg(i * 5.0, W(" ".join(random.choice(vocab) for _ in range(10)))) for i in range(2000)]
big2 = [dict(s, words=[[a, b, ("x" if random.random() < 0.03 else c), p] for a, b, c, p in s["words"]]) for s in big]
for s_ in big2:
    s_["text"] = "".join(w[2] for w in s_["words"]).strip()   # a model's text always matches its words
t0 = time.time(); _, bc = q.build(big, big2); took = time.time() - t0
check(f"20,000 words compared in under 5 s ({took:.1f} s)", took < 5 and bc)
# a word near a window cut is never reported just because the two models timed it slightly differently
shift = [dict(s, words=[[a + 0.3, b + 0.3, c, p] for a, b, c, p in s["words"]]) for s in big]
check("same words, timed 0.3 s apart: no disagreements", not [c for c in q.build(big, shift)[1] if "disagree" in c["reasons"]])

# --- the text layout other apps read (README "Transcript file format"; a reader's own regexes) ---
STAMP = re.compile(r"^\[(\d{1,2}):(\d{2}):(\d{2})\]\s?")
HEADER_LINE = re.compile(r"^([A-Z][A-Za-z ]{0,30}):\s?(.*)$")
lines = doc.split("\n")
first_body = next(i for i, ln in enumerate(lines) if STAMP.match(ln))
head = [ln for ln in lines[1:first_body] if ln.strip()]
check("every header line is 'Label: value' with a letters-only label", head and all(HEADER_LINE.match(ln) for ln in head))
check("header says the format and the profile", "Format: scribe-yt-text/2" in doc and "Profile: Careful (checked against large-v3)" in doc)
blocks = [b for b in "\n".join(lines[first_body:]).split("\n\n") if b.strip()]
check("every body paragraph starts with [h:mm:ss] (no end time, no [check N])", blocks and all(STAMP.match(b) for b in blocks)
      and not re.search(r"\[\d+:\d\d:\d\d-", doc) and "[check" not in doc)
check("check lines stay one line each", all("\n" not in ln for ln in q.check_lines([{"n": 1, "start": 5, "end": 6, "words": 'a\n"b"', "reasons": ["low"], "alt": None}], t.clock, None)))
check("no checks -> 'Check: none'", q.check_lines([], t.clock, None) == ["Check: none"])
many = [{"n": i, "start": i, "end": i, "words": "x", "reasons": ["low"], "alt": None} for i in range(1, 131)]
cl = q.check_lines(many, t.clock, None)
check("at most 100 check lines, the rest counted", len(cl) == 101 and "30 more" in cl[-1])

# --- worker: Careful pass, skip path, section clock ---
sent = {}
def fake_api(method, path, **kw):
    if path.endswith("/input"):
        return type("R", (), {"__enter__": lambda self: self, "__exit__": lambda self, *a: None,
                              "raise_for_status": lambda self: None, "iter_content": lambda self, n: [b"x"]})()
    sent.setdefault(path, kw)
w.api = fake_api
w.progress = lambda *a, **k: True
w.pick_device = lambda job: "cuda"
reports = []
w.report_saved = lambda job, dest, language, dev, note="": reports.append((dest, note))
main = [seg(1.0, W("In Hebrews 2, verse 17, it says,")), seg(5.0, W("God is good."))]
other = [seg(1.0, W("In Hebrews chapter 2 verse 17 it says")), seg(5.0, W("God is good."))]
w.speech_to_text = lambda job, d, device: ([dict(s) for s in main], "en", "gpu")
passes = []
def fake_run_pass(job, d, device, model, revision, tag, stage, check=False):
    passes.append((model, check))
    return [dict(s) for s in other], "en", "gpu", None
w.run_pass = fake_run_pass
w.gpu_free_mb = lambda: 9000
job = {"id": "a1a1a1a1a1a1", "video_id": "dQw4w9WgXcQ", "kind": "audio", "attempt": 1, "title": "Careful talk",
       "duration": 3600, "start": 600, "end": 700, "profile": "careful", "extras": True}
w.run_job(dict(job))
dest, note = reports[-1]
txt = dest.read_text(encoding="utf-8")
check("Careful runs the large-v3 check pass without CPU fallback", passes == [("large-v3", True)])
check("Careful file: profile, check line, [?] mark", "Profile: Careful (checked against large-v3)" in txt and "second model heard" in txt and " [?]" in txt)
check("section times: paragraphs and checks on the video's clock", "[0:10:01] In Hebrews" in txt and "[0:10:01] \"" in txt)
js = json.loads(dest.with_suffix(".json").read_text(encoding="utf-8"))
check("extras: .json/.srt/.vtt with the transcript's name", all(dest.with_suffix(e).exists() for e in (".json", ".srt", ".vtt")))
check("json: schema, both models, section, words on the video clock", js["schema"] == "scribe-yt/1" and len(js["models"]) == 2
      and js["section"] == {"start": 600, "end": 700} and js["segments"][0]["words"][0][0] >= 601.0)
check("json: alternative kept apart from the text", all("chapter" not in s["text"] for s in js["segments"])
      and any("chapter" in (c.get("alternative") or "") for c in js["checks"]))
check("json says scores are not measured accuracy", "not a measured accuracy" in js["note"])
check("subtitles have no [?] marks", "[?]" not in dest.with_suffix(".srt").read_text(encoding="utf-8")
      and dest.with_suffix(".vtt").read_text(encoding="utf-8").startswith("WEBVTT"))
check("check pass ran: nothing noted", note == "")

# the same video again with the check pass skipped (a retry after a lost report): the saved file is reused
w.gpu_free_mb = lambda: 1000
passes.clear(); reports.clear()
w.run_job(dict(job))
dest2, note2 = reports[-1]
check("busy graphics card: check pass skipped, no waiting", passes == [] and "graphics card was busy" in note2)
check("retry with the check pass skipped reuses the saved file", dest2 == dest)
# a fresh Careful job when the check pass is skipped writes that into the file
w.SAVE_DIR.joinpath(dest.name).rename(tmp / ("old " + dest.name))   # out of the save folder
reports.clear()
w.run_job(dict(job, extras=False))
d3, n3 = reports[-1]
t3 = d3.read_text(encoding="utf-8")
check("skipped check pass is in the header, never looks verified", "Profile: Careful (check pass skipped: the graphics card was busy)" in t3
      and "Check: not run" in t3)
w.gpu_free_mb = lambda: 9000
reports.clear()
w.run_job(dict(job, extras=False))
d4 = reports[-1][0]
check("F-06 Run again with the check pass working writes a new checked file (never keeps 'not run')",
      d4 != d3 and "Profile: Careful (checked against large-v3)" in d4.read_text(encoding="utf-8"))
w.gpu_free_mb = lambda: 1000
w.gpu_free_mb = lambda: 9000
def oom_pass(job, d, device, model, revision, tag, stage, check=False):
    return [], "", "", "graphics card memory"
w.run_pass = oom_pass
check("out of memory in the check pass -> skipped, transcript still saved",
      w.check_pass(job, tmp, "gpu") == (None, "the graphics card ran out of memory"))
def broken_pass(job, d, device, model, revision, tag, stage, check=False):
    raise RuntimeError("download failed")
w.run_pass = broken_pass
check("a failing check pass (download) -> skipped, not failed", w.check_pass(job, tmp, "gpu")[0] is None)
check("pass 1 on the processor -> no check pass", w.check_pass(job, tmp, "cpu")[1].startswith("the graphics card was busy"))
def oserror_pass(job, d, device, model, revision, tag, stage, check=False):
    raise OSError("disk full")
w.run_pass = oserror_pass
check("any error in the check pass (disk full) -> skipped, not failed", w.check_pass(job, tmp, "gpu") == (None, "the check pass failed (disk full)"))
w.run_pass = lambda *a, **k: ([], "en", "gpu", None)
check("check model hears no speech -> skipped (never 'checked' with nothing)", w.check_pass(job, tmp, "gpu") == (None, "the check model heard no speech"))
def lost_pass(*a, **k):
    raise w.Lost("the server gave this video to someone else")
w.run_pass = lost_pass
try:
    w.check_pass(job, tmp, "gpu"); lost_ok = False
except w.Lost:
    lost_ok = True
check("a lost lease in the check pass still stops the job", lost_ok)
# a check pass with garbage output: the video is still saved, marked as not checked
w.run_pass = lambda *a, **k: ([{"start": "soon", "words": "nope"}], "en", "gpu", None)
fails = []
w.api = lambda method, path, **kw: (fake_api(method, path, **kw), fails.append(path) if path.endswith("/fail") else None)[0]
reports.clear()
for f_ in list(w.SAVE_DIR.glob("*0.10.00-0.11.40*")):
    f_.rename(tmp / ("x" + f_.name))
w.run_job(dict(job, extras=False))
check("garbage from the check pass -> transcript saved, 'comparing the two passes failed', no failure",
      reports and not fails and "comparing the two passes failed" in reports[-1][0].read_text(encoding="utf-8"))
w.api = fake_api

# Standard vs Careful are different files; old servers send no profile
check("a Standard transcript never reuses a Careful file", w.same_key("T\n\nProfile: Standard\n\n[0:00:01] Hi.") != w.same_key("T\n\nProfile: Careful (x)\n\n[0:00:01] Hi."))
check("check marks and lines don't break reuse", w.same_key("T\n\nProfile: Careful (a)\nCheck: 1. x\n\n[0:00:01] Hi [?] there.")
      == w.same_key("T\n\nProfile: Careful (b)\nCheck: none\n\n[0:00:01] Hi there."))
j0 = {"profile": "weird", "extras": "yes"}; w.job_options(j0)
check("unknown profile/extras from the server -> Standard, no extras", j0 == {"profile": "standard", "extras": False})
check("worker sends protocol 3", w.H["X-Worker-Protocol"] == "3")

# extras naming: a number only when the transcript and all its extras are free
w.SAVE_DIR.joinpath("Name [dQw4w9WgXcQ].json").write_text("{}", encoding="utf-8")
p = w.place("Name [dQw4w9WgXcQ].txt", "x\n", w.EXTRA_EXTS)
check("an existing .json makes the new transcript and extras take (2) together", p.name == "Name [dQw4w9WgXcQ] (2).txt")
w.put_extra(p.with_suffix(".json"), "new")
w.put_extra(p.with_suffix(".json"), "newer")
check("an extra file is never overwritten", p.with_suffix(".json").read_text(encoding="utf-8") == "new")

# the setup script stops the task before replacing serve-worker.cmd (0.2.1 deploy gotcha)
ps = (Path(__file__).resolve().parent.parent / "deploy" / "setup-env.ps1").read_text(encoding="utf-8")
check("setup-env stops the task before copying the worker files", ps.index("Stop-ScheduledTask") < ps.index("serve-worker.cmd') \"$root"))

# --- 0.3.0 audit (Gemini) regressions ---
# F-03 saved files are not left hidden on Windows
if os.name == "nt":
    import ctypes
    hp = w.place("Visible [dQw4w9WgXcQ].txt", "x\n")
    check("F-03 a saved transcript is not hidden", not (ctypes.windll.kernel32.GetFileAttributesW(str(hp)) & 2))
    w.put_extra(hp.with_suffix(".json"), "{}")
    check("F-03 a saved extra file is not hidden", not (ctypes.windll.kernel32.GetFileAttributesW(str(hp.with_suffix(".json"))) & 2))
# F-02 repetitive speech in one window stays fast; overlapping word times still get cut
rep_words = [seg(i * 0.3, W("amen amen amen")) for i in range(1300)]   # ~3900 words, no pauses
rep2 = [dict(s_, words=[list(x) for x in s_["words"]]) for s_ in rep_words]
rep2[5]["words"][0][2] = " hallelujah"; rep2[5]["text"] = "".join(x[2] for x in rep2[5]["words"]).strip()
t0 = time.time(); q.build(rep_words, rep2); took = time.time() - t0
check(f"F-02 3,900 repeated words without pauses compare in under 3 s ({took:.1f} s)", took < 3)
over = [{"start": i * 1.0, "end": i * 1.0 + 3, "text": "x", "words": [[i * 1.0, i * 1.0 + 3.0, " x", 0.9]]} for i in range(900)]
check("F-02 overlapping word times still get window cuts", len(q.window_cuts(q.tokens(over))) >= 2)
# F-04 subtitles: no fake cues or style blocks, no NaN in the json
ev = {"start": 1.0, "end": 3.0, "text": "Hello\n\nSTYLE\n::cue { color: red; }\n\n00:00:04.000 --> 00:00:09.000\nFORGED \u202e\x00"}
ex = w.make_extras(dict(job, kind="audio", profile="standard"), {"source": "x"}, [ev], None, [], None, "en", 1.0)
vtt_body = ex[".vtt"].split("\n\n", 1)[1]
check("F-04 .vtt: one cue, no STYLE block, no second arrow", vtt_body.count("-->") == 1 and "\nSTYLE" not in ex[".vtt"])
check("F-04 .srt: no control or direction characters", "\x00" not in ex[".srt"] and "\u202e" not in ex[".srt"] and ex[".srt"].count("-->") == 1)
jl = tmp / "nan.jsonl"
jl.write_text('{"start": NaN, "end": 1, "text": "a"}\n{"start": 1, "end": 2, "text": " b", "words": [[1, 2, " b", NaN]]}\n', encoding="utf-8")
rs = w.read_segments(jl)
check("F-04 non-finite times dropped, a NaN score drops the word times (text kept)", len(rs) == 1 and rs[0]["text"] == " b" and "words" not in rs[0])
# F-05 titles can't pose as body or header; '|' can't split a check line; error text kept as written
doc5 = t.render({"title": "[0:00:00] Opening Lecture", "profile": "Standard", "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"},
                [(5.0, "Hi.")], ["Check: none"], dedup=False)
STAMP_RE = re.compile(r"^\[(\d{1,2}):(\d{2}):(\d{2})\]\s?")
check("F-05 a title like '[0:00:00] ...' is not read as the first paragraph", not STAMP_RE.match(doc5.split("\n")[0]) and doc5.startswith("(0:00:00) Opening"))
check("F-05 title 'Profile: Standard' does not decide reuse", w.same_key("Profile: Standard\n\nTranscript: creator captions\n\n[0:00:05] Hi.")
      == w.same_key("Other\n\nTranscript: creator captions\n\n[0:00:05] Hi.").replace("Other", "Profile: Standard"))
check("F-05 '<' and '&' in a title stay", t.render({"title": "C++ vector<int> & <map> guide"}, [(0, "x")]).startswith("C++ vector<int> & <map> guide"))
cl5 = q.check_lines([{"n": 1, "start": 1, "end": 2, "words": "a | b", "reasons": ["disagree"], "alt": "c | d"}], t.clock, True)[0]
check("F-05 '|' inside quoted words can't add a field", cl5.count(" | ") == 1)
# F-06 a checked Careful run never reuses a skipped one; a whole video never reuses a section file
k_checked = w.same_key("T\n\nProfile: Careful (checked against large-v3)\n\n[0:00:01] Hi.")
k_skipped = w.same_key("T\n\nProfile: Careful (check pass skipped: busy)\n\n[0:00:01] Hi.")
check("F-06 checked vs skipped Careful files are different", k_checked != k_skipped)
check("F-06 skipped for two different reasons still reuse", k_skipped == w.same_key("T\n\nProfile: Careful (check pass skipped: no speech)\n\n[0:00:01] Hi."))
check("F-06 a section file is never reused for the whole video", w.same_key("T\n\nSection: 0:00:00 - 0:10:00\nProfile: Standard\n\n[0:00:01] Hi.")
      != w.same_key("T\n\nProfile: Standard\n\n[0:00:01] Hi."))
# F-08 the worker writes its own YouTube link; caption input capped at 20 MB
check("F-08 caption input cap", w.MAX_CAPTION_BYTES == 20 << 20)
reports.clear(); w.run_pass = fake_run_pass
w.run_job({"id": "b2b2b2b2b2b2", "video_id": "dQw4w9WgXcQ", "kind": "audio", "attempt": 1, "title": "Link test",
           "duration": 3600, "url": "https://evil.example/phish"})
lt = reports[-1][0].read_text(encoding="utf-8")
check("F-08 Link line is the rebuilt YouTube address", "Link: https://www.youtube.com/watch?v=dQw4w9WgXcQ" in lt and "evil" not in lt)
# F-09 huge numbers don't crash the comparison
check("F-09 a 5,000-digit number compares", q.normalize("9" * 5000) == ["9" * 5000])
# F-12 caption jobs list no speech model
exc = json.loads(w.make_extras(dict(job, kind="captions", profile="standard"), {"source": "creator captions"},
                               [{"start": 1.0, "text": "Hi."}], None, [], None, "en", 1.0)[".json"])
check("F-12 captions .json lists no speech-to-text model", exc["models"] == [])
# F-01 the elevated installer runs Python isolated
ps1 = (Path(__file__).resolve().parent.parent / "deploy" / "setup-env.ps1").read_text(encoding="utf-8")
check("F-01 installer: every python call isolated, pip --isolated, PYTHON*/PIP_* cleared",
      "-I -m venv" in ps1 and "-I -m pip --isolated" in ps1 and "& $py -I -c" in ps1 and "PIP_*" in ps1
      and not re.search(r"python\.exe' -m|\$py -m|\$py -c", ps1))
print("ALL PASS" if ok else "SOME FAILED"); sys.exit(0 if ok else 1)
