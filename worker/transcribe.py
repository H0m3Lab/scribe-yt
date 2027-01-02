"""Scribe-YT worker: speech-to-text for one audio file (faster-whisper).

Runs in its own process so the graphics card memory is freed as soon as the job ends. Streams one JSON line per
piece of speech to --out as it goes ({"start", "end", "text", "logprob", "nospeech", "ratio", "words": [[start, end,
word, probability], ...]}), so the worker can show progress and a failed run keeps what was done. stdout: "device=cpu"
when it had to switch to the processor, then one JSON line {"language": .., "device": "gpu"|"cpu"}, {"skipped": ..}
or {"error": ..}.

Settings measured in the 2026-12-16 benchmark (bench/README.md): speech detection threshold 0.35 with 0.8 s padding
drops a third fewer words than the defaults; context between pieces stays off (it makes the model invent repeated
text); word timestamps cost nothing measurable.

If the graphics card runs out of memory (another app took it after the worker's check), it starts again on the
processor (int8), which is slower but finishes. With --no-cpu-fallback (the second "check" pass) it gives up instead
and prints {"skipped": "graphics card memory"}: that pass is optional and would take hours on the processor. The main pass
gets it too when the PC's owner chose SCRIBE_YT_CPU_FALLBACK=0; worker.py then waits and tries again.

Started only by worker.py (run_pass). Reads the audio file, which is not trusted; the model is downloaded from Hugging Face
into --models-dir on first use.
"""
import argparse
import glob
import json
import os
import sys
import time


def cuda_dlls() -> None:
    """The CUDA libraries come as pip packages (nvidia-cublas-cu12, nvidia-cudnn-cu12) in this venv, where the system
    doesn't look for them."""
    if os.name != "nt":
        import ctypes
        libs = glob.glob(os.path.join(sys.prefix, "lib", "python3*", "site-packages", "nvidia", "*", "lib", "*.so*"))
        # they need each other: the ones that can't load yet are tried again after the others
        for _ in range(3):
            failed = []
            for lib in libs:
                try:
                    ctypes.CDLL(lib, mode=ctypes.RTLD_GLOBAL)
                except OSError:
                    failed.append(lib)
            libs = failed
        return
    for d in glob.glob(os.path.join(sys.prefix, "Lib", "site-packages", "nvidia", "*", "bin")):
        os.add_dll_directory(d)
        os.environ["PATH"] = d + os.pathsep + os.environ.get("PATH", "")


# Is this error the graphics card running out of memory? The libraries only say so in the message text.
def out_of_memory(e: Exception) -> bool:
    s = str(e).lower()
    return "out of memory" in s or "cublas_status_alloc_failed" in s or "cudnn_status_alloc_failed" in s


# --gpu-share: after each bit of work, leave the graphics card alone long enough that work is only this share of the
# time (50 = as long as the work took). Changes nothing in the text, only how long it takes.
def rest(began: float, share: int) -> None:
    if share < 100:
        time.sleep(min(30.0, (time.monotonic() - began) * (100 - share) / share))


# Load the model, transcribe, write each piece to --out as soon as it is known. Returns the language (given or
# detected). Opens --out anew, so a second try on the processor starts with an empty file.
def run(a, device: str) -> str:
    from faster_whisper import WhisperModel
    from faster_whisper.utils import download_model

    # a fixed model revision (commit), so a new install loads exactly the tested model; downloaded once
    path = download_model(a.model, cache_dir=a.models_dir, revision=a.revision or None)
    model = WhisperModel(path, device=device, compute_type="float16" if device == "cuda" else "int8",
                         cpu_threads=a.cpu_threads)
    segments, info = model.transcribe(
        a.input, language=a.language or None, beam_size=5,
        condition_on_previous_text=False,   # stops the repeating loops Whisper can fall into
        vad_filter=True, vad_parameters={"threshold": a.vad_threshold, "speech_pad_ms": a.vad_pad_ms},
        word_timestamps=True)
    with open(a.out, "w", encoding="utf-8") as fh:
        began = time.monotonic()
        for seg in segments:   # a generator: the work happens while we read it
            rest(began, a.gpu_share if device == "cuda" else 100)
            began = time.monotonic()
            text = seg.text.strip()
            if not text:
                continue
            row = {"start": round(seg.start, 2), "end": round(seg.end, 2), "text": text,
                   "logprob": round(seg.avg_logprob, 3), "nospeech": round(seg.no_speech_prob, 3),
                   "ratio": round(seg.compression_ratio, 2)}
            if seg.words:
                row["words"] = [[round(w.start, 2), round(w.end, 2), w.word, round(w.probability, 3)] for w in seg.words]
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            fh.flush()
    return info.language


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--models-dir", required=True)
    ap.add_argument("--revision", default="")
    ap.add_argument("--language", default="")
    ap.add_argument("--device", choices=["cuda", "cpu"], default="cuda")
    ap.add_argument("--vad-threshold", type=float, default=0.35)
    ap.add_argument("--vad-pad-ms", type=int, default=800)
    ap.add_argument("--no-cpu-fallback", action="store_true")
    ap.add_argument("--gpu-share", type=int, default=100)
    ap.add_argument("--cpu-threads", type=int, default=0)   # 0 = the library decides
    a = ap.parse_args()
    a.gpu_share = min(100, max(10, a.gpu_share))
    if a.cpu_threads > 0:   # read by the math libraries when they load, so set before the first import of them
        for k in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
            os.environ[k] = str(a.cpu_threads)
    device = a.device
    if device == "cuda":
        cuda_dlls()
        try:
            language = run(a, "cuda")
        except Exception as e:
            if not out_of_memory(e):
                raise
            if a.no_cpu_fallback:
                print(json.dumps({"skipped": "graphics card memory"}), flush=True)
                return 0
            print("device=cpu", flush=True)
            device = "cpu"
            language = run(a, "cpu")
    else:
        print("device=cpu", flush=True)
        language = run(a, "cpu")
    print(json.dumps({"language": language, "device": "gpu" if device == "cuda" else "cpu"}))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:  # one readable line for the worker, the details go to stderr
        print(json.dumps({"error": f"{e.__class__.__name__}: {e}"[:400]}), flush=True)
        raise
