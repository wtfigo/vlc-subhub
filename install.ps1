# SubHub installer for VLC on Windows.
#
# Easy way: double-click "Install SubHub.cmd" in this folder.
# PowerShell way:
#   powershell -ExecutionPolicy Bypass -File .\install.ps1 [-WithSync] [-Quiet]
#
#   -WithSync  also install the auto-sync tools (ffmpeg + ffsubsync), no question.
#   -Quiet     ask no questions. Download nothing that you did not ask for.
#
# Run it again to update SubHub. Your keys and settings are kept.
#
# SECURITY:
# - No admin rights are needed. Everything goes to your user profile.
# - The script downloads something only after you say yes (or use -WithSync):
#   Python and ffmpeg through winget (official Microsoft package manager),
#   ffsubsync through pip (PyPI).
# - Your keys stay in subhub\services.json, encrypted for your Windows user.

param([switch]$WithSync, [switch]$Quiet)

$ErrorActionPreference = "Stop"
$src  = if ($PSScriptRoot) { $PSScriptRoot } else { (Get-Location).Path }
$dest = Join-Path $env:APPDATA "vlc\lua\extensions"
$sub  = Join-Path $dest "subhub"
$data = Join-Path $sub "data"

function Step($text) { Write-Host ""; Write-Host "== $text" -ForegroundColor Cyan }
function Ok($text)   { Write-Host "   OK  $text" -ForegroundColor Green }
function Warn($text) { Write-Host "   !   $text" -ForegroundColor Yellow }
function Ask($question) {
    if ($Quiet) { return $false }
    $a = Read-Host "   ?   $question [y/N]"
    return ($a -match '^(y|yes|כ|כן)$')
}
function Has-Winget { return [bool](Get-Command winget -ErrorAction SilentlyContinue) }

function Find-Python {
    $py = $null
    try { $py = (& py -3 -c "import sys; print(sys.executable)" 2>$null) } catch {}
    if (-not $py) {
        $cmd = Get-Command python -ErrorAction SilentlyContinue
        if ($cmd -and $cmd.Source -notlike "*WindowsApps*") { $py = $cmd.Source }
    }
    if (-not $py) {
        $guess = Get-ChildItem "$env:LOCALAPPDATA\Programs\Python\Python3*\python.exe" -ErrorAction SilentlyContinue |
                 Sort-Object FullName -Descending | Select-Object -First 1
        if ($guess) { $py = $guess.FullName }
    }
    if ($py) {
        $py = ([string]($py | Select-Object -Last 1)).Trim()
        $ok = & $py -c "import sys; print(sys.version_info >= (3, 8))" 2>$null
        if ($ok -eq "True") { return $py }
    }
    return $null
}

Write-Host "SubHub installer" -ForegroundColor Cyan
Write-Host "Source folder: $src"

# 1. Files of this package -------------------------------------------------
Step "Check the package"
$files = "subhub.lua", "subhub\subhub.py", "subhub\subhub_config.py", "subhub\subhub_settings.py", "VERSION", "uninstall.ps1"
foreach ($f in $files) {
    if (-not (Test-Path (Join-Path $src $f))) {
        throw "File '$f' is missing in '$src'. Unzip the full SubHub package and run the installer from its folder."
    }
}
$version = (Get-Content (Join-Path $src "VERSION") -First 1).Trim()
Ok "SubHub $version"

# 2. VLC --------------------------------------------------------------------
Step "Check VLC"
$vlc = @("$env:ProgramFiles\VideoLAN\VLC\vlc.exe", "${env:ProgramFiles(x86)}\VideoLAN\VLC\vlc.exe") |
       Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1
if ($vlc) { Ok "VLC found: $vlc" } else { Warn "VLC was not found in Program Files. SubHub needs VLC 3." }
if (Get-Process vlc -ErrorAction SilentlyContinue) {
    Warn "VLC is open. Close VLC before you use the new version (or use Tools > Plugins and extensions > Reload extensions)."
}

# 3. Python -----------------------------------------------------------------
Step "Check Python 3.8+"
$py = Find-Python
if (-not $py) {
    Warn "Python 3.8+ was not found."
    if ((Has-Winget) -and (Ask "Install Python 3.12 now with winget (about 30 MB, for your user only)?")) {
        winget install -e --id Python.Python.3.12 --scope user --accept-package-agreements --accept-source-agreements
        $py = Find-Python
    }
}
if ($py) { Ok "Python: $py" }
else { Warn "Install Python from https://www.python.org/downloads/ and run this installer again." }

# 4. Stop the old background helper ----------------------------------------
Step "Install files"
New-Item -ItemType Directory -Force -Path (Join-Path $data "queue") | Out-Null
$alive = Join-Path $data "helper.alive"
if (Test-Path $alive) {
    New-Item -ItemType File -Force -Path (Join-Path $data "queue\stop") | Out-Null
    Start-Sleep -Seconds 2
    Remove-Item (Join-Path $data "queue\stop") -ErrorAction SilentlyContinue
}

