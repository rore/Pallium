<#
.SYNOPSIS
    Restart the Pallium Windows scheduled task service.

.EXAMPLE
    .\restart-service.ps1
#>

param(
    [double]$ReadinessTimeoutSeconds = 300,
    [switch]$StopOnly
)

$ErrorActionPreference = "Stop"
$TaskName = "Pallium"
$ServiceHome = "$env:USERPROFILE\.pallium"
$LogPath = "$ServiceHome\logs\pallium.log"

function Stop-WithError([string]$Message) {
    [Console]::Error.WriteLine("Error: $Message")
    [Console]::Error.WriteLine("Pallium log: $LogPath")
    exit 1
}

if (
    $ReadinessTimeoutSeconds -lt 1 -or
    [double]::IsNaN($ReadinessTimeoutSeconds) -or
    [double]::IsInfinity($ReadinessTimeoutSeconds)
) {
    Stop-WithError "ReadinessTimeoutSeconds must be a finite value of at least 1."
}

function Get-ReadinessProbeTimeoutSeconds(
    [Diagnostics.Stopwatch]$Timer,
    [double]$BudgetSeconds,
    [int]$MaximumSeconds = 2
) {
    $remaining = [Math]::Floor($BudgetSeconds - $Timer.Elapsed.TotalSeconds)
    if ($remaining -lt 1) {
        throw "readiness deadline elapsed"
    }
    return [int][Math]::Min($MaximumSeconds, $remaining)
}

function Stop-ProcessTree([int]$ProcessId, [switch]$Strict, [switch]$Alone) {
    $failed = $false
    try {
        if ($Alone) { taskkill /F /PID $ProcessId 2>$null | Out-Null }
        else { taskkill /F /T /PID $ProcessId 2>$null | Out-Null }
        $failed = $LASTEXITCODE -ne 0
    } catch {
        $failed = $true
    }
    if ($failed -and (Get-Process -Id $ProcessId -ErrorAction SilentlyContinue)) {
        if ($Strict) { Stop-WithError "taskkill failed for PID $ProcessId" }
        Write-Host "    taskkill reported a partial failure for PID $ProcessId; continuing cleanup verification..."
    }
}

function Get-ListenerPids([int]$Port, [switch]$Strict) {
    try {
        @(
            Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction $(if ($Strict) { "Stop" } else { "SilentlyContinue" }) |
                ForEach-Object { $_.OwningProcess } |
                Where-Object { $_ } |
                Sort-Object -Unique
        )
    } catch {
        if ($Strict -and $_.FullyQualifiedErrorId -notlike 'CmdletizationQuery_NotFound*') { throw }
        @()
    }
}

$task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if (-not $task) {
    Stop-WithError "Pallium scheduled task not found. Run 'pallium service install' first."
}

$action = @($task.Actions)[0]
if (-not $action -or [IO.Path]::GetFileName($action.Execute) -ine "wscript.exe") {
    Stop-WithError "Installed Pallium task does not contain the expected wscript.exe action."
}

$workingDir = [Environment]::ExpandEnvironmentVariables(([string]$action.WorkingDirectory).Trim())
$vbsPath = [Environment]::ExpandEnvironmentVariables(([string]$action.Arguments).Trim().Trim('"'))
if ($workingDir -and -not (Test-Path -LiteralPath $workingDir)) {
    Stop-WithError "Installed task working directory is missing or invalid: $workingDir"
}
if (-not $vbsPath -or -not (Test-Path -LiteralPath $vbsPath)) {
    Stop-WithError "Installed task launcher is missing or invalid: $vbsPath"
}

