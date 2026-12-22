# Scribe-YT: stop the worker and start it again.
# Only touches Scribe-YT's own processes: the venv python (C:\Scribe-YT\venv) and its direct children.
# Never match on "worker.py" alone - other apps on the same PC may run worker scripts too.

# Scribe-YT's processes out of a Win32_Process list. A process older than its "parent" is not its child: Windows gives
# the number of an ended process to a new one, and ParentProcessId may still name the old owner.
function Select-ScribeYTProcess($All, $Venv = 'C:\Scribe-YT\venv') {
  $mine = @($All | Where-Object { $_.ExecutablePath -like "$Venv\*" })
  $mine
  foreach ($m in $mine) {
    $All | Where-Object { $_.ParentProcessId -eq $m.ProcessId -and $_.CreationDate -ge $m.CreationDate -and $mine.ProcessId -notcontains $_.ProcessId }
  }
}

# Stops exactly the listed process. Holding its handle keeps Windows from giving the number to another process, so
# after the start time matches, the one we stop is the one we listed.
function Stop-ListedProcess($P) {
  try {
    $live = [Diagnostics.Process]::GetProcessById($P.ProcessId)
    $null = $live.Handle
    if ([Math]::Abs(($live.StartTime - $P.CreationDate).TotalMilliseconds) -gt 1000) {
      "skipped $($P.ProcessId) $($P.Name): that number belongs to another process now"; return
    }
    $live.Kill()
    "stopped $($P.ProcessId) $($P.Name)"
  } catch {
    if (Get-Process -Id $P.ProcessId -ErrorAction SilentlyContinue) { "not stopped $($P.ProcessId) $($P.Name): $($_.Exception.Message)" }
    else { "already ended $($P.ProcessId) $($P.Name)" }   # normal: the worker ends together with its venv starter
  }
}

# --- Stop. Ending the task alone can leave python running, so its processes are stopped too.
Stop-ScheduledTask -TaskName 'Scribe-YT Worker' -ErrorAction SilentlyContinue
foreach ($p in @(Select-ScribeYTProcess @(Get-CimInstance Win32_Process))) { Stop-ListedProcess $p }
Start-Sleep 2
$left = @(Select-ScribeYTProcess @(Get-CimInstance Win32_Process))
if ($left) {   # never start a second worker next to the old one
  "Scribe-YT is still running (process $($left.ProcessId -join ', ')). Run this as administrator. Nothing was started."
  exit 1
}
# --- Start, then show what is running now
Start-ScheduledTask -TaskName 'Scribe-YT Worker'
Start-Sleep 6
Get-CimInstance Win32_Process | Where-Object { $_.ExecutablePath -like 'C:\Scribe-YT\venv\*' } |
  ForEach-Object { "running $($_.ProcessId) since $($_.CreationDate)" }
