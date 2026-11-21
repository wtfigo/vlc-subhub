# SubHub installer for VLC on Windows.
# Copies the extension to %APPDATA%\vlc\lua\extensions and finds Python 3.
# Run from the folder of this file:
#   powershell -ExecutionPolicy Bypass -File .\install.ps1
# SECURITY: the script does not download anything and does not need admin rights.

$ErrorActionPreference = "Stop"
# $PSScriptRoot is empty when the code is pasted into the console. Then use the current folder.
$src  = if ($PSScriptRoot) { $PSScriptRoot } else { (Get-Location).Path }
$dest = Join-Path $env:APPDATA "vlc\lua\extensions"
$sub  = Join-Path $dest "subhub"

foreach ($f in "subhub.lua", "subhub\subhub.py", "subhub\subhub_config.py", "subhub\subhub_settings.py") {
    if (-not (Test-Path (Join-Path $src $f))) {
        throw "File '$f' was not found in '$src'. Open PowerShell in the unzipped vlc-subhub folder and run .\install.ps1"
    }
}

New-Item -ItemType Directory -Force -Path (Join-Path $sub "data") | Out-Null
Copy-Item (Join-Path $src "subhub.lua")        $dest -Force
Copy-Item (Join-Path $src "subhub\subhub.py")          $sub -Force
Copy-Item (Join-Path $src "subhub\subhub_config.py")   $sub -Force
Copy-Item (Join-Path $src "subhub\subhub_settings.py") $sub -Force

# Find a real Python 3.8+ (not the Microsoft Store alias in WindowsApps).
$py = $null
try { $py = (& py -3 -c "import sys; print(sys.executable)" 2>$null) } catch {}
if (-not $py) {
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd -and $cmd.Source -notlike "*WindowsApps*") { $py = $cmd.Source }
}
if ($py) {
    $py = ([string]($py | Select-Object -Last 1)).Trim()
    $ok = & $py -c "import sys; print(sys.version_info >= (3, 8))"
    if ($ok -ne "True") { $py = $null }
}

if ($py) {
    Set-Content -Path (Join-Path $sub "python_path.txt") -Value $py -Encoding ASCII
    Write-Host "Python: $py" -ForegroundColor Green
} else {
    Write-Warning "Python 3.8+ was not found. Install it from python.org, then run this script again."
}

Write-Host ""
Write-Host "Done. Restart VLC, open View > SubHub - subtitle search, then click Settings..." -ForegroundColor Green
Write-Host "to add your sites, users, passwords and API keys (stored encrypted)." -ForegroundColor Green
