"""Score benchmark outputs against human captions. score.py <bench dir with out/ and clip folders>
Prints one table plus the second-pass analysis; writes results.json."""
import html
import json
import re
import sys
from pathlib import Path

ROOT = Path(sys.argv[1])
# Clip -> the part of the video (seconds) it was cut from; only captions inside it are compared.
WINDOW = {"ted": (0, 700), "ted_snr10": (0, 700), "ted_snr5": (0, 700), "romans": (0, 600), "sproul": (0, 1200)}
FILLERS = {"um", "uh", "ah", "er", "hmm", "mm", "mhm", "uhm", "oh"}
BOOKS = set("""genesis exodus leviticus numbers deuteronomy joshua judges ruth samuel kings chronicles ezra nehemiah esther job
psalm psalms proverbs ecclesiastes song isaiah jeremiah lamentations ezekiel daniel hosea joel amos obadiah jonah micah nahum
habakkuk zephaniah haggai zechariah malachi matthew mark luke john acts romans corinthians galatians ephesians philippians
colossians thessalonians timothy titus philemon hebrews james peter jude revelation""".split())
ONES = "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split()
TENS = "_ _ twenty thirty forty fifty sixty seventy eighty ninety".split()


def num(n: int) -> str:
    if n < 20:
        return ONES[n]
    if n < 100:
        return TENS[n // 10] + ("" if n % 10 == 0 else " " + ONES[n % 10])
    if n < 1000:
        return ONES[n // 100] + " hundred" + ("" if n % 100 == 0 else " " + num(n % 100))
    if 1100 <= n < 2100 and n % 100:   # years: 1984 -> nineteen eighty four
        return num(n // 100) + " " + num(n % 100)
    if n < 10000:
        return num(n // 1000) + " thousand" + ("" if n % 1000 == 0 else " " + num(n % 1000))
    return str(n)


# Text -> comparable words: no speaker labels, sound notes or punctuation, numbers spelled out, fillers dropped. Applied
# to captions and transcripts alike, so only real differences count.
def words(text: str, keep_case: bool = False) -> list[str]:
    text = html.unescape(text).replace("\xa0", " ")
    text = re.sub(r"\b[A-Z][A-Z.\- ]{1,30}:(?!\d)", " ", text)   # speaker labels like "SPROUL:"
    text = re.sub(r"\[[^\]]*\]|\([^)]*\)|>>|♪", " ", text)
    text = text.replace("%", " percent").replace("&", " and ").replace("—", " ").replace("–", " ")
    text = re.sub(r"(\d),(\d)", r"\1\2", text)
    text = re.sub(r"\d+", lambda m: " " + num(int(m.group())) + " ", text)
    text = re.sub(r"[-/:]", " ", text)
    out = []
    for w in text.split():
        w2 = re.sub(r"[^\w']", "", w).replace("'", "").replace("’", "")
        if not w2 or w2.lower() in FILLERS:
            continue
        out.append(w2 if keep_case else w2.lower())
    return out


# Caption lines with their start time, from lo up to (not including) hi.
def vtt(path: Path, lo: float, hi: float) -> list[tuple[float, str]]:
    cues, t = [], None
    for line in path.read_text(encoding="utf-8").splitlines():
        m = re.match(r"(\d+):(\d\d):(\d\d)\.(\d+) -->", line) or re.match(r"(\d\d):(\d\d)\.(\d+) -->", line)
        if "-->" in line and m:
            g = m.groups()
            t = int(g[0]) * 3600 + int(g[1]) * 60 + float(g[2] + "." + g[3]) if len(g) == 4 else int(g[0]) * 60 + float(g[1] + "." + g[2])
        elif line.strip() and t is not None and not line.startswith(("WEBVTT", "Kind:", "Language:", "NOTE")):
            if lo <= t < hi:
                cues.append((t, re.sub(r"<[^>]+>", "", line)))
    return cues


def align(ref: list[str], hyp: list[str]):
    """Levenshtein word alignment -> list of (op, ref index | None, hyp index | None)."""
    n, m = len(ref), len(hyp)
    prev = list(range(m + 1))
    back = [bytearray(m + 1) for _ in range(n + 1)]
    for j in range(1, m + 1):
        back[0][j] = 2
    for i in range(1, n + 1):
        cur = [i] + [0] * m
        bi = back[i]
        bi[0] = 1
        r = ref[i - 1]
        for j in range(1, m + 1):
            s = prev[j - 1] + (r != hyp[j - 1])
            d = prev[j] + 1
            a = cur[j - 1] + 1
            if s <= d and s <= a:
                cur[j], bi[j] = s, 0
            elif d <= a:
                cur[j], bi[j] = d, 1
            else:
                cur[j], bi[j] = a, 2
        prev = cur
    ops, i, j = [], n, m
    while i or j:
        b = back[i][j]
        if b == 0:
            ops.append(("ok" if ref[i - 1] == hyp[j - 1] else "sub", i - 1, j - 1)); i -= 1; j -= 1
        elif b == 1:
            ops.append(("del", i - 1, None)); i -= 1
        else:
            ops.append(("ins", None, j - 1)); j -= 1
    return ops[::-1]


# How often at least min_len words in a row were inserted (made-up text) or deleted (a skipped passage).
def runs(ops, kind: str, min_len: int = 4) -> int:
    count = n = 0
    for op, *_ in ops + [("end", None, None)]:
        if op == kind:
            n += 1
        else:
            count += n >= min_len
            n = 0
    return count


def hyp_words(run: dict):
    """(word, start time, probability or None, segment) per normalized hypothesis word."""
    out = []
    for s in run["segments"]:
        if s.get("words"):
            for st, _, w, p in s["words"]:
                for x in words(w):
                    out.append((x, st, p, s))
        else:
            for x in words(s["text"]):
                out.append((x, s["start"], None, s))
    return out


# --- Score every finished run: word error rate, names, Bible books, word times, confidence
results, rows = {}, []
for f in sorted((ROOT / "out").glob("*.json")):
    clip, cfg = f.stem.split("__")
    run = json.loads(f.read_text(encoding="utf-8"))
    hw = hyp_words(run)
    r = {"clip": clip, "cfg": cfg, "rtf": round(run["duration"] / max(run["wall_s"], 0.1), 1), "wall": run["wall_s"],
         "gpu": run["gpu_peak_mb"] - run["gpu_base_mb"], "segs": len(run["segments"]), "nhyp": len(hw),
         "lowconf_segs": sum(1 for s in run["segments"] if s["logprob"] < -0.8 or s["ratio"] > 2.4)}
    if clip in WINDOW:
        lo, hi = WINDOW[clip]
        cap = next((ROOT / clip).glob("*.vtt"))
        cues = vtt(cap, lo, hi)
        ref_c = [w for _, t in cues for w in words(t, keep_case=True)]
        ref = [w.lower() for w in ref_c]
        hyp = [w for w, *_ in hw]
        ops = align(ref, hyp)
        c = {k: sum(1 for o in ops if o[0] == k) for k in ("ok", "sub", "del", "ins")}
        r.update(wer=round(100 * (c["sub"] + c["del"] + c["ins"]) / len(ref), 2), sub=c["sub"], dele=c["del"], ins=c["ins"],
                 nref=len(ref), ins_runs=runs(ops, "ins"), del_runs=runs(ops, "del"))
        # proper names: capitalized reference words that are not the first word of a cue line and not "I"
        first = set()
        k = 0
        for _, t in cues:
            ws = words(t, keep_case=True)
            if ws:
                first.add(k)
            k += len(ws)
        names = [i for i, w in enumerate(ref_c) if w[:1].isupper() and i not in first and w not in ("I",) and not w.isupper()]
        hit = {o[1] for o in ops if o[0] == "ok"}
        r["names"] = f"{sum(1 for i in names if i in hit)}/{len(names)}"
        books = [i for i, w in enumerate(ref) if w in BOOKS and ref_c[i][:1].isupper()]
        r["books"] = f"{sum(1 for i in books if i in hit)}/{len(books)}"
        # word timing (only runs with word timestamps): hyp word start vs the caption cue it starts
        if any(s.get("words") for s in run["segments"]):
            starts, k = {}, 0
            for t, txt in cues:
                ws = words(txt)
                if ws:
                    starts[k] = t
                k += len(ws)
            diffs = sorted(abs(hw[o[2]][1] + (0 if clip != "sermon" else 0) - starts[o[1]]) for o in ops if o[0] == "ok" and o[1] in starts)
            if diffs:
                r["t_med"] = round(diffs[len(diffs) // 2], 2)
                r["t_p90"] = round(diffs[int(len(diffs) * 0.9)], 2)
            # confidence as an error finder: of the hypothesis words with probability < 0.5, how many are wrong,
            # and what share of all wrong hypothesis words does that catch
            wrong = {o[2] for o in ops if o[0] in ("sub", "ins")}
            low = {j for j, (_, _, p, _) in enumerate(hw) if p is not None and p < 0.5}
            r["low_prec"] = round(len(low & wrong) / max(len(low), 1), 2)
            r["low_recall"] = round(len(low & wrong) / max(len(wrong), 1), 2)
            r["low_share"] = round(len(low) / max(len(hw), 1), 3)
        r["_ops"] = ops
        r["_hyp"] = hyp
        r["_ref"] = ref
    results[f.stem] = r
    rows.append(r)

# model agreement as an error finder: words where turbo and large-v3 disagree, vs where they agree
agree = {}
for clip in WINDOW:
    a, b = results.get(f"{clip}__t_wav"), results.get(f"{clip}__l3_wav")
    if not (a and b and "_ops" in a):
        continue
    def ref_status(r):   # per reference word: True when that run got it right
        st = {}
        for op, i, _ in r["_ops"]:
            if i is not None:
                st[i] = op == "ok"
        return st
    sa, sb = ref_status(a), ref_status(b)
    both = sum(1 for i in sa if sa[i] and sb.get(i))
    dis = [i for i in sa if sa[i] != sb.get(i)]
    neither = sum(1 for i in sa if not sa[i] and not sb.get(i))
    agree[clip] = {"ref_words": len(sa), "both_right": both, "disagree": len(dis), "turbo_right_in_disagree": sum(1 for i in dis if sa[i]),
                   "both_wrong": neither}

# --- Print the tables and write results.json
cols = ["clip", "cfg", "wer", "sub", "dele", "ins", "ins_runs", "del_runs", "names", "books", "t_med", "t_p90", "low_prec",
        "low_recall", "low_share", "rtf", "wall", "gpu", "segs", "lowconf_segs"]
print("\t".join(cols))
for r in sorted(rows, key=lambda r: (r["clip"], r["cfg"])):
    print("\t".join(str(r.get(c, "")) for c in cols))
print("\nturbo vs large-v3 agreement (reference words):")
for clip, v in agree.items():
    print(clip, v)
json.dump({k: {kk: vv for kk, vv in v.items() if not kk.startswith("_")} for k, v in results.items()} | {"_agree": agree},
          open(ROOT / "results.json", "w"), indent=1)
