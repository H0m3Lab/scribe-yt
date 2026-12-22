"""Score a release-gate run (the real worker/transcribe.py output in gate/<clip>__main.jsonl and __check.jsonl): WER vs
the t_opus baseline in data/results.json, places to check per minute, words doubled at piece joins.
Run score.py on data/ first. Usage: python gatescore.py"""
import json, sys
from pathlib import Path
B = Path(__file__).parent
sys.path.insert(0, str(B)); sys.path.insert(0, str(B.parent / "worker"))
sys.argv = [sys.argv[0], str(B / "data")]
import score as s  # noqa: E402  (scores data/ again on import; fine)
import quality as q  # noqa: E402

# One segment per line, as transcribe.py writes them.
def load(p):
    segs = []
    for line in Path(p).read_text(encoding="utf-8").splitlines():
        segs.append(json.loads(line))
    return segs

# (word error rate in percent, missed words) of one clip against its human captions.
def wer(clip, segs):
    lo, hi = s.WINDOW[clip]
    cues = s.vtt(next((B / "data" / clip).glob("*.vtt")), lo, hi)
    ref = [w for _, t in cues for w in s.words(t)]
    hyp = [w for seg in segs for w in s.words(seg["text"])]
    ops = s.align(ref, hyp)
    c = {k: sum(1 for o in ops if o[0] == k) for k in ("sub", "del", "ins")}
    return round(100 * sum(c.values()) / len(ref), 2), c["del"]

base = {r["clip"]: r for r in json.load(open(B / "data" / "results.json")).values() if isinstance(r, dict) and r.get("cfg") == "t_opus"}
print(f"{'clip':10} {'today':>6} {'0.3.0':>6} {'missed today/now':>17} | min  checks:std  per-min  careful  per-min | dup-at-joins | main s  check s")
tot = []
for clip in ["ted", "romans", "sproul", "ted_snr10", "ted_snr5", "sermon"]:
    main = load(B / "gate" / f"{clip}__main.jsonl")
    chk_p = B / "gate" / f"{clip}__check.jsonl"
    chk = load(chk_p) if chk_p.exists() and chk_p.stat().st_size else None
    mins = (main[-1]["end"] - main[0]["start"]) / 60
    std = q.build(main)[1]
    car = q.build(main, chk)[1] if chk else []
    # the same word at the end of one piece and the start of the next, with overlapping times = heard twice
    dup = sum(1 for a, b in zip(main, main[1:]) if a.get("words") and b.get("words")
              and a["words"][-1][2].strip().lower() == b["words"][0][2].strip().lower() and a["words"][-1][1] > b["words"][0][0])
    meta = lambda t: json.loads((B / "gate" / f"{clip}__{t}.meta").read_text()).get("wall") if (B / "gate" / f"{clip}__{t}.meta").exists() else None
    if clip in s.WINDOW:
        w, missed = wer(clip, main)
        tot.append((w, base[clip]["wer"]))
        wt = f"{base[clip]['wer']:6.2f} {w:6.2f} {base[clip]['dele']:>8}/{missed:<8}"
    else:
        wt = f"{'-':>6} {'-':>6} {'-':>17}"
    print(f"{clip:10} {wt} | {mins:4.0f} {len(std):>10} {len(std)/mins:8.2f} {len(car):>8} {len(car)/mins:8.2f} | {dup:>12} | {meta('main')!s:>6} {meta('check')!s:>7}")
print("average WER today %.2f, 0.3.0 %.2f" % (sum(b for _, b in tot) / len(tot), sum(a for a, _ in tot) / len(tot)))
sermon_main = load(B / "gate" / "sermon__main.jsonl"); sermon_chk = load(B / "gate" / "sermon__check.jsonl")
_, checks = q.build(sermon_main, sermon_chk)
from collections import Counter
print("sermon check reasons:", Counter(r for c in checks for r in c["reasons"]))
for c in checks[:12]:
    print(" ", round(c["start"]), c["reasons"], repr(c["words"][:60]), "| alt:", repr((c.get("alt") or "")[:60]))
