# Benchmark

Measure before changing the model or a setting. These scripts ran the 0.3.0 study: 12 settings x 6 real clips,
scored against human-made captions.

| Script | What it does |
|---|---|
| `bench.py <models> <audio> <out.json> <config-json>` | one faster-whisper run with one setting; writes every piece, its scores and word times, the time taken and peak graphics memory |
| `run.py` | every setting in `CONFIGS` on every clip folder (`<clip>/opus32.opus`, `wav16k.wav`); waits while the graphics card is busy; skips results that exist |
| `score.py <data>` | word error rate per run against the clip's human `.vtt` (same time window), plus misses, names and book names; writes `results.json` / `results.tsv` |
| `gatescore.py` | scores a run of the real `worker/transcribe.py` (`gate/<clip>__main.jsonl`, `__check.jsonl`): error rate vs the baseline, places to check per minute |

Run them on the worker PC with the worker's Python (`C:\Scribe-YT\venv\Scripts\python.exe -E -s`). Clips and models
are not in the repository: use videos whose creators publish hand-made captions, and give each clip a folder with
the audio cut to a window and its `.vtt`.

## 0.3.0 results (RTX 3080, average word error rate over 5 captioned clips)

| Setting | WER |
|---|---|
| 0.2.x (large-v3-turbo, beam 5, default speech detection) | 2.86 % |
| gentle speech detection (threshold 0.35, 0.8 s padding) | 2.54 % (a third fewer missed words) |
| word timestamps | 2.67 % |
| batched | 2.60 % |
| Bible words as a hint | 2.69 % (but it dropped whole phrases in a sermon: not used) |
| carry the previous text as context | 4.05 % (repeating loops) |
| full large-v3 | 2.90 % (not better than turbo, 3x slower) |
| distil-large-v3.5 | 4.37 % |
| audio clean-up (denoise, loudness) | no reliable gain |

## Release gate (the real 0.3.0 `transcribe.py`, both passes)

| Clip | 0.2.x | 0.3.0 (FLAC) | 0.3.0 on Opus 32k | Careful checks / min |
|---|---|---|---|---|
| talk | 2.86 % | 2.66 % | 2.60 % | 0.7 |
| Scripture reading | 1.90 % | 1.76 % | 1.68 % | 1.0 |
| lecture | 3.52 % | 3.40 % | 3.68 % (worse) | 0.8 |
| talk + noise (10 dB) | 2.96 % | 2.35 % | 2.81 % | 2.0 |
| talk + noise (5 dB) | 3.06 % | 2.76 % | 3.06 % | 1.4 |
| **average** | **2.86 %** | **2.59 %** | 2.77 % | sermon (no reference): 1.1 |

Missed words 70 -> 49. The gentle speech detection only pays off on lossless audio, so 0.3.0 sends the worker FLAC.
Speed on an RTX 3080 (model loading included): Standard about 1 minute per hour of audio; the Careful check pass adds 3-6 minutes per hour.

Other findings: the model's word scores find few real errors (words below 0.5 catch 3-13 % of errors), and when
turbo and large-v3 disagree turbo is right about 40 % of the time. That is why Careful marks disagreements for a
person and never swaps words.
