# 09:25 auction push: ensure backend is up, then run the qinlong daily push job.
param(
    [switch]$DryRun,
    [switch]$Force,
    [string]$Date = '',
    [int]$Port = 3018
)

$ErrorActionPreference = 'Continue'
$Root = Split-Path -Parent $PSScriptRoot
$Backend = Join-Path $Root 'backend'
$LogDir = Join-Path $Root 'data\logs'
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
$WrapperLog = Join-Path $LogDir 'auto_push_wrapper.log'

function Write-WrapLog([string]$Message) {
    $line = "{0} {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Message
    Add-Content -Path $WrapperLog -Value $line -Encoding UTF8
}

Write-WrapLog "push task start (port=$Port)"
& (Join-Path $PSScriptRoot 'longtou_wake.ps1') -Port $Port | Out-Null

$python = Join-Path $Backend '.venv\Scripts\python.exe'
if (-not (Test-Path $python)) {
    Write-WrapLog "python not found: $python"
    exit 1
}

$argv = @('-m', 'app.custom.longtou.daily_push')
if ($Date) { $argv += @('--date', $Date) }
if ($DryRun) { $argv += '--dry-run' }
if ($Force) { $argv += '--force' }

Write-WrapLog ("run: " + ($argv -join ' '))
$env:PYTHONPATH = $Backend
& $python @argv
$code = $LASTEXITCODE
Write-WrapLog "push task exit code: $code"
exit $code
