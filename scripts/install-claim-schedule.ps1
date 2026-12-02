<#
.SYNOPSIS
  Schedules `aswap console claim-due --yes --dpapi --push-proxy` every hour over the
  days the plans' API credits become linkable.

.DESCRIPTION
  Six plans become eligible to link their monthly API credit between 2026-12-07 17:40Z
  and 2026-12-08 20:59Z. This registers one Windows scheduled task, "aswap-claim-due",
  that runs hourly from 2026-12-07 17:00Z to 2026-12-09 23:00Z and then stops by itself.

  Each run links every credit that is linkable at that moment, creates its key
  (DPAPI, C:\devino-creds\secrets\anthropic-credit-<user>.dpapi) and hands it to the
  AI proxy. A run with nothing to do only prints one "skipped" line per account, and a
  step that could not finish (credit not granted yet, proxy route not live) is finished
  by a later run, so running it every hour is safe.

  Output is appended to %LOCALAPPDATA%\aswap\claim-due.log. aswap never prints a key or
  a session: the log holds a key's last 4 characters and a short hash at most.

  The task runs as you, only while you are signed in: aswap opens its own Chrome window
  to sign in to the Console and to link through claude.ai's Billing page, and a window
  needs your desktop session. Keep the PC on and signed in (locked is fine).

  For --push-proxy the proxy admin key must be in your user environment as
  ORF_ADMIN_KEY (or PROD_ADMIN_API_KEY). Without it the keys are still made and kept in
  DPAPI and each run says the prod step is pending.

.PARAMETER Remove
  Unregister the task (the log and the runner script are kept).

.EXAMPLE
  powershell -NoProfile -ExecutionPolicy Bypass -File scripts\install-claim-schedule.ps1
.EXAMPLE
  powershell -NoProfile -ExecutionPolicy Bypass -File scripts\install-claim-schedule.ps1 -Remove
#>
[CmdletBinding()]
param(
    [switch]$Remove,
    [string]$TaskName = 'aswap-claim-due',
    [datetime]$StartUtc = [datetime]::new(2026, 12, 7, 17, 0, 0, [DateTimeKind]::Utc),
    [datetime]$EndUtc = [datetime]::new(2026, 12, 9, 23, 0, 0, [DateTimeKind]::Utc)
)

$ErrorActionPreference = 'Stop'

if ($Remove) {
    if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Host "Removed scheduled task $TaskName."
    } else {
        Write-Host "No scheduled task named $TaskName."
    }
    return
}

# A value given on the command line arrives as local time (PowerShell converts "…Z" itself);
# one with no zone is taken as UTC, as the parameter names say.
function ConvertTo-Utc([datetime]$Value) {
    if ($Value.Kind -eq [DateTimeKind]::Local) { return $Value.ToUniversalTime() }
    return [datetime]::SpecifyKind($Value, [DateTimeKind]::Utc)
}
$StartUtc = ConvertTo-Utc $StartUtc
$EndUtc = ConvertTo-Utc $EndUtc
if ($EndUtc -le $StartUtc) { throw 'EndUtc must be after StartUtc.' }
if ($EndUtc -le [datetime]::UtcNow) { throw "The window ended at $($EndUtc.ToString('u')): nothing to schedule." }

$aswap = (Get-Command aswap -ErrorAction SilentlyContinue | Select-Object -First 1).Source
if (-not $aswap) { throw 'aswap is not on PATH (uv tool install --editable . from the repo root).' }

$dir = Join-Path $env:LOCALAPPDATA 'aswap'
New-Item -ItemType Directory -Force -Path $dir | Out-Null
$log = Join-Path $dir 'claim-due.log'
$runner = Join-Path $dir 'claim-due-run.ps1'

# The runner: one dated header, then aswap's own output (stdout and stderr, in order)
# appended line by line as it arrives (a run that is killed still leaves what it did),
# as UTF-8 with no colour codes, then its exit code.
$runnerText = @"
`$ErrorActionPreference = 'Continue'
`$env:PYTHONIOENCODING = 'utf-8'
`$env:PYTHONUTF8 = '1'
`$env:NO_COLOR = '1'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
`$log = '$($log.Replace("'", "''"))'
`$aswap = '$($aswap.Replace("'", "''"))'
`$utf8 = New-Object Text.UTF8Encoding `$false
`$stamp = [datetime]::UtcNow.ToString('yyyy-MM-dd HH:mm:ss') + 'Z'
[IO.File]::AppendAllLines(`$log, [string[]]@("=== `$stamp aswap console claim-due --yes --dpapi --push-proxy"), `$utf8)
& `$aswap console claim-due --yes --dpapi --push-proxy 2>&1 |
    ForEach-Object { [IO.File]::AppendAllLines(`$log, [string[]]@("`$_"), `$utf8) }
`$code = `$LASTEXITCODE
[IO.File]::AppendAllLines(`$log, [string[]]@("=== exit `$code"), `$utf8)
exit `$code
"@
# With a BOM, so Windows PowerShell 5.1 (which runs it) reads a non-ASCII path right.
[IO.File]::WriteAllText($runner, $runnerText, (New-Object Text.UTF8Encoding $true))

$startLocal = [datetime]::SpecifyKind($StartUtc, [DateTimeKind]::Utc).ToLocalTime()
$endLocal = [datetime]::SpecifyKind($EndUtc, [DateTimeKind]::Utc).ToLocalTime()

$action = New-ScheduledTaskAction -Execute 'powershell.exe' `
    -Argument "-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$runner`""
# Hourly from the start; the extra minutes keep the run at the end time itself inside the window.
$trigger = New-ScheduledTaskTrigger -Once -At $startLocal `
    -RepetitionInterval (New-TimeSpan -Hours 1) `
    -RepetitionDuration (($EndUtc - $StartUtc) + (New-TimeSpan -Minutes 5))
$trigger.EndBoundary = $endLocal.AddMinutes(30).ToString('s')
# Interactive: aswap's browser needs the signed-in desktop. Limited: no elevation.
$principal = New-ScheduledTaskPrincipal -UserId ([Security.Principal.WindowsIdentity]::GetCurrent().Name) `
    -LogonType Interactive -RunLevel Limited
# A run still going at the next hour is left alone (never two at once); a run missed
# while the PC slept starts when it wakes; nothing runs longer than 55 minutes.
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 55)

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Principal $principal `
    -Settings $settings -Force `
    -Description 'aswap: link plan API credits as they become linkable, make their keys, hand them to the AI proxy.' |
    Out-Null

Write-Host "Scheduled $TaskName hourly from $($StartUtc.ToString('u')) to $($EndUtc.ToString('u'))."
Write-Host "  runs:   `"$aswap`" console claim-due --yes --dpapi --push-proxy"
Write-Host "  log:    $log"
Write-Host "  remove: powershell -NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`" -Remove"

$hasAdminKey = $false
foreach ($name in 'ORF_ADMIN_KEY', 'PROD_ADMIN_API_KEY') {
    if ([Environment]::GetEnvironmentVariable($name, 'User') -or [Environment]::GetEnvironmentVariable($name, 'Machine')) {
        $hasAdminKey = $true
    }
}
if (-not $hasAdminKey) {
    Write-Warning ('Neither ORF_ADMIN_KEY nor PROD_ADMIN_API_KEY is set in your user environment: keys will be ' +
        'made and kept in DPAPI, and every run will say the prod step is pending. Set one (User scope) and ' +
        'sign out and in again so the task sees it.')
}