$vbs = Get-Content -Raw -LiteralPath $vbsPath
$homeMatch = [regex]::Match($vbs, '--home\s+""([^"\r\n]+)""', [Text.RegularExpressions.RegexOptions]::IgnoreCase)
if ($homeMatch.Success) {
    $ServiceHome = $homeMatch.Groups[1].Value
    $LogPath = "$ServiceHome\logs\pallium.log"
}
$pythonMatch = [regex]::Match(
    $vbs,
    'WshShell\.Run(?:\s+|\s*\(\s*)"""([^"\r\n]+pythonw?\.exe)""',
    [Text.RegularExpressions.RegexOptions]::IgnoreCase
)
$pythonPath = if ($pythonMatch.Success) {
    [Environment]::ExpandEnvironmentVariables($pythonMatch.Groups[1].Value)
} else {
    ""
}
if (-not $pythonPath -or -not (Test-Path -LiteralPath $pythonPath)) {
    Stop-WithError "Could not resolve the installed Python executable from $vbsPath"
}
$pythonPaths = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
[void]$pythonPaths.Add([IO.Path]::GetFullPath($pythonPath))
$venvConfig = Join-Path (Split-Path (Split-Path $pythonPath -Parent) -Parent) "pyvenv.cfg"
if (Test-Path -LiteralPath $venvConfig) {
    $homeLine = Get-Content -LiteralPath $venvConfig -ErrorAction Stop | Where-Object { $_ -match '^\s*home\s*=' } | Select-Object -First 1
    $baseMatch = [regex]::Match([string]$homeLine, '^\s*home\s*=\s*(.+?)\s*$')
    if (-not $baseMatch.Success) { Stop-WithError "Could not resolve the installed Python base from $venvConfig" }
    $baseFound = $false
    foreach ($name in @("python.exe", "pythonw.exe")) {
        $candidate = Join-Path ([Environment]::ExpandEnvironmentVariables($baseMatch.Groups[1].Value)) $name
        if (Test-Path -LiteralPath $candidate) {
            [void]$pythonPaths.Add([IO.Path]::GetFullPath($candidate))
            $baseFound = $true
        }
    }
    if (-not $baseFound) { Stop-WithError "Could not resolve the installed Python base from $venvConfig" }
}

$portMatch = [regex]::Match(
    $vbs,
    'WshShell\.Run(?:\s+|\s*\(\s*)"""[^"\r\n]+pythonw?\.exe""\s+-m\s+app\.run\s+service\s+run\b[^"\r\n]*?--port\s+([^\s",]+)',
    [Text.RegularExpressions.RegexOptions]::IgnoreCase
)
if ($portMatch.Success -and -not $homeMatch.Success) {
    Stop-WithError "Could not resolve the installed service home from canonical launcher metadata in $vbsPath"
}
$portText = if ($portMatch.Success) { $portMatch.Groups[1].Value } else { "" }
$launcherPath = ""
if (-not $portText) {
    $launcherMatch = [regex]::Match(
        $vbs,
        'WshShell\.Run(?:\s+|\s*\(\s*)"""[^"\r\n]+pythonw?\.exe""\s+""([^"\r\n]+\.py)""',
        [Text.RegularExpressions.RegexOptions]::IgnoreCase
    )
    if ($launcherMatch.Success) {
        $launcherPath = [Environment]::ExpandEnvironmentVariables($launcherMatch.Groups[1].Value)
        if (Test-Path -LiteralPath $launcherPath) {
            $launcher = Get-Content -Raw -LiteralPath $launcherPath
            $portMatch = [regex]::Match(
                $launcher,
                '["'']--port["'']\s*,\s*["'']([^"'']+)["'']',
                [Text.RegularExpressions.RegexOptions]::IgnoreCase
            )
            if ($portMatch.Success) {
                $portText = $portMatch.Groups[1].Value
            }
        }
    }
}

[int]$Port = 0
if (-not [int]::TryParse($portText, [ref]$Port) -or $Port -lt 1 -or $Port -gt 65535) {
    Stop-WithError "Could not resolve a valid installed service port (1..65535) from $vbsPath"
}
try {
    $preflightArgs = @{
        FilePath = $pythonPath
        ArgumentList = '-c "import app.run, app.main"'
        WindowStyle = "Hidden"
        Wait = $true
        PassThru = $true
    }
    if ($workingDir) {
        $preflightArgs.WorkingDirectory = $workingDir
    }
    $preflight = Start-Process @preflightArgs
} catch {
    Stop-WithError "Installed service import preflight could not run: $($_.Exception.Message)"
}
if ($preflight.ExitCode -ne 0) {
    Stop-WithError "Installed service import preflight failed with exit code $($preflight.ExitCode); the running service was not stopped."
}

Write-Host "Stopping Pallium..."
Stop-ScheduledTask -TaskName $TaskName -ErrorAction $(if ($StopOnly) { "Stop" } else { "SilentlyContinue" })

