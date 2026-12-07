param(
    [string]$AssetRoot = "",
    [ValidateSet("modelscope", "hf", "hf-mirror")]
    [string]$Source = "modelscope",
    [string]$HfMirror = "",
    [switch]$SkipDownload
)

$ErrorActionPreference = "Stop"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$ReleaseRoot = (Resolve-Path (Join-Path $ScriptDir "..")).Path

if (-not $AssetRoot) {
    $AssetRoot = Join-Path $ReleaseRoot "runtime\Unlimited-SVG"
}
New-Item -ItemType Directory -Force -Path $AssetRoot | Out-Null

Write-Host "=== Unlimited-SVG Windows 隔离运行时一键部署 ===" -ForegroundColor Cyan
Write-Host "资产根目录: $AssetRoot"

# 1. 确保 uv 可用（统一通过 python -m uv 调用，规避 Windows Scripts PATH 缺失）
$hasUv = $false
try {
    & python -m uv --version | Out-Null
    if ($LASTEXITCODE -eq 0) { $hasUv = $true }
} catch {}
if (-not $hasUv) {
    Write-Host "[1/3] 安装 uv..."
    & python -m pip install -q uv
    if ($LASTEXITCODE -ne 0) { throw "安装 uv 失败" }
}

# 2. 创建独立 Python 3.12 虚拟环境（不干扰系统 Python）
$VenvDir = Join-Path $AssetRoot ".venv-svg-hf"
$VenvPy = Join-Path $VenvDir "Scripts\python.exe"
if (-not (Test-Path -LiteralPath $VenvPy)) {
    Write-Host "[2/3] 创建 Python 3.12 隔离环境并安装 PyTorch CUDA + transformers==4.46.3..."
    & python -m uv venv $VenvDir --python 3.12
    if ($LASTEXITCODE -ne 0) { throw "创建 Python 3.12 虚拟环境失败" }
    & python -m uv pip install --python $VenvPy `
        --index-url https://download.pytorch.org/whl/cu124 `
        torch==2.6.0 torchvision==0.21.0
    if ($LASTEXITCODE -ne 0) { throw "安装 PyTorch CUDA 失败" }
    & python -m uv pip install --python $VenvPy `
        transformers==4.46.3 tokenizers==0.20.3 safetensors==0.5.3 `
        pillow einops addict easydict accelerate "huggingface_hub[hf_xet]" requests
    if ($LASTEXITCODE -ne 0) { throw "安装 Transformers 依赖失败" }
} else {
    Write-Host "[2/3] 隔离环境已存在: $VenvPy"
}

# 3. 下载 baidu/Unlimited-SVG 权重 (~6.7 GB，支持 ModelScope 国内官方直连 / HuggingFace 断点续传)
$ModelDir = Join-Path $AssetRoot "model"
if (-not $SkipDownload) {
    if ($HfMirror) {
        $Source = "hf-mirror"
    }
    Write-Host "[3/3] 下载 baidu/Unlimited-SVG 权重至 $ModelDir (源=$Source) ..."
    $ok = $false
    if ($Source -eq "modelscope") {
        & python -m uv pip install --python $VenvPy -q modelscope
        for ($attempt = 1; $attempt -le 5; $attempt++) {
            & $VenvPy -c "from modelscope.hub.snapshot_download import snapshot_download; snapshot_download('baidu/Unlimited-SVG', local_dir=r'$ModelDir')"
            if ($LASTEXITCODE -eq 0) { $ok = $true; break }
            Write-Host "  [重试 $attempt/5] ModelScope 下载中断，断点续传中..." -ForegroundColor Yellow
            Start-Sleep -Seconds 3
        }
    } else {
        $env:HF_HUB_DISABLE_XET = "1"
        if ($Source -eq "hf-mirror") {
            $env:HF_ENDPOINT = if ($HfMirror) { $HfMirror } else { "https://hf-mirror.com" }
        }
        for ($attempt = 1; $attempt -le 5; $attempt++) {
            & $VenvPy -c "from huggingface_hub import snapshot_download; snapshot_download('baidu/Unlimited-SVG', local_dir=r'$ModelDir')"
            if ($LASTEXITCODE -eq 0) { $ok = $true; break }
            Write-Host "  [重试 $attempt/5] HuggingFace 下载中断，断点续传中..." -ForegroundColor Yellow
            Start-Sleep -Seconds 3
        }
    }
    if (-not $ok) { throw "下载 baidu/Unlimited-SVG 权重失败，请切换 -Source modelscope 或 -Source hf" }
}

Write-Host "[DONE] 部署完成！运行 `python scripts/doctor.py` 验证状态。" -ForegroundColor Green
