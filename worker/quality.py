"""Scribe-YT: places to check in a speech-to-text transcript. Pure Python, no other packages.

Faithfulness rule: nothing here changes, adds or removes a recognized word. The transcript text is built from the
words exactly as recognized; this module only decides where a "[?]" mark goes after a span and what the matching
"Check:" header line says. The second model's words are shown as an unverified alternative, never swapped in
(measured 2026-12-16: where the two models disagreed, the first one was right about 40% of the time).

A segment (as streamed by transcribe.py, times already on the video's clock) is a dict:
  {"start", "end", "text", "logprob", "nospeech", "ratio", "words": [[start, end, word, probability], ...]}
Creator-caption segments have only "start" and "text".

Flags (Whisper's own conventions, kept strict so a one-hour sermon gives a list a person can work through):
  repeat    compression ratio > 2.4: the piece repeats itself (a typical made-up loop)
  silence   no-speech probability > 0.5 and average log probability < -0.8: maybe noise or music, not speech
  low       two or more words in a row the model rates below 0.2
  gap       more than 2 s between two words inside one piece: words may be missing there
  disagree  (Careful) the large-v3 check pass heard something else

Called by worker.py: build() for the text and the checks, check_lines() for the header. Reads and writes no files.
The faithfulness rule is proven: tests/test_quality.py "faithfulness holds over 200 random cases".
"""
from __future__ import annotations

import html
import re
from bisect import bisect_left, bisect_right
from itertools import accumulate
from difflib import SequenceMatcher

# --- Limits for the flags and the comparison
REPEAT_RATIO = 2.4
SILENCE_NOSPEECH, SILENCE_LOGPROB = 0.5, -0.8
LOW_PROB, LOW_RUN = 0.2, 2
GAP_SECONDS = 2.0
WINDOW_SECONDS = 60.0   # the two passes are compared a minute at a time
WINDOW_WORDS = 400      # ...or every this many words, whichever comes first
MAX_WINDOW_PAIRS = 600 * 600   # a window bigger than this is skipped (difflib can be slow on long repeats)
MARK = "[?]"
MAX_CHECKS = 100   # lines in the text file; the rest are counted (all of them are in the optional .json)

REASONS = {"repeat": "repeats itself (possible made-up text)", "silence": "may be noise or music, not speech",
           "low": "the model is unsure of these words", "gap": "a pause inside speech: words may be missing",
           "disagree": "the check model heard something else"}

# --- Comparing words: "40", "forty" and "Forty," count as the same word
FILLERS = {"um", "uh", "ah", "er", "hmm", "mm", "mhm", "uhm"}
ONES = ("zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen "
        "seventeen eighteen nineteen").split()
TENS = "_ _ twenty thirty forty fifty sixty seventy eighty ninety".split()