# 5. Copy -------------------------------------------------------------------
Copy-Item (Join-Path $src "subhub.lua") $dest -Force
foreach ($f in "subhub.py", "subhub_config.py", "subhub_settings.py", "subhub_backup.py") {
    Copy-Item (Join-Path $src "subhub\$f") $sub -Force
}
Copy-Item (Join-Path $src "VERSION") $sub -Force
Copy-Item (Join-Path $src "uninstall.ps1") $sub -Force
Copy-Item (Join-Path $src "subhub\autostart.ps1") $sub -Force
Remove-Item (Join-Path $sub "__pycache__") -Recurse -Force -ErrorAction SilentlyContinue
if ($py) { Set-Content -Path (Join-Path $sub "python_path.txt") -Value $py -Encoding ASCII }
# The update check compares this folder's VERSION with the installed one.
Set-Content -Path (Join-Path $data "install_source.txt") -Value $src -Encoding UTF8
Ok "Installed to $dest"

# 6. Optional: auto-sync tools ----------------------------------------------
Step "Auto-sync tools (optional)"
$ffmpeg = (Get-Command ffmpeg -ErrorAction SilentlyContinue)
$hasFfs = $false
if ($py) { $hasFfs = ((& $py -c "import importlib.util as u; print(u.find_spec('ffsubsync') is not None)" 2>$null) -eq "True") }
if ($ffmpeg -and $hasFfs) {
    Ok "ffmpeg and ffsubsync are installed"
} elseif ($WithSync -or (Ask "Install the tools for 'Sync to audio' (ffmpeg + ffsubsync, about 150 MB)?")) {
    if (-not $ffmpeg) {
        if (Get-Command scoop -ErrorAction SilentlyContinue) { scoop install ffmpeg }
        elseif (Has-Winget) { winget install -e --id Gyan.FFmpeg --scope user --accept-package-agreements --accept-source-agreements }
        else { Warn "Install ffmpeg yourself (https://ffmpeg.org) and add it to PATH." }
    }
    if ($py -and -not $hasFfs) { & $py -m pip install --user --upgrade ffsubsync }
    Ok "Done. Restart VLC so that it sees the new PATH."
} else {
    Ok "Skipped. 'Sync to audio' will tell you what is missing. Run the installer again with -WithSync later."
}

# 6b. Optional: backup with keys ------------------------------------------
if ($py) {
    $hasCrypto = ((& $py -c "import importlib.util as u; print(u.find_spec('cryptography') is not None)" 2>$null) -eq "True")
    if ($hasCrypto) {
        Ok "cryptography is installed (Settings > Backup with keys)"
    } elseif ($WithSync -or (Ask "Install 'cryptography' for Settings > Backup with keys (about 4 MB)?")) {
        & $py -m pip install --user --upgrade cryptography
    } else {
        Ok "Skipped. Settings > Backup offers to install it when needed."
    }
}

# 7. Start menu shortcuts ---------------------------------------------------
Step "Start menu"
try {
    $menu = Join-Path ([Environment]::GetFolderPath("Programs")) "SubHub"
    New-Item -ItemType Directory -Force -Path $menu | Out-Null
    $shell = New-Object -ComObject WScript.Shell
    if ($py) {
        $pyw = $py -replace 'python\.exe$', 'pythonw.exe'
        if (-not (Test-Path $pyw)) { $pyw = $py }
        $lnk = $shell.CreateShortcut((Join-Path $menu "SubHub Settings.lnk"))
        $lnk.TargetPath = $pyw
        $lnk.Arguments = '"' + (Join-Path $sub "subhub_settings.py") + '"'
        $lnk.WorkingDirectory = $sub
        $lnk.Description = "SubHub subtitle services and keys"
        $lnk.Save()
    }
    $un = $shell.CreateShortcut((Join-Path $menu "Uninstall SubHub.lnk"))
    $un.TargetPath = "powershell.exe"
    $un.Arguments = '-NoProfile -ExecutionPolicy Bypass -File "' + (Join-Path $sub "uninstall.ps1") + '"'
    $un.Save()
    Ok "Start menu > SubHub (Settings, Uninstall)"
} catch {
    Warn "Could not create the Start menu shortcuts. SubHub works without them."
}

# 8. Background helper at sign-in (no black window in VLC) ------------------
Step "Background helper"
if ($py) {
    try {
        & (Join-Path $sub "autostart.ps1")
    } catch {
        Warn "Could not turn on the background helper: $($_.Exception.Message). VLC starts it when needed (a black window shows for a moment)."
    }
} else {
    Warn "Skipped: Python is missing."
}

# 9. Done -------------------------------------------------------------------
Step "Done"
Write-Host "   1. Restart VLC."
Write-Host "   2. Open View > SubHub - subtitle search."
Write-Host "   3. Click Settings... (or Start menu > SubHub Settings) and add your keys."
if (Test-Path (Join-Path $sub ".env")) {
    Warn "An old .env file with plain-text keys is in $sub. Open Settings and click 'Delete .env'."
}
