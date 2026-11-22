# Build SubHub.exe (PyInstaller) and, with -Setup, SubHub-Setup-<version>.exe (Inno Setup 6).
#   powershell -NoProfile -ExecutionPolicy Bypass -File installer\build.ps1 [-Setup]
# Needs: Python 3.12 with pyinstaller and cryptography; for -Setup: Inno Setup 6 (ISCC.exe).
# Used by GitHub Actions too, so the local build and the release build are the same.
#
# SECURITY: builds only from the files in this repository; downloads nothing.

param([switch]$Setup)

$ErrorActionPreference = "Continue"   # native tools write to stderr; exit codes are checked
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
$ver = (Get-Content (Join-Path $root "VERSION") -TotalCount 1).Trim()
if ($ver -notmatch '^\d+\.\d+\.\d+$') { Write-Host "VERSION '$ver' is not valid" -ForegroundColor Red; exit 1 }

Remove-Item build -Recurse -Force -ErrorAction SilentlyContinue
python -m PyInstaller --noconfirm --clean --windowed --name SubHub `
    --paths subhub --hidden-import subhub_backup --hidden-import subhub_settings `
    --distpath build\dist --workpath build\work --specpath build subhub\subhub_app.py
if ($LASTEXITCODE -ne 0) { Write-Host "PyInstaller failed" -ForegroundColor Red; exit 1 }

# Self-test in the real layout: <stage>\subhub\bin\SubHub.exe
$stage = Join-Path $root "build\stage\subhub"
New-Item -ItemType Directory -Force -Path (Join-Path $stage "bin") | Out-Null
Copy-Item "build\dist\SubHub\*" (Join-Path $stage "bin") -Recurse -Force
$out = Join-Path $root "build\selftest.json"
Start-Process -FilePath (Join-Path $stage "bin\SubHub.exe") -ArgumentList @("--selftest", "`"$out`"") -Wait -WindowStyle Hidden
if (-not (Test-Path $out)) { Write-Host "Self-test wrote no result" -ForegroundColor Red; exit 1 }
$st = Get-Content $out -Raw | ConvertFrom-Json
Write-Host "Self-test: $(Get-Content $out -Raw)"
if ($st.version -ne $ver -or -not $st.frozen -or -not $st.app_dir_ok -or -not $st.crypto -or -not $st.tkinter -or -not $st.ssl) {
    Write-Host "Self-test failed" -ForegroundColor Red; exit 1
}
Write-Host "OK: build\dist\SubHub\SubHub.exe ($ver)" -ForegroundColor Green

if ($Setup) {
    $iscc = @("${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe", "$env:ProgramFiles\Inno Setup 6\ISCC.exe",
              "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe") | Where-Object { Test-Path $_ } | Select-Object -First 1
    if (-not $iscc) { Write-Host "Inno Setup 6 was not found (winget install JRSoftware.InnoSetup)" -ForegroundColor Red; exit 1 }
    & $iscc "/DAppVersion=$ver" "installer\SubHub.iss"
    if ($LASTEXITCODE -ne 0) { Write-Host "Inno Setup failed" -ForegroundColor Red; exit 1 }
    $setupExe = Join-Path $root "build\SubHub-Setup-$ver.exe"
    $hash = (Get-FileHash $setupExe -Algorithm SHA256).Hash.ToLower()
    Set-Content -Path "$setupExe.sha256" -Value "$hash  SubHub-Setup-$ver.exe" -Encoding ASCII
    Write-Host "OK: $setupExe" -ForegroundColor Green
}
