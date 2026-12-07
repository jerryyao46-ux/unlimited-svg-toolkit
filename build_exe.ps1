param(
    [switch]$SkipInstall
)

$ErrorActionPreference = "Stop"
$ReleaseRoot = $PSScriptRoot
$BuildRoot = Join-Path $ReleaseRoot "build"
$VenvDir = Join-Path $BuildRoot ".venv"
$VenvPython = Join-Path $VenvDir "Scripts\python.exe"
$DistDir = Join-Path $ReleaseRoot "dist"

New-Item -ItemType Directory -Force -Path $BuildRoot, $DistDir | Out-Null
$env:PYTHONUTF8 = "1"
$env:PYINSTALLER_CONFIG_DIR = Join-Path $BuildRoot ".pyinstaller-cache"

if (-not (Test-Path -LiteralPath $VenvPython)) {
    python -m venv $VenvDir
    if ($LASTEXITCODE -ne 0) { throw "Failed to create build virtual environment" }
}

if (-not $SkipInstall) {
    & $VenvPython -m pip install --upgrade pip
    if ($LASTEXITCODE -ne 0) { throw "Failed to upgrade pip" }
    & $VenvPython -m pip install -r (Join-Path $ReleaseRoot "requirements-dev.txt")
    if ($LASTEXITCODE -ne 0) { throw "Failed to install build dependencies" }
}

$ToolsDir = Join-Path $ReleaseRoot "ai_svg\tools"
New-Item -ItemType Directory -Force -Path $ToolsDir | Out-Null
$UvExe = & $VenvPython -c "import uv; print(uv.find_uv_bin())"
if ($LASTEXITCODE -ne 0) { throw "uv missing: rerun without -SkipInstall" }
Copy-Item -LiteralPath $UvExe.Trim() -Destination (Join-Path $ToolsDir "uv.exe") -Force
& $VenvPython (Join-Path $ReleaseRoot "scripts\build_assets.py")
if ($LASTEXITCODE -ne 0) { throw "Failed to generate application icon" }

& $VenvPython -m PyInstaller `
    --noconfirm `
    --clean `
    --onefile `
    --name UnlimitedSVG-CLI `
    --distpath $DistDir `
    --workpath (Join-Path $BuildRoot "pyinstaller") `
    --specpath $BuildRoot `
    --icon (Join-Path $BuildRoot "app.ico") `
    --paths $ReleaseRoot `
    --add-data "$ReleaseRoot\ai_svg\palettes\registry.json;ai_svg/palettes" `
    --add-binary "$ToolsDir\uv.exe;ai_svg/tools" `
    --add-data "$BuildRoot\third_party_licenses;third_party_licenses" `
    --collect-submodules ai_svg `
    (Join-Path $ReleaseRoot "run_ai_svg.py")

if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed" }

& $VenvPython -m PyInstaller `
    --noconfirm `
    --clean `
    --onefile `
    --windowed `
    --name UnlimitedSVG `
    --distpath $DistDir `
    --workpath (Join-Path $BuildRoot "pyinstaller") `
    --specpath $BuildRoot `
    --icon (Join-Path $BuildRoot "app.ico") `
    --paths $ReleaseRoot `
    --add-data "$ReleaseRoot\ai_svg\palettes\registry.json;ai_svg/palettes" `
    --add-binary "$ToolsDir\uv.exe;ai_svg/tools" `
    --add-data "$BuildRoot\third_party_licenses;third_party_licenses" `
    --collect-submodules ai_svg `
    (Join-Path $ReleaseRoot "run_ai_svg_gui.py")

if ($LASTEXITCODE -ne 0) { throw "PyInstaller GUI build failed" }

$guiExe = Join-Path $DistDir "UnlimitedSVG.exe"
$cliExe = Join-Path $DistDir "UnlimitedSVG-CLI.exe"
if (-not (Test-Path -LiteralPath $guiExe)) { throw "GUI EXE was not generated: $guiExe" }
if (-not (Test-Path -LiteralPath $cliExe)) { throw "CLI EXE was not generated: $cliExe" }
Write-Host "[DONE] $guiExe" -ForegroundColor Green
Write-Host "[DONE] $cliExe" -ForegroundColor Green
