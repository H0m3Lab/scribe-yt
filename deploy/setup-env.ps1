# Scribe-YT: one-time environment setup on the GPU PC (idempotent). Run as admin from this deploy folder.
#   .\setup-env.ps1 -Python <python.exe>   # another Python 3.12; only Administrators may be able to change it
#Requires -Version 5.1
param([string]$Python = 'C:\Program Files\Python312\python.exe')
$ErrorActionPreference = 'Stop'
if ($PSVersionTable.PSEdition -ne 'Desktop') { throw 'Run this with Windows PowerShell 5.1 (powershell.exe), not pwsh.' }
$root = 'C:\Scribe-YT'
# Trust C:\Scribe-YT only if it looks exactly like lock-folder.ps1 left it: owner Administrators or SYSTEM, protected
# rules, and nobody but Administrators/SYSTEM may change it (Users: read and run only). Checked by SID, so it works on
# every Windows language. Anything else may hold planted programs (venv\python.exe) that this elevated script would
# run: it is moved aside (never deleted recursively: a planted link would make that delete other folders).
function Test-Trusted([string]$path) {
  $a = Get-Acl $path
  $owner = $a.GetOwner([System.Security.Principal.SecurityIdentifier]).Value
  if (-not $a.AreAccessRulesProtected -or $owner -notin 'S-1-5-32-544', 'S-1-5-18') { return $false }
  foreach ($r in $a.GetAccessRules($true, $true, [System.Security.Principal.SecurityIdentifier])) {
    $sid = $r.IdentityReference.Value
    if ($sid -in 'S-1-5-32-544', 'S-1-5-18') { continue }
    $readRun = [System.Security.AccessControl.FileSystemRights]'ReadAndExecute, Synchronize'
    if ($sid -eq 'S-1-5-32-545' -and $r.AccessControlType -eq 'Allow' -and (($r.FileSystemRights -band (-bnot $readRun)) -eq 0)) { continue }
    if ($r.AccessControlType -eq 'Deny') { continue }
    return $false
  }
  return $true
}
# Creates the folder with the rules Test-Trusted expects.
function New-LockedFolder([string]$path) {
  $acl = New-Object System.Security.AccessControl.DirectorySecurity
  $acl.SetAccessRuleProtection($true, $false)
  $acl.SetOwner((New-Object System.Security.Principal.SecurityIdentifier 'S-1-5-32-544'))
  foreach ($r in @(@('S-1-5-32-544', 'FullControl'), @('S-1-5-18', 'FullControl'), @('S-1-5-32-545', 'ReadAndExecute'))) {
    $sid = New-Object System.Security.Principal.SecurityIdentifier $r[0]
    $acl.AddAccessRule((New-Object System.Security.AccessControl.FileSystemAccessRule $sid, $r[1],
      'ContainerInherit,ObjectInherit', 'None', 'Allow'))
  }
  [void][System.IO.Directory]::CreateDirectory($path, $acl)   # created locked: no moment where others may write
}
# --- The folder: keep a trusted one, move any other aside, then check again
if ((Test-Path $root) -and -not (Test-Trusted $root)) {
  $aside = "$root.untrusted-$(Get-Date -Format yyyyMMdd-HHmmss)"
  Write-Host "$root was not set up by this installer: moved to $aside (check it, then delete it) and starting over"
  Rename-Item -LiteralPath $root -NewName (Split-Path -Leaf $aside)
}
if (-not (Test-Path $root)) { New-LockedFolder $root }
if (-not (Test-Trusted $root)) { throw "$root changed while it was being created; run setup-env.ps1 again" }
# the worker account of an existing install keeps its write access to work\, models\, worker.log on updates
$account = ''
$task = Get-ScheduledTask -TaskName 'Scribe-YT Worker' -ErrorAction SilentlyContinue
if ($task) { $account = $task.Principal.UserId; if ($account -notmatch '\\') { $account = "$env:COMPUTERNAME\$account" } }
& (Join-Path $PSScriptRoot 'lock-folder.ps1') -Root $root -Account $account
New-Item -ItemType Directory -Force "$root\worker", "$root\models", "$root\work" | Out-Null
$log = "$root\setup.log"
function Log($m) { "$(Get-Date -Format s) $m" | Tee-Object -FilePath $log -Append }
# This script runs elevated, but the environment comes from the (unelevated) user who may be the worker account:
# PYTHONPATH, PIP_CONFIG_FILE... set there would run code or pick packages as Administrator. Clear them, and run
# Python isolated (-I: no environment, no user site-packages) and pip --isolated (no config files).
Get-ChildItem Env: | Where-Object { $_.Name -like 'PYTHON*' -or $_.Name -like 'PIP_*' } | ForEach-Object { Remove-Item "Env:$($_.Name)" }
# The same for a proxy or certificate setting (it could swap the downloads), pip's cache and the temp folder: both are
# in the user's own profile. Downloads are never taken from the cache, and temporary files go in the locked folder.
foreach ($n in 'HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'NO_PROXY', 'REQUESTS_CA_BUNDLE', 'CURL_CA_BUNDLE', 'SSL_CERT_FILE', 'SSL_CERT_DIR') {
  Remove-Item "Env:$n" -ErrorAction SilentlyContinue
}
# --- Python environment
$tmp = "$root\setup-tmp"
if (Test-Path $tmp) { Remove-Item -Recurse -Force -LiteralPath $tmp }
New-Item -ItemType Directory $tmp | Out-Null
$env:TEMP = $tmp; $env:TMP = $tmp
if (-not (Test-Path "$root\venv\Scripts\python.exe")) {
  Log 'creating venv'
  & $Python -I -m venv "$root\venv"
}
$py = "$root\venv\Scripts\python.exe"
# Every package gets the exact version from worker-constraints.txt, so a new install equals the tested one.
$pins = Join-Path $PSScriptRoot 'worker-constraints.txt'
if (-not (Test-Path $pins)) { throw "worker-constraints.txt is missing next to setup-env.ps1" }
function Invoke-Pip {
  $ErrorActionPreference = 'Continue'   # pip writes warnings to stderr; only its exit code counts
  & $py -I -m pip --isolated --no-cache-dir -q @args 2>&1 | Out-File -Append $log
  if ($LASTEXITCODE) { throw "pip failed (exit code $LASTEXITCODE), see $log" }
}
# --- Packages
Log 'pip upgrade'
Invoke-Pip install -c $pins --upgrade pip
# faster-whisper + the CUDA libraries it needs (cuBLAS, cuDNN) as pip packages: no CUDA install on the PC
Log 'faster-whisper + CUDA libraries + requests'
Invoke-Pip install -c $pins faster-whisper nvidia-cublas-cu12 nvidia-cudnn-cu12 av requests
# worker code (this repository's worker\ folder). The task's cmd.exe reads serve-worker.cmd line by line while it runs:
# replacing the file under it makes cmd run the new last line again (a second worker outside the task). So the task
# is stopped first; its python keeps working until restart.ps1 (run after this script) replaces it.
if (Get-ScheduledTask -TaskName 'Scribe-YT Worker' -ErrorAction SilentlyContinue) {
  Stop-ScheduledTask -TaskName 'Scribe-YT Worker' -ErrorAction SilentlyContinue
  for ($i = 0; $i -lt 20 -and (Get-ScheduledTask -TaskName 'Scribe-YT Worker').State -eq 'Running'; $i++) { Start-Sleep 1 }
  Log 'stopped the Scribe-YT Worker task (run restart.ps1 when this script is done)'
}
Remove-Item -Recurse -Force -LiteralPath $tmp -ErrorAction SilentlyContinue
Copy-Item -Force (Join-Path $PSScriptRoot '..\worker\*.py') "$root\worker\"
Copy-Item -Force (Join-Path $PSScriptRoot 'serve-worker.cmd') "$root\"
& (Join-Path $PSScriptRoot 'lock-folder.ps1') -Root $root -Account $account
# --- Check: the speech library loads and sees the graphics card
$ErrorActionPreference = 'Continue'   # python's warnings go to stderr
$check = (& $py -I -c "import ctranslate2;print(ctranslate2.__version__, 'CUDA devices:', ctranslate2.get_cuda_device_count())" 2>$null) | Select-Object -Last 1
if ($LASTEXITCODE) {
  Log 'check: faster-whisper does not load'
  Write-Error ('faster-whisper does not load. Usually Microsoft Visual C++ Redistributable (x64) is missing: install it from ' +
    'https://aka.ms/vs/17/release/vc_redist.x64.exe and run this script again.')
  exit 1
}
Log "check: ctranslate2 $check"
Log 'DONE'
