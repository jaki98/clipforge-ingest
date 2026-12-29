#Requires -Version 5.1
param(
    [Parameter(Mandatory = $true)][string]$ServerUrl,
    [Parameter(Mandatory = $true)][string]$WorkerToken,
    [string]$InstallRoot = $(Join-Path $env:LOCALAPPDATA "ClipForgeWorker")
)

$ErrorActionPreference = "Stop"
$TaskName = "ClipForgeHomeWorker"

function Refresh-Path {
    $machine = [System.Environment]::GetEnvironmentVariable("Path", "Machine")
    $user = [System.Environment]::GetEnvironmentVariable("Path", "User")
    $env:Path = "$machine;$user"
}

function Test-Command($Name) {
    return [bool](Get-Command $Name -ErrorAction SilentlyContinue)
}

function Install-WingetPackage($Id, $CheckCommand) {
    Refresh-Path
    if (Test-Command $CheckCommand) {
        Write-Host "$Id gia presente ($CheckCommand)."
        return
    }
    if (-not (Test-Command "winget")) {
        throw "winget non trovato. Installa App Installer da Microsoft Store e riprova."
    }
    Write-Host "Installo $Id con winget..."
    & winget install --id $Id -e --accept-package-agreements --accept-source-agreements --disable-interactivity
    if ($LASTEXITCODE -ne 0 -and $LASTEXITCODE -ne -1978335189) {
        # -1978335189 = already installed
        throw "winget install $Id fallito con codice $LASTEXITCODE"
    }
    Refresh-Path
    if (-not (Test-Command $CheckCommand)) {
        throw "$CheckCommand non e nel PATH dopo l'installazione di $Id. Apri un nuovo terminale e rilancia lo script."
    }
}

function Find-Python {
    Refresh-Path
    foreach ($candidate in @("py", "python", "python3")) {
        if (-not (Test-Command $candidate)) { continue }
        try {
            if ($candidate -eq "py") {
                $ver = & py -3.12 -c "import sys; print(sys.version_info[0]*100+sys.version_info[1])" 2>$null
                if ($ver -and [int]$ver -ge 311) { return @("py", "-3.12") }
                $ver = & py -3 -c "import sys; print(sys.version_info[0]*100+sys.version_info[1])" 2>$null
                if ($ver -and [int]$ver -ge 311) { return @("py", "-3") }
            } else {
                $ver = & $candidate -c "import sys; print(sys.version_info[0]*100+sys.version_info[1])"
                if ([int]$ver -ge 311) { return @($candidate) }
            }
        } catch { }
    }
    return $null
}

Write-Host "Installazione worker ClipForge in $InstallRoot"
Install-WingetPackage "Python.Python.3.12" "python"
if (-not (Find-Python)) {
    Install-WingetPackage "Python.Python.3.12" "py"
}
Install-WingetPackage "Gyan.FFmpeg" "ffmpeg"
Install-WingetPackage "DenoLand.Deno" "deno"

$python = Find-Python
if (-not $python) {
    throw "Python 3.11+ non trovato dopo l'installazione."
}

New-Item -ItemType Directory -Force -Path $InstallRoot | Out-Null
$venv = Join-Path $InstallRoot ".venv"
$venvPython = Join-Path $venv "Scripts\python.exe"
if (-not (Test-Path $venvPython)) {
    Write-Host "Creo il virtualenv..."
    & $python[0] @($python[1..($python.Length-1)] + @("-m", "venv", $venv))
}

$req = Join-Path $PSScriptRoot "requirements.txt"
& $venvPython -m pip install --upgrade pip
& $venvPython -m pip install -r $req

Copy-Item -Force (Join-Path $PSScriptRoot "worker.py") (Join-Path $InstallRoot "worker.py")
Refresh-Path
function Resolve-ToolPath($Name) {
    $cmd = Get-Command $Name -ErrorAction SilentlyContinue
    if ($cmd -and $cmd.Source) { return $cmd.Source }
    $link = Join-Path $env:LOCALAPPDATA "Microsoft\WinGet\Links\$Name.exe"
    if (Test-Path $link) { return $link }
    return ""
}
$ffmpegPath = Resolve-ToolPath "ffmpeg"
$ffprobePath = Resolve-ToolPath "ffprobe"
$denoPath = Resolve-ToolPath "deno"
if (-not $ffmpegPath) { throw "ffmpeg non trovato dopo l'installazione." }
if (-not $denoPath) { throw "deno non trovato dopo l'installazione." }
$envFile = Join-Path $InstallRoot ".env"
@"
SERVER_URL=$ServerUrl
WORKER_TOKEN=$WorkerToken
FFMPEG_PATH=$ffmpegPath
FFPROBE_PATH=$ffprobePath
DENO_PATH=$denoPath
"@ | Set-Content -Encoding UTF8 -Path $envFile

$runner = Join-Path $InstallRoot "run-worker.cmd"
@"
@echo off
cd /d "$InstallRoot"
"$venvPython" "$InstallRoot\worker.py"
"@ | Set-Content -Encoding ASCII -Path $runner

$action = New-ScheduledTaskAction -Execute $runner -WorkingDirectory $InstallRoot
$trigger = New-ScheduledTaskTrigger -AtLogOn
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero) -Hidden
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited

Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Principal $principal | Out-Null

Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" | Where-Object { $_.CommandLine -like "*ClipForgeWorker*worker.py*" } | ForEach-Object {
    Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
}
Start-ScheduledTask -TaskName $TaskName
Write-Host "Worker installato e avviato. Log: $InstallRoot\worker.log"
