"""Run every benchmark config on every clip, one at a time, skipping finished ones (resumable).
Waits while the graphics card is busy (other apps and the real Scribe-YT worker come first).
Reads <clip>/<audio> next to this file, writes out/<clip>__<config>.json and bench.log. Each run is a new bench.py process."""
import json
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).parent
OUT = HERE / "out"
OUT.mkdir(exist_ok=True)
# Word hint for the *_bible configs.
BIBLE = ("Genesis, Exodus, Leviticus, Deuteronomy, Isaiah, Jeremiah, Ezekiel, Habakkuk, Zechariah, Malachi, Matthew, "
         "Corinthians, Galatians, Ephesians, Philippians, Colossians, Thessalonians, Hebrews, Revelation, Yahweh, Jesus Christ, "
         "Messiah, Pharisees, Sadducees, Sanhedrin, Nebuchadnezzar, Melchizedek, Gethsemane, Golgotha, Pentecost, gospel, "
         "covenant, atonement, propitiation, justification, sanctification, righteousness, grace, Scripture, Septuagint, "
         "apostle Paul, Abraham, Moses, David, Israel, Gentiles, Jerusalem, Holy Spirit")
T, L3, D = "large-v3-turbo", "large-v3", "distil-large-v3.5"
CLIPS = ["ted", "romans", "sproul", "sermon", "ted_snr10", "ted_snr5"]
BIBLICAL = {"romans", "sproul", "sermon", "ted"}   # ted: checks the hint adds no Bible words to a normal talk
VS = {"threshold": 0.35, "speech_pad_ms": 800}
# (name, audio file in each clip folder, settings for bench.py). Order = the order they run in.
CONFIGS = [
    ("p_denoise", "denoise.wav", {"model": T, "vad": VS}),
    ("p_loudnorm", "loudnorm.wav", {"model": T, "vad": VS}),
    ("p_clean", "clean.wav", {"model": T, "vad": VS}),
    ("t_opus", "opus32.opus", {"model": T}),
    ("t_wav", "wav16k.wav", {"model": T}),
    ("t_cond", "wav16k.wav", {"model": T, "cond": True}),
    ("t_words", "wav16k.wav", {"model": T, "words": True}),
    ("t_vadsoft", "wav16k.wav", {"model": T, "vad": {"threshold": 0.35, "speech_pad_ms": 800}}),
    ("t_novad", "wav16k.wav", {"model": T, "vad": False}),
    ("t_bible", "wav16k.wav", {"model": T, "hotwords": BIBLE}),
    ("t_batch", "wav16k.wav", {"model": T, "batched": 16}),
    ("l3_wav", "wav16k.wav", {"model": L3}),
    ("l3_cond", "wav16k.wav", {"model": L3, "cond": True}),
    ("l3_bible", "wav16k.wav", {"model": L3, "hotwords": BIBLE}),
    ("d35_wav", "wav16k.wav", {"model": D}),
]


# Free graphics memory in MB; 0 when nvidia-smi fails, so the run waits instead of guessing.
def gpu_free() -> int:
    try:
        return int(subprocess.run(["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
                                  capture_output=True, text=True, timeout=10).stdout.split()[0])
    except Exception:
        return 0


def log(msg: str) -> None:
    line = time.strftime("%H:%M:%S ") + msg
    print(line, flush=True)
    with (HERE / "bench.log").open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


for name, audio, cfg in CONFIGS:
    for clip in CLIPS:
        if not (HERE / clip / audio).exists():
            continue
        if name.endswith("bible") and clip not in BIBLICAL:
            continue
        dest = OUT / f"{clip}__{name}.json"
        if dest.exists():
            continue
        while gpu_free() < 6000:
            log(f"graphics card busy ({gpu_free()} MB free), waiting")
            time.sleep(60)
        p = subprocess.run([sys.executable, "-E", "-s", str(HERE / "bench.py"), str(HERE / "models"), str(HERE / clip / audio),
                            str(dest), json.dumps(cfg)], capture_output=True, text=True)
        log(p.stdout.strip() if p.returncode == 0 else f"{dest.name} FAILED: {(p.stderr.strip().splitlines() or ['?'])[-1]}")
log("ALL DONE")
