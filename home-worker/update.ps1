#Requires -Version 5.1
param(
    [string]$InstallRoot = $(Join-Path $env:LOCALAPPDATA "ClipForgeWorker")
)

$ErrorActionPreference = "Stop"
$TaskName = "ClipForgeHomeWorker"

function Refresh-Path {
    $machine = [System.Environment]::GetEnvironmentVariable("Path", "Machine")
    $user = [System.Environment]::GetEnvironmentVariable("Path", "User")
    $env:Path = "$machine;$user"
}

function Resolve-ToolPath($Name) {
    Refresh-Path
    $cmd = Get-Command $Name -ErrorAction SilentlyContinue
    if ($cmd -and $cmd.Source) { return $cmd.Source }
    $link = Join-Path $env:LOCALAPPDATA "Microsoft\WinGet\Links\$Name.exe"
    if (Test-Path $link) { return $link }
    return ""
}

function Read-EnvMap($Path) {
    $map = @{}
    if (-not (Test-Path $Path)) { return $map }
    Get-Content -Path $Path | ForEach-Object {
        $line = $_.Trim()
        if (-not $line -or $line.StartsWith("#") -or ($line -notmatch "=")) { return }
        $key, $value = $line.Split("=", 2)
        $map[$key.Trim()] = $value.Trim().Trim('"')
    }
    return $map
}

if (-not (Test-Path $InstallRoot)) {
    throw "Installazione non trovata in $InstallRoot. Esegui prima install.ps1."
}

$envFile = Join-Path $InstallRoot ".env"
$existing = Read-EnvMap $envFile
if (-not $existing["SERVER_URL"] -or -not $existing["WORKER_TOKEN"]) {
    throw ".env esistente senza SERVER_URL o WORKER_TOKEN. Non sovrascrivo il token: reinstalla con install.ps1."
}

$ffmpegPath = Resolve-ToolPath "ffmpeg"
$ffprobePath = Resolve-ToolPath "ffprobe"
$denoPath = Resolve-ToolPath "deno"
if (-not $ffmpegPath) { throw "ffmpeg non trovato. Controlla WinGet\Links oppure riesegui install.ps1." }
if (-not $denoPath) { throw "deno non trovato. Controlla WinGet\Links oppure riesegui install.ps1." }

Copy-Item -Force (Join-Path $PSScriptRoot "worker.py") (Join-Path $InstallRoot "worker.py")
@"
SERVER_URL=$($existing["SERVER_URL"])
WORKER_TOKEN=$($existing["WORKER_TOKEN"])
FFMPEG_PATH=$ffmpegPath
FFPROBE_PATH=$ffprobePath
DENO_PATH=$denoPath
"@ | Set-Content -Encoding UTF8 -Path $envFile

Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" | Where-Object { $_.CommandLine -like "*ClipForgeWorker*worker.py*" } | ForEach-Object {
    Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
}
Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
Start-ScheduledTask -TaskName $TaskName
Write-Host "Worker aggiornato e riavviato. Token invariato. Log: $InstallRoot\worker.log"