# A number as spoken: 40 -> forty, 1984 -> nineteen eighty four. From 10,000 on it stays in digits.
def _num(n: int) -> str:
    if n < 20:
        return ONES[n]
    if n < 100:
        return TENS[n // 10] + ("" if n % 10 == 0 else " " + ONES[n % 10])
    if n < 1000:
        return ONES[n // 100] + " hundred" + ("" if n % 100 == 0 else " " + _num(n % 100))
    if 1100 <= n < 2100 and n % 100:
        return _num(n // 100) + " " + _num(n % 100)
    if n < 10000:
        return _num(n // 1000) + " thousand" + ("" if n % 1000 == 0 else " " + _num(n % 1000))
    return str(n)


def normalize(word: str) -> list[str]:
    """Comparison form of one recognized word (lower case, no punctuation, digits as words, no um/uh). Used only to
    compare the two passes, never for anything shown."""
    t = html.unescape(word).replace("%", " percent").replace("&", " and ")
    t = re.sub(r"(\d),(\d)", r"\1\2", t)
    t = re.sub(r"\d+", lambda m: " " + (_num(int(m.group())) if len(m.group()) <= 4 else m.group()) + " ", t)
    out = []
    for w in re.split(r"[\s\-/:—–]+", t):
        w = re.sub(r"[^\w']", "", w).replace("'", "").lower()
        if w and w not in FILLERS:
            out.append(w)
    return out


# --- Words of a segment
def words_of(seg: dict) -> list[list]:
    """[[start, end, word, probability]] of a segment; without word times (captions, old output) its text split on
    spaces, all at the segment's start."""
    ws = seg.get("words")
    if ws and words_match(seg):
        return [list(w) for w in ws if str(w[2]).strip()]
    t, e = float(seg.get("start") or 0), seg.get("end")
    return [[t, float(e) if e is not None else t, w, None] for w in str(seg.get("text") or "").split()]


def segment_text(seg: dict) -> str:
    """The text of a piece exactly as recognized: its words joined as the model wrote them (word strings carry their
    own leading space), or the piece's text when there are no word times."""
    ws = seg.get("words")
    if ws and words_match(seg):
        return "".join(str(w[2]) for w in ws).strip()
    return str(seg.get("text") or "").strip()


def words_match(seg: dict) -> bool:
    """The word list spells the piece's text (spaces aside). If a model ever gave words that don't, the text wins and
    the piece is treated as having no word times, so no word can be lost."""
    try:
        ws = seg.get("words") or []
        joined = "".join(str(w[2]) for w in ws)
        float(ws[0][0]) if ws else 0.0
        return "".join(joined.split()) == "".join(str(seg.get("text") or "").split())
    except (TypeError, ValueError, IndexError):
        return False


def tokens(segments: list[dict]) -> list[dict]:
    """Every recognized word once: {seg, start, end, word, p}. Leading spaces kept so joining gives the text back."""
    out = []
    for i, seg in enumerate(segments):
        for s, e, w, p in words_of(seg):
            out.append({"seg": i, "start": float(s), "end": float(e), "word": str(w), "p": p})
    return out


# --- Finding the places to check
# Span ends (a, b) are positions in the token list, both included.
def flag_spans(segments: list[dict], toks: list[dict]) -> list[dict]:
    """[{"a": first token, "b": last token, "reasons": {..}}] from the model's own scores."""
    spans = []
    first: dict[int, int] = {}
    last: dict[int, int] = {}
    for k, t in enumerate(toks):
        first.setdefault(t["seg"], k)
        last[t["seg"]] = k
    for i, seg in enumerate(segments):
        if i not in first:
            continue
        if (seg.get("ratio") or 0) > REPEAT_RATIO:
            spans.append({"a": first[i], "b": last[i], "reasons": {"repeat"}})
        logprob = seg.get("logprob")
        if (seg.get("nospeech") or 0) > SILENCE_NOSPEECH and logprob is not None and logprob < SILENCE_LOGPROB:
            spans.append({"a": first[i], "b": last[i], "reasons": {"silence"}})
    run: list[int] = []   # consecutive unsure words inside one piece
    for k, t in enumerate(toks):
        unsure = t["p"] is not None and t["p"] < LOW_PROB
        if unsure and run and run[-1] == k - 1 and toks[run[-1]]["seg"] == t["seg"]:
            run.append(k)
            continue
        if len(run) >= LOW_RUN:
            spans.append({"a": run[0], "b": run[-1], "reasons": {"low"}})
        run = [k] if unsure else []
    if len(run) >= LOW_RUN:
        spans.append({"a": run[0], "b": run[-1], "reasons": {"low"}})
    for k in range(1, len(toks)):
        a, b = toks[k - 1], toks[k]
        if a["seg"] == b["seg"] and a["p"] is not None and b["start"] - a["end"] > GAP_SECONDS:
            spans.append({"a": k - 1, "b": k, "reasons": {"gap"}})
    return spans


def disagreements(toks: list[dict], check_segments: list[dict]) -> list[dict]:
    """Spans where the check pass heard something else: [{"a", "b", "reasons": {"disagree"}, "alt": its words}].
    difflib (not a full edit-distance table) so a three-hour service stays fast and small."""
    mine, mine_owner = [], []
    for k, t in enumerate(toks):
        for n in normalize(t["word"]):
            mine.append(n)
            mine_owner.append(k)
    other_toks = tokens(check_segments)
    theirs, theirs_owner = [], []
    for k, t in enumerate(other_toks):
        for n in normalize(t["word"]):
            theirs.append(n)
            theirs_owner.append(k)
    # compare window by window (about a minute each, cut in a pause of the main pass): the time grows with the length,
    # not with its square, and very repetitive speech can't make it slow
    cuts = window_cuts(toks)
    def window(t: float) -> int:
        return bisect_right(cuts, t)
    # window numbers never go down (a word timed a little before the one in front of it stays in that window)
    mw = list(accumulate((window(toks[k]["start"]) for k in mine_owner), max))
    tw = list(accumulate((window(other_toks[k]["start"]) for k in theirs_owner), max))
    spans = []
    i0 = j0 = 0
    for win in range(len(cuts) + 1):
        i1 = i0
        while i1 < len(mine) and mw[i1] == win:
            i1 += 1
        j1 = j0
        while j1 < len(theirs) and tw[j1] == win:
            j1 += 1
        if (i1 - i0) * (j1 - j0) > MAX_WINDOW_PAIRS:   # a runaway window (looping text): not compared, stays fast
            i0, j0 = i1, j1
            continue
        sm = SequenceMatcher(None, mine[i0:i1], theirs[j0:j1], autojunk=False)
        for op, a1, a2, b1, b2 in sm.get_opcodes():
            if op == "equal":
                continue
            a1, a2, b1, b2 = a1 + i0, a2 + i0, b1 + j0, b2 + j0
            if minor(op, mine, a1, a2, theirs, b1, b2):
                continue
            if a2 > a1:
                a, b = mine_owner[a1], mine_owner[a2 - 1]
            elif mine_owner:   # the check pass has extra words here: mark the word before (or the first word)
                a = b = mine_owner[a1 - 1] if a1 > 0 else mine_owner[0]
            else:
                continue
            alt_idx = sorted(set(theirs_owner[b1:b2])) if b2 > b1 else []
            alt = "".join(other_toks[x]["word"] for x in alt_idx).strip() if alt_idx else ""
            if op == "insert":   # show the extra words with the word they follow: "Ephesians" vs "Ephesians chapter"
                alt = (toks[a]["word"].strip() + " " + alt).strip() if a1 > 0 else (alt + " " + toks[a]["word"].strip()).strip()
            spans.append({"a": a, "b": b, "reasons": {"disagree"}, "alt": alt or "(nothing)"})
        i0, j0 = i1, j1
    return spans


# small common words: a difference made only of these (one model heard "and" or "you know" the other didn't) is not
# worth a person's time; a different content word always is
MINOR = frozenset("""a an the and but or so then that this these those which who what to of in on at for from with as
is are was were be been it its it's i you we he she they me us him them my your our um uh oh well now just like know
mean yeah okay right there here""".split())
PRONOUNS = frozenset("i you we he she they me us him them my your our his her their".split())


def minor(op: str, mine: list[str], a1: int, a2: int, theirs: list[str], b1: int, b2: int) -> bool:
    """True when this difference is only small words, or a stutter (an extra copy of the word next to it)."""
    gone, extra = mine[a1:a2], theirs[b1:b2]
    if op == "replace" and {w for w in gone if w in PRONOUNS} != {w for w in extra if w in PRONOUNS}:
        return False   # "he" heard as "they" can change the meaning: always a check
    if all(w in MINOR for w in gone + extra):
        return True
    if gone and extra and "".join(gone) == "".join(extra):   # "dogfight" vs "dog fight": same letters
        return True
    if op in ("insert", "delete") and len(gone + extra) == 1:
        w = (gone + extra)[0]
        seq, i = (theirs, b1) if op == "insert" else (mine, a1)
        n = len(gone + extra)
        return (i > 0 and seq[i - 1] == w) or (i + n < len(seq) and seq[i + n] == w)
    return False


def window_cuts(toks: list[dict], every: float = WINDOW_SECONDS) -> list[float]:
    """Times to split the comparison at: near every 'every' seconds, in the longest pause between two words of the main
    pass (both models put no word inside a real pause, so no word lands on the wrong side)."""
    cuts: list[float] = []
    if not toks:
        return cuts
    target = toks[0]["start"] + every
    best, best_gap = None, float("-inf")
    since = 0
    for k in range(1, len(toks)):
        since += 1
        if since >= WINDOW_WORDS:   # many words without a usable pause: cut here anyway (keeps each window small)
            mid = (toks[k - 1]["end"] + toks[k]["start"]) / 2
            if not cuts or mid > cuts[-1]:
                cuts.append(mid)
                target = mid + every
            best, best_gap, since = None, float("-inf"), 0
            continue
        mid = (toks[k - 1]["end"] + toks[k]["start"]) / 2
        if mid < target - every / 4:
            continue
        gap = toks[k]["start"] - toks[k - 1]["end"]
        if gap > best_gap:
            best, best_gap = mid, gap
        if best is not None and (mid > target + every / 4 or (best_gap >= 0.8 and mid >= target)):
            if not cuts or best > cuts[-1]:
                cuts.append(best)
                target = best + every
            best, best_gap, since = None, float("-inf"), 0
    return cuts


def merge(spans: list[dict]) -> list[dict]:
    """Overlapping or touching spans become one check (a bad stretch is one place to look at, not ten)."""
    out: list[dict] = []
    for s in sorted(spans, key=lambda s: (s["a"], s["b"])):
        if out and s["a"] <= out[-1]["b"] + 1:
            o = out[-1]
            o["b"] = max(o["b"], s["b"])
            o["reasons"] |= s["reasons"]
            if s.get("alt") or o.get("alt"):   # a merged span with any disagreement: describe the whole stretch
                o["merged"] = True
                o["alt"] = o.get("alt") or s["alt"]
        else:
            out.append({"a": s["a"], "b": s["b"], "reasons": set(s["reasons"]), **({"alt": s["alt"]} if s.get("alt") else {})})
    return out


# --- Putting it together
def build(segments: list[dict], check_segments: list[dict] | None = None, captions: bool = False):
    """-> (pieces, checks). pieces = [(start, text with [?] marks)] one per segment, for transcript.render;
    checks = [{"n", "start", "end", "words", "reasons", "alt"}]. Creator captions get no checks (no scores)."""
    if captions:
        return [(float(s.get("start") or 0), str(s.get("text") or "")) for s in segments], []
    toks = tokens(segments)
    spans = flag_spans(segments, toks)
    if check_segments is not None:
        spans += disagreements(toks, check_segments)
    spans = merge(spans)
    other = tokens(check_segments) if check_segments is not None else []
    other_mid = sorted(((t["start"] + t["end"]) / 2, i) for i, t in enumerate(other))
    mids = [m for m, _ in other_mid]
    marks: dict[int, int] = {}   # last token of a span -> check number
    checks = []
    for n, s in enumerate(spans, 1):
        marks[s["b"]] = n
        if s.get("merged"):   # several differences in one place: say what the check pass heard over that stretch
            lo, hi = toks[s["a"]]["start"] - 0.15, toks[s["b"]]["end"] + 0.15
            idx = sorted(i for _, i in other_mid[bisect_left(mids, lo):bisect_right(mids, hi)])
            s["alt"] = "".join(other[i]["word"] for i in idx).strip() or "(nothing)"
        checks.append({"n": n, "start": toks[s["a"]]["start"], "end": toks[s["b"]]["end"],
                       "words": "".join(t["word"] for t in toks[s["a"]:s["b"] + 1]).strip(),
                       "reasons": sorted(s["reasons"]), "alt": s.get("alt")})
    pieces = []
    k = 0
    for i, seg in enumerate(segments):
        ws = words_of(seg)
        if not (seg.get("words") and words_match(seg)):   # no (usable) word times: marks go at the end of the piece
            text = segment_text(seg)
            hit = any(k + j in marks for j in range(len(ws)))
            k += len(ws)
            if text:
                pieces.append((float(seg.get("start") or 0), text + (" " + MARK if hit else "")))
            continue
        text = ""
        for _ in ws:
            text += toks[k]["word"] + (" " + MARK if k in marks else "")
            k += 1
        if text.strip():
            pieces.append((float(seg.get("start") or 0), text.strip()))
    return pieces, checks


# The text without [?] marks: the recognized words again.
def strip_marks(text: str) -> str:
    return text.replace(" " + MARK, "")


def check_lines(checks: list[dict], clock, ran: bool | None) -> list[str]:
    """Header lines. ran: True = the check pass ran, False = it was skipped (said in the Profile line), None =
    Standard. One line each, quotes kept to one line so a line can't break."""
    def q(s: str) -> str:
        return re.sub(r"\s+", " ", str(s)).replace('"', "'").replace("|", "/").strip()[:300]   # | splits the fields
    if not checks:
        return ["Check: none"]
    lines = []
    for c in checks[:MAX_CHECKS]:
        line = f'Check: {c["n"]}. [{clock(c["start"])}] "{q(c["words"])}"'
        if c.get("alt"):
            line += f' | second model heard (unverified): "{q(c["alt"])}"'
        other = [REASONS[r] for r in c["reasons"] if r != "disagree" or not c.get("alt")]
        if other:
            line += " | " + "; ".join(other)
        lines.append(line)
    if len(checks) > MAX_CHECKS:
        lines.append(f"Check: {len(checks) - MAX_CHECKS} more (all are in the .json extra file)")
    return lines
