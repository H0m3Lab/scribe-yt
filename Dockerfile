# Both base images are fixed by digest; take the new digest when you update (README, "Updating the pinned versions").
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
COPY --from=denoland/deno:bin-2.9.8@sha256:b507583d3c68ba69f3ed2ce5969ae5b8b70f43421c781279c7aea06435263543 /deno /usr/local/bin/deno
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
 && rm -rf /var/lib/apt/lists/*
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --require-hashes -r /tmp/requirements.txt
COPY app /app
# one transcript formatter, shared with the worker
COPY worker/transcript.py /app/transcript.py
ENV SCRIBE_YT_DATA=/data XDG_CACHE_HOME=/tmp/cache HOME=/tmp PYTHONUNBUFFERED=1
WORKDIR /app
USER 99:100
EXPOSE 8796
HEALTHCHECK --interval=60s --timeout=5s CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8796/api/status')"
CMD ["uvicorn", "scribe_yt:app", "--host", "0.0.0.0", "--port", "8796", "--no-access-log", "--no-proxy-headers"]
