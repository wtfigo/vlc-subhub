# SubHub uninstaller.
# Easy way: Start menu > SubHub > Uninstall SubHub, or double-click "Uninstall SubHub.cmd".
#   powershell -ExecutionPolicy Bypass -File .\uninstall.ps1 [-RemoveKeys] [-Quiet]
#
#   -RemoveKeys  also delete your saved keys and settings, no question.
#   -Quiet       ask no questions (keys and settings are kept unless -RemoveKeys).
#
# SECURITY: removes only SubHub files in your user profile. ffmpeg, ffsubsync
# and Python stay installed (other programs can use them).

param([switch]$RemoveKeys, [switch]$Quiet)

$ErrorActionPreference = "Stop"
$dest = Join-Path $env:APPDATA "vlc\lua\extensions"
$sub  = Join-Path $dest "subhub"
$data = Join-Path $sub "data"

Write-Host "SubHub uninstaller" -ForegroundColor Cyan
if (-not (Test-Path $sub) -and -not (Test-Path (Join-Path $dest "subhub.lua"))) {
    Write-Host "SubHub is not installed."
    exit 0
}

# Stop the background helper.
if (Test-Path (Join-Path $data "helper.alive")) {
    New-Item -ItemType Directory -Force -Path (Join-Path $data "queue") | Out-Null
    New-Item -ItemType File -Force -Path (Join-Path $data "queue\stop") | Out-Null
    Start-Sleep -Seconds 2
}

$removeKeys = $RemoveKeys
if (-not $removeKeys -and -not $Quiet) {
    $a = Read-Host "Also delete your saved keys and settings (services.json, prefs, glossary)? [y/N]"
    $removeKeys = ($a -match '^(y|yes|כ|כן)$')
}

Remove-Item (Join-Path $dest "subhub.lua") -Force -ErrorAction SilentlyContinue
if ($removeKeys) {
    # Overwrite the encrypted keys file before deleting the folder.
    $svc = Join-Path $sub "services.json"
    if (Test-Path $svc) { Set-Content -Path $svc -Value "{}" -Encoding UTF8 }
    Remove-Item $sub -Recurse -Force -ErrorAction SilentlyContinue
    Write-Host "Removed SubHub, your keys and your settings." -ForegroundColor Green
} else {
    $keep = "services.json", "data\prefs.txt", "data\glossary.txt"
    Get-ChildItem $sub -Recurse -File | Where-Object {
        $rel = $_.FullName.Substring($sub.Length + 1)
        -not ($keep -contains $rel)
    } | Remove-Item -Force -ErrorAction SilentlyContinue
    Write-Host "Removed SubHub. Your keys and settings are kept in $sub" -ForegroundColor Green
}

Remove-Item (Join-Path ([Environment]::GetFolderPath("Startup")) "SubHub helper.lnk") -Force -ErrorAction SilentlyContinue
$menu = Join-Path ([Environment]::GetFolderPath("Programs")) "SubHub"
Remove-Item $menu -Recurse -Force -ErrorAction SilentlyContinue
Write-Host "Restart VLC to finish."
