# SubHub background helper: start it hidden at Windows sign-in.
#   powershell -NoProfile -ExecutionPolicy Bypass -File .\autostart.ps1            (turn on + start now)
#   powershell -NoProfile -ExecutionPolicy Bypass -File .\autostart.ps1 -Disable   (turn off + stop)
#
# Why: VLC can start programs only through cmd.exe, and cmd.exe shows a black
# window for a moment. A helper that is already running needs no start from VLC.
# The helper uses pythonw.exe (no window), opens no network port, and waits for
# request files in subhub\data\queue.
#
# SECURITY: writes one shortcut in your own Startup folder. No admin rights,
# no downloads, no scheduled task.

param([switch]$Disable)

$ErrorActionPreference = "Stop"
$sub     = $PSScriptRoot
$data    = Join-Path $sub "data"
$script  = Join-Path $sub "subhub.py"
$startup = [Environment]::GetFolderPath("Startup")
$lnkPath = Join-Path $startup "SubHub helper.lnk"

function Stop-Helper {
    if (Test-Path (Join-Path $data "helper.alive")) {
        New-Item -ItemType Directory -Force -Path (Join-Path $data "queue") | Out-Null
        New-Item -ItemType File -Force -Path (Join-Path $data "queue\stop") | Out-Null
        for ($i = 0; $i -lt 30 -and (Test-Path (Join-Path $data "helper.alive")); $i++) { Start-Sleep -Milliseconds 200 }
        Remove-Item (Join-Path $data "queue\stop") -ErrorAction SilentlyContinue
    }
}

if ($Disable) {
    Remove-Item $lnkPath -Force -ErrorAction SilentlyContinue
    Stop-Helper
    Write-Host "SubHub helper: autostart is off. VLC starts the helper when it needs it." -ForegroundColor Green
    exit 0
}

# SubHub.exe (from SubHub-Setup.exe) needs no Python. Otherwise use pythonw.exe.
$exe = Join-Path $sub "bin\SubHub.exe"
if (Test-Path $exe) {
    $target = $exe
    $argList = @('--serve', '--resident')
} else {
    $pyFile = Join-Path $sub "python_path.txt"
    if (-not (Test-Path $pyFile)) { throw "python_path.txt is missing. Run the SubHub installer first." }
    $py = (Get-Content $pyFile -TotalCount 1).Trim()
    $pyw = $py -replace 'python\.exe$', 'pythonw.exe'
    if (-not (Test-Path $pyw)) { throw "pythonw.exe was not found next to $py. Without it a window stays open." }
    if (-not (Test-Path $script)) { throw "subhub.py was not found in $sub" }
    $target = $pyw
    $argList = @('"' + $script + '"', '--serve', '--resident')
}

$shell = New-Object -ComObject WScript.Shell
$lnk = $shell.CreateShortcut($lnkPath)
$lnk.TargetPath = $target
$lnk.Arguments = ($argList -join ' ')
$lnk.WorkingDirectory = $sub
$lnk.WindowStyle = 7
$lnk.Description = "SubHub subtitle helper for VLC (no window)"
$lnk.Save()

# Restart the helper now, in resident mode.
Stop-Helper
Start-Process -FilePath $target -ArgumentList $argList -WorkingDirectory $sub -WindowStyle Hidden
for ($i = 0; $i -lt 25 -and -not (Test-Path (Join-Path $data "helper.alive")); $i++) { Start-Sleep -Milliseconds 200 }
if (Test-Path (Join-Path $data "helper.alive")) {
    Write-Host "SubHub helper: on. It starts hidden at sign-in. VLC shows no black window." -ForegroundColor Green
} else {
    Write-Host "SubHub helper: the shortcut is ready, but the helper did not answer in 5 s. See subhub\data\subhub.log." -ForegroundColor Yellow
}
