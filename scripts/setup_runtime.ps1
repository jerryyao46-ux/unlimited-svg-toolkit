param(
    [string]$AssetRoot = "",
    [ValidateSet("github", "hf", "hf-mirror")]
    [string]$Source = "hf",
    [switch]$SkipDownload,
    [switch]$SkipVenv
)
$ErrorActionPreference = "Stop"
$ReleaseRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$env:PYTHONUTF8 = "1"
$setupArgs = @("--setup", "--source", $Source)
if ($AssetRoot) { $setupArgs += @("--asset-root", $AssetRoot) }
if ($SkipDownload) { $setupArgs += "--skip-download" }
if ($SkipVenv) { $setupArgs += "--skip-venv" }
$cliExe = Join-Path $ReleaseRoot "dist\UnlimitedSVG-CLI.exe"
if (Test-Path -LiteralPath $cliExe) {
    & $cliExe @setupArgs
} else {
    & python (Join-Path $ReleaseRoot "run_ai_svg.py") @setupArgs
}
if ($LASTEXITCODE -ne 0) { throw "Runtime setup did not complete. Partial model downloads are retained for resume." }
