# Wake helper: make sure the local TickFlow backend (port 3018) is running.
# Called by the 09:15 scheduled task and by longtou_push.ps1 before pushing.
param(
    [int]$Port = 3018,
    [int]$WaitSeconds = 150
)

$ErrorActionPreference = 'Continue'
$Root = Split-Path -Parent $PSScriptRoot
$Backend = Join-Path $Root 'backend'
$LogDir = Join-Path $Root 'data\logs'
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
$Log = Join-Path $LogDir 'auto_wake.log'

function Write-Log([string]$Message) {
    $line = "{0} {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Message
    Add-Content -Path $Log -Value $line -Encoding UTF8
}

function Test-Health {
    try {
        $resp = Invoke-WebRequest -Uri "http://127.0.0.1:$Port/health" -TimeoutSec 3 -UseBasicParsing
        return ($resp.StatusCode -eq 200)
    } catch {
        return $false
    }
}

if (Test-Health) {
    Write-Log "backend already healthy on port $Port"
    exit 0
}

$python = Join-Path $Backend '.venv\Scripts\python.exe'
if (-not (Test-Path $python)) {
    Write-Log "python not found: $python"
    exit 1
}

Write-Log "backend not healthy, starting uvicorn on port $Port"
$out = Join-Path $LogDir 'auto_backend.out.log'
$err = Join-Path $LogDir 'auto_backend.err.log'
try {
    Start-Process -FilePath $python `
        -ArgumentList '-m', 'uvicorn', 'app.main:app', '--host', '0.0.0.0', '--port', "$Port" `
        -WorkingDirectory $Backend -WindowStyle Hidden `
        -RedirectStandardOutput $out -RedirectStandardError $err | Out-Null
} catch {
    Write-Log ("start failed: " + $_.Exception.Message)
    exit 1
}

$deadline = (Get-Date).AddSeconds($WaitSeconds)
while ((Get-Date) -lt $deadline) {
    Start-Sleep -Seconds 2
    if (Test-Health) {
        Write-Log "backend healthy on port $Port"
        exit 0
    }
}
Write-Log "backend did not become healthy within $WaitSeconds seconds"
exit 1
