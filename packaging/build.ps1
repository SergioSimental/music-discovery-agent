<#
Builds Music Scout for Windows:  dist\MusicScout-Setup-<version>.exe  (and the app itself in dist\Music Scout\)

    powershell -ExecutionPolicy Bypass -File packaging\build.ps1
    powershell -ExecutionPolicy Bypass -File packaging\build.ps1 -SkipTests     # when you've just run them

Run it from anywhere; it works in the project folder. It needs:
  - Python with the project's packages: the project's .venv is used if there is one.
  - Inno Setup 7 (or 6), for the installer: https://jrsoftware.org/isdl.php (the free download; the default options).
PyInstaller is installed into that Python from packaging\requirements-build.txt.

The version comes from music_scout\version.py, so the app, the installer and the release always agree.
GitHub Actions runs this same script when you push a tag like v1.0.0 (.github\workflows\release.yml).
#>
param([switch]$SkipTests)
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

$python = if (Test-Path ".venv\Scripts\python.exe") { (Resolve-Path ".venv\Scripts\python.exe").Path } else { "python" }
$version = (& $python -c "from music_scout.version import VERSION; print(VERSION)").Trim()
if ($LASTEXITCODE -or -not $version) { throw "Couldn't read the version from music_scout\version.py." }
Write-Host "Building Music Scout $version with $python" -ForegroundColor Cyan

function Find-Iscc {
    # Inno Setup 7 or 6, installed for all users or just you (either choice in its installer works).
    $candidates = @((Get-Command iscc.exe -ErrorAction SilentlyContinue).Source)
    foreach ($v in "7", "6") {
        $candidates += "$env:ProgramFiles\Inno Setup $v\ISCC.exe",
                       "${env:ProgramFiles(x86)}\Inno Setup $v\ISCC.exe",
                       "$env:LOCALAPPDATA\Programs\Inno Setup $v\ISCC.exe"
    }
    foreach ($c in $candidates) { if ($c -and (Test-Path $c)) { return $c } }
    throw "Inno Setup isn't installed. Get it from https://jrsoftware.org/isdl.php, then run this again."
}
$iscc = Find-Iscc   # checked first, so a long build doesn't end in "not installed"

Write-Host "1/5 Packages" -ForegroundColor Cyan
& $python -m pip install --quiet --disable-pip-version-check -r requirements.txt -r packaging\requirements-build.txt
if ($LASTEXITCODE) { throw "Couldn't install the packages." }

if (-not $SkipTests) {
    Write-Host "2/5 Tests" -ForegroundColor Cyan
    & $python -m pytest -q
    if ($LASTEXITCODE) { throw "Tests failed, so nothing was built." }
} else {
    Write-Host "2/5 Tests skipped" -ForegroundColor Yellow
}

Write-Host "3/5 The app (PyInstaller)" -ForegroundColor Cyan
& $python packaging\make_icon.py
if ($LASTEXITCODE) { throw "Couldn't draw the icon." }
Remove-Item -Recurse -Force "dist\Music Scout", "build" -ErrorAction SilentlyContinue
& $python -m PyInstaller --noconfirm --clean --log-level WARN --distpath dist --workpath build packaging\music_scout.spec
if ($LASTEXITCODE) { throw "PyInstaller failed." }

Write-Host "4/5 Checking the built app starts" -ForegroundColor Cyan
$exe = Join-Path $root "dist\Music Scout\Music Scout.exe"
$check = Start-Process -FilePath $exe -ArgumentList "--self-check" -Wait -PassThru -WindowStyle Hidden
if ($check.ExitCode -ne 0) {
    throw "The built app failed its self-check (exit code $($check.ExitCode)). Run `"$exe`" --self-check from a terminal to see why."
}

Write-Host "5/5 The installer (Inno Setup)" -ForegroundColor Cyan
Write-Host "    using $iscc"
& $iscc /Q "/DAppVersion=$version" packaging\installer.iss
if ($LASTEXITCODE) { throw "Inno Setup failed." }

$setup = Join-Path $root "dist\MusicScout-Setup-$version.exe"
$size = [math]::Round((Get-Item $setup).Length / 1MB, 1)
$hash = (Get-FileHash $setup -Algorithm SHA256).Hash
Write-Host ""
Write-Host "Done: $setup ($size MB)" -ForegroundColor Green
Write-Host "SHA-256: $hash"
