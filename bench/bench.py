"""Scribe-YT transcription benchmark (runs on the GPU PC with the worker's venv; nothing of the worker is touched).

bench.py <models_dir> <audio> <out.json> <config-json>
config keys: model, beam, cond (condition_on_previous_text), vad (dict of VAD options or false), words (word timestamps),
prompt (initial_prompt), hotwords, temps (list), hall (hallucination_silence_threshold), batched (batch size or 0)
Writes every segment with its scores, word timings, wall time and peak GPU memory.
"""
import glob
import json
import os
import subprocess
import sys
import threading
import time

# Windows finds the CUDA libraries (pip packages) only when their folders are added before faster-whisper loads.
for d in glob.glob(os.path.join(sys.prefix, "Lib", "site-packages", "nvidia", "*", "bin")):
    os.add_dll_directory(d)
    os.environ["PATH"] = d + os.pathsep + os.environ.get("PATH", "")

from faster_whisper import BatchedInferencePipeline, WhisperModel  # noqa: E402
from faster_whisper.utils import download_model  # noqa: E402

# Model name -> Hugging Face repository and commit (None = the newest one).
REPOS = {"large-v3-turbo": ("mobiuslabsgmbh/faster-whisper-large-v3-turbo", "0a363e9161cbc7ed1431c9597a8ceaf0c4f78fcf"),
         "large-v3": ("Systran/faster-whisper-large-v3", None),
         "distil-large-v3.5": ("distil-whisper/distil-large-v3.5-ct2", None)}


# Graphics memory in use, in MB; -1 when nvidia-smi fails.
def gpu_used() -> int:
    try:
        return int(subprocess.run(["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
                                  capture_output=True, text=True, timeout=10).stdout.split()[0])
    except Exception:
        return -1


def main() -> None:
    models_dir, audio, out, cfg = sys.argv[1], sys.argv[2], sys.argv[3], json.loads(sys.argv[4])
    repo, rev = REPOS[cfg.get("model", "large-v3-turbo")]
    base = gpu_used()
    peak = [base]
    stop = threading.Event()

    # Samples the memory twice a second to find the peak.
    def watch():
        while not stop.wait(0.5):
            peak[0] = max(peak[0], gpu_used())
    threading.Thread(target=watch, daemon=True).start()

    t_load = time.time()
    path = download_model(repo, cache_dir=models_dir, revision=rev)
    model = WhisperModel(path, device="cuda", compute_type=cfg.get("compute", "float16"))
    t_load = time.time() - t_load
    vad = cfg.get("vad", {})
    kw = dict(language="en", beam_size=cfg.get("beam", 5), condition_on_previous_text=cfg.get("cond", False),
              vad_filter=vad is not False, word_timestamps=cfg.get("words", False))
    if isinstance(vad, dict) and vad:
        kw["vad_parameters"] = vad
    for k, name in (("prompt", "initial_prompt"), ("hotwords", "hotwords"), ("hall", "hallucination_silence_threshold")):
        if cfg.get(k):
            kw[name] = cfg[k]
    if cfg.get("temps"):
        kw["temperature"] = cfg["temps"]
    t0 = time.time()
    if cfg.get("batched"):
        kw.pop("condition_on_previous_text", None)
        segs, info = BatchedInferencePipeline(model).transcribe(audio, batch_size=cfg["batched"], **kw)
    else:
        segs, info = model.transcribe(audio, **kw)
    rows = []
    for s in segs:
        r = {"start": round(s.start, 2), "end": round(s.end, 2), "text": s.text.strip(), "logprob": round(s.avg_logprob, 3),
             "nospeech": round(s.no_speech_prob, 3), "ratio": round(s.compression_ratio, 2), "temp": s.temperature}
        if s.words:
            r["words"] = [[round(w.start, 2), round(w.end, 2), w.word, round(w.probability, 3)] for w in s.words]
        rows.append(r)
    wall = time.time() - t0
    stop.set()
    json.dump({"cfg": cfg, "audio": os.path.basename(audio), "duration": info.duration, "speech": info.duration_after_vad,
               "load_s": round(t_load, 1), "wall_s": round(wall, 1), "gpu_base_mb": base, "gpu_peak_mb": peak[0],
               "segments": rows}, open(out, "w", encoding="utf-8"), ensure_ascii=False)
    print(f"{os.path.basename(out)}: {wall:.0f}s for {info.duration:.0f}s audio, peak GPU +{peak[0] - base} MB, {len(rows)} segments")


if __name__ == "__main__":
    main()