function Get-ArgumentPattern([string]$Value) {
    $exact = [regex]::Escape($Value)
    return "\s(?:`"+$exact`"+|$exact)(?=\s|$)"
}

# The supervisor of exactly this service: its Python, running its launcher file, or running
# app.run service run with its port and home. Naming them in a later argument is not enough.
$interpreterPattern = '(?i)^\s*(?:"[^"]*"|[^\s"]+)'
$servicePattern = $interpreterPattern + '\s+-m\s+app\.run\s+service\s+run(?=\s)'
$servicePortPattern = '(?i)\s--port' + (Get-ArgumentPattern $Port)
$serviceHomePattern = '(?i)\s--home' + (Get-ArgumentPattern $ServiceHome)
$launcherPattern = $interpreterPattern + (Get-ArgumentPattern $(if ($launcherPath) { $launcherPath } else { "$ServiceHome\service_launcher.py" }))

function Test-ServicePython($Process) {
    return $Process.ExecutablePath -and $pythonPaths.Contains([IO.Path]::GetFullPath([string]$Process.ExecutablePath))
}

function Test-Supervisor($Process) {
    $c = [string]$Process.CommandLine
    return (Test-ServicePython $Process) -and (
        $c -match $launcherPattern -or
        ($c -match $servicePattern -and $c -match $servicePortPattern -and $c -match $serviceHomePattern)
    )
}

# Runs a check until it finds nothing left to stop. A killed process can need many seconds to
# disappear on a busy machine. A check that cannot be made counts as not stopped.
function Wait-Stopped([scriptblock]$Check) {
    for ($attempt = 1; $attempt -le 15; $attempt++) {
        try {
            $blocked = & $Check
        } catch {
            $blocked = "Cannot verify that Pallium is stopped: $($_.Exception.Message)"
        }
        if (-not $blocked) { return }
        Start-Sleep -Seconds 2
    }
    Stop-WithError $blocked
}

# Stop-ScheduledTask only marks the task stopped; the processes stay.
# Stop the supervisor first and by itself. While it lives it starts a new API for every one killed,
# and taskkill /T refuses to stop a parent when one of its children is already dying.
# It is found by its command line. A PID from a file can belong to another program by now.
Wait-Stopped {
    $supervisors = @(Get-CimInstance Win32_Process -ErrorAction Stop | Where-Object { Test-Supervisor $_ })
    foreach ($p in $supervisors) {
        Write-Host "  Killing supervisor PID $($p.ProcessId) ($($p.Name))..."
        Stop-ProcessTree $p.ProcessId -Alone
    }
    if ($supervisors.Count) {
        "Could not stop the Pallium supervisor; nothing else was stopped; PID(s): $($supervisors.ProcessId -join ', ')"
    }
}

foreach ($procId in @(Get-ListenerPids $Port -Strict:$StopOnly)) {
    Write-Host "  Killing process tree (PID $procId) on port $Port..."
    Stop-ProcessTree ([int]$procId) -Strict:$StopOnly
}

# Kill the rest by command line: the supervisor's other processes, and those whose parent is gone.
# Standalone `app.run mcp` processes are client-owned stdio bridges; killing
# one disconnects its Codex task permanently, so service restart leaves them
# running. They proxy the newly started HTTP service without stale service code.
Write-Host "  Sweeping surviving Pallium subprocesses by commandline..."
$signatures = @(
    "app.processor",
    "app.cleaner",
    "app.relay_expiry_cleaner",
    "app.snapshot",
    "app.run serve",
    "app.run all"
)
foreach ($sig in $signatures) {
    # Escape wildcards for Get-CimInstance WQL LIKE
    $pattern = "%{0}%" -f $sig
    # Match both python.exe (foreground console) and pythonw.exe (background,
    # what the installed service uses via wscript.exe launcher). Without the
    # pythonw branch, the scheduled-task service is never swept.
    $procs = Get-CimInstance Win32_Process `
        -Filter "(Name='python.exe' OR Name='pythonw.exe') AND CommandLine LIKE '$pattern'" `
        -ErrorAction $(if ($StopOnly) { "Stop" } else { "SilentlyContinue" })
    foreach ($p in $procs) {
        if (-not (Test-ServicePython $p)) { continue }
        Write-Host "    Killing PID $($p.ProcessId) ($($p.Name) $sig)..."
        Stop-ProcessTree $p.ProcessId -Strict:$StopOnly
    }
}

Wait-Stopped {
    $remainingPids = @(Get-ListenerPids $Port -Strict)
    if ($remainingPids.Count) {
        return "Could not stop Pallium; port $Port is still listening; listener PID(s): $($remainingPids -join ', ')"
    }
    $survivors = @(Get-CimInstance Win32_Process -ErrorAction Stop | Where-Object {
        $c = [string]$_.CommandLine
        $managedComponent = (Test-ServicePython $_) -and ($c -match '(?i)(?:app\.(?:processor|cleaner|relay_expiry_cleaner|snapshot)|app\.run\s+(?:serve|all))')
        $codexQueue = $c -match '(?i)^\s*(?:"[^"]*[\\/]codex(?:\.exe)?"|(?:\S*[\\/])?codex(?:\.exe)?)\s+queue\s+--profile\s+pallium-relay\b'
        (Test-Supervisor $_) -or $managedComponent -or $codexQueue
    })
    if ($survivors.Count) { "Managed Pallium process(es) survived stop: $($survivors.ProcessId -join ', ')" }
}

& {
    $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction Stop
    if ($task.State -notin @('Ready', 'Disabled')) { Stop-WithError "Pallium scheduled task remains $($task.State) after stop" }
    if ($StopOnly) {
        Write-Host "Pallium stopped."
        exit 0
    }
}

Write-Host "Initializing and verifying Codex wake state..."
try {
    $wakeInitArgs = $preflightArgs.Clone()
    $wakeInitArgs.ArgumentList = ('-m app.run service initialize-wakes --home "{0}"' -f $ServiceHome)
    $wakeInit = Start-Process @wakeInitArgs
} catch {
    Stop-WithError "Wake initialization could not run: $($_.Exception.Message)"
}
if ($wakeInit.ExitCode -ne 0) {
    Stop-WithError "Wake initialization failed with exit code $($wakeInit.ExitCode); service remains stopped."
}

Write-Host "Starting Pallium..."
try {
    Start-ScheduledTask -TaskName $TaskName -ErrorAction Stop
} catch {
    Stop-WithError "Failed to start the Pallium scheduled task: $($_.Exception.Message)"
}

$BaseUrl = "http://127.0.0.1:$Port"
$ready = $false
$lastCheck = "service did not become ready"
$lastFailure = $lastCheck
$attempt = 0
$readinessTimer = [Diagnostics.Stopwatch]::StartNew()
while (($ReadinessTimeoutSeconds - $readinessTimer.Elapsed.TotalSeconds) -ge 1) {
    $attempt++
    try {
        $probeTimeout = Get-ReadinessProbeTimeoutSeconds $readinessTimer $ReadinessTimeoutSeconds
        $lastCheck = "/health request"
        $health = Invoke-RestMethod -Uri "$BaseUrl/health" -TimeoutSec $probeTimeout
        if ($health.status -ne "ok") {
            $lastCheck = "/health status=$($health.status)"
            throw $lastCheck
        }

        $probeTimeout = Get-ReadinessProbeTimeoutSeconds $readinessTimer $ReadinessTimeoutSeconds
        $lastCheck = "/status request"
        $status = Invoke-RestMethod -Uri "$BaseUrl/status" -TimeoutSec $probeTimeout
        if ($status.embedding_provider_ok -ne $true) {
            $lastCheck = "/status embedding_provider_ok=$($status.embedding_provider_ok)"
            throw $lastCheck
        }
        if ($status.ingestion.status -ne "ok") {
            $lastCheck = "/status ingestion.status=$($status.ingestion.status)"
            throw $lastCheck
        }

        $probeTimeout = Get-ReadinessProbeTimeoutSeconds $readinessTimer $ReadinessTimeoutSeconds 10
        $lastCheck = "/debug/queue/health request"
        $queue = Invoke-WebRequest -Uri "$BaseUrl/debug/queue/health" -UseBasicParsing -TimeoutSec $probeTimeout
        if ($queue.StatusCode -lt 200 -or $queue.StatusCode -ge 300) {
            $lastCheck = "/debug/queue/health HTTP $($queue.StatusCode)"
            throw $lastCheck
        }

        $ready = $true
        break
    } catch {
        if ($_.Exception.Message -eq "readiness deadline elapsed") {
            $lastCheck = $lastFailure
            break
        }
        if ($_.Exception.Message -ne $lastCheck) {
            $lastCheck = "{0}: {1}" -f $lastCheck, $_.Exception.Message
        }
        $lastFailure = $lastCheck
        $remainingMilliseconds = [Math]::Floor(
            ($ReadinessTimeoutSeconds - $readinessTimer.Elapsed.TotalSeconds) * 1000
        )
        if ($remainingMilliseconds -gt 0) {
            Start-Sleep -Milliseconds ([int][Math]::Min(500, $remainingMilliseconds))
        }
    }
}

if (-not $ready) {
    Stop-WithError "Pallium failed the $ReadinessTimeoutSeconds-second readiness budget after $attempt attempts; last check: $lastCheck"
}

Write-Host "Pallium restarted. Dashboard at $BaseUrl/dashboard"
exit 0
