# Both base images are fixed by digest; take the new digest when you update (README, "Updating the pinned versions").
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
COPY --from=denoland/deno:bin-2.9.8@sha256:b507583d3c68ba69f3ed2ce5969ae5b8b70f43421c781279c7aea06435263543 /deno /usr/local/bin/deno
# ffmpeg prepares the audio; deno (above) runs YouTube's JavaScript for yt-dlp.
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
 && rm -rf /var/lib/apt/lists/*
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --require-hashes -r /tmp/requirements.txt
COPY app /app
# one transcript formatter, shared with the worker
COPY worker/transcript.py /app/transcript.py
# The user below has no home folder, so caches go to /tmp. Only /data has to be kept.
ENV SCRIBE_YT_DATA=/data XDG_CACHE_HOME=/tmp/cache HOME=/tmp PYTHONUNBUFFERED=1
WORKDIR /app
# Not root: 99:100 is nobody:users on Unraid. /data must be writable for it.
USER 99:100
EXPOSE 8796
# http.client goes straight to the app (urllib would use a proxy set for the container)
HEALTHCHECK --interval=60s --timeout=10s --start-period=30s CMD ["python", "-c", "import http.client as h; c=h.HTTPConnection('127.0.0.1', 8796, timeout=8); c.request('GET', '/api/status'); r=c.getresponse(); r.read(); c.close(); raise SystemExit(r.status != 200)"]
# --no-proxy-headers: the app must see the real sender's address (see scheme() in scribe_yt.py).
CMD ["uvicorn", "scribe_yt:app", "--host", "0.0.0.0", "--port", "8796", "--no-access-log", "--no-proxy-headers"]
