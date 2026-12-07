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

if (-not (Test-Path -LiteralPath $VenvPython)) {
    python -m venv $VenvDir
    if ($LASTEXITCODE -ne 0) { throw "创建打包虚拟环境失败" }
}

if (-not $SkipInstall) {
    & $VenvPython -m pip install --upgrade pip
    if ($LASTEXITCODE -ne 0) { throw "升级 pip 失败" }
    & $VenvPython -m pip install -r (Join-Path $ReleaseRoot "requirements-dev.txt")
    if ($LASTEXITCODE -ne 0) { throw "安装打包依赖失败" }
}

& $VenvPython -m PyInstaller `
    --noconfirm `
    --clean `
    --onefile `
    --name UnlimitedSVG `
    --paths $ReleaseRoot `
    --add-data "$ReleaseRoot\ai_svg\palettes\registry.json;ai_svg/palettes" `
    --collect-submodules ai_svg `
    (Join-Path $ReleaseRoot "run_ai_svg.py")

if ($LASTEXITCODE -ne 0) { throw "PyInstaller 打包失败" }

$exe = Join-Path $DistDir "UnlimitedSVG.exe"
if (-not (Test-Path -LiteralPath $exe)) { throw "未生成 EXE: $exe" }
Write-Host "[DONE] $exe" -ForegroundColor Green
