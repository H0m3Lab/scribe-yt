@echo off
rem Scribe-YT GPU worker - started at boot by the "Scribe-YT Worker" scheduled task.
rem C:\Scribe-YT\worker.env (not in git) holds SCRIBE_YT_URL=... and SCRIBE_YT_WORKER_TOKEN=...
rem Only lines that start with SCRIBE_YT_<A-Z, 0-9, _>= are used (findstr picks them; nothing is echoed or re-parsed):
rem a line like PYTHONPATH=... never reaches Python. Save worker.env without a BOM (Notepad's default).
for /f "usebackq tokens=1,* delims==" %%a in (`findstr /r /b /c:"SCRIBE_YT_[A-Z0-9_]*=" "C:\Scribe-YT\worker.env"`) do set "%%a=%%b"
set SCRIBE_YT_ROOT=C:\Scribe-YT
cd /d C:\Scribe-YT\worker
rem -E: ignore PYTHON* variables, -s: no per-user site-packages, -u: the log is written line by line
C:\Scribe-YT\venv\Scripts\python.exe -E -s -u worker.py >> C:\Scribe-YT\worker.log 2>&1
