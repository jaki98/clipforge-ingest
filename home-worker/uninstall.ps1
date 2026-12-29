#Requires -Version 5.1
param(
    [string]$InstallRoot = $(Join-Path $env:LOCALAPPDATA "ClipForgeWorker")
)

$ErrorActionPreference = "Stop"
$TaskName = "ClipForgeHomeWorker"

Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue

Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" | Where-Object { $_.CommandLine -like "*ClipForgeWorker*worker.py*" } | ForEach-Object {
    Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
}

if (Test-Path $InstallRoot) {
    Remove-Item -Recurse -Force $InstallRoot
}
Write-Host "Worker ClipForge rimosso."
