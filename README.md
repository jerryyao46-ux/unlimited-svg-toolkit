# Unlimited-SVG Toolkit

一个可移植的 AI 图片转 SVG 工具：输入 PNG/JPG/WebP，输出干净、分层、可编辑的 SVG，并可生成原图/矢量对比图、套用 46 套内置色板、导出机制图素材。

底层推理基于百度开源 [Unlimited-SVG](https://github.com/baidu/Unlimited-SVG)（MIT）。本项目提供 Windows EXE、Python CLI、便携路径解析、SVG 清洗修复和配色重映射。

## 功能

- 2048×2048 官方规范预处理：EXIF 旋转、透明通道铺白、灰底居中补边。
- 推理后自动去除灰边并恢复原图比例 `viewBox`。
- 自动提取和修复截断的 SVG，规范中英文字体栈。
- 内置 46 套色板，支持 `P01`、`D01`、`C01` 等 ID。
- 生成原图与矢量化结果的并排验收 PNG。
- 支持 `hf`、`vllm`、`remote` 三种主要后端；`vtracer` 作为可选 CPU 兜底。
- 所有运行时路径均相对 EXE、配置文件或环境变量解析。

## Windows EXE

发布页提供 `UnlimitedSVG.exe`。模型权重不包含在 EXE 中，需要单独准备运行时。

```powershell
# 查看帮助
.\UnlimitedSVG.exe --help

# 查看版本与便携环境体检
.\UnlimitedSVG.exe --version
.\UnlimitedSVG.exe --doctor

# 使用本地 HF 运行时
.\UnlimitedSVG.exe input.png -o output.svg --backend hf --compare-png compare.png --json

# 使用 OpenAI 兼容服务
$env:UNLIMITED_SVG_API_BASE = "http://127.0.0.1:10000/v1"
.\UnlimitedSVG.exe input.png -o output.svg --backend remote

# 套用内置色板
.\UnlimitedSVG.exe input.png -o output_p01.svg --backend hf --palette P01
```

## 便携路径

EXE 会按以下顺序查找 Unlimited-SVG 运行时：

1. 环境变量 `UNLIMITED_SVG_ROOT`。
2. EXE 同目录的 `unlimited_svg_config.json`。
3. `<EXE目录>\runtime\Unlimited-SVG`。
4. `<EXE目录>\Unlimited-SVG`。
5. `%LOCALAPPDATA%\Unlimited-SVG`。
6. 当前工作目录下的 `runtime\Unlimited-SVG` 或 `_assets\Unlimited-SVG`。

运行时目录应包含：

```text
Unlimited-SVG/
├── .venv-svg-hf/
└── model/
```

可复制 `unlimited_svg_config.example.json` 为 `unlimited_svg_config.json`，按需修改相对路径。

机制图素材默认导出到 `<EXE目录>\mechanism_assets\ai_vectorized\`，也可通过 `UNLIMITED_SVG_MECHANISM_ROOT` 覆盖。

## 本地部署模型运行时

```powershell
powershell -ExecutionPolicy Bypass -File scripts/setup_runtime.ps1
```

默认安装到发布目录的 `runtime\Unlimited-SVG`，不写入系统 Python，也不依赖任何用户主目录硬编码。

## Python 开发

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m ai_svg.cli --help
```

## 构建 EXE

```powershell
powershell -ExecutionPolicy Bypass -File build_exe.ps1
```

输出：`dist\UnlimitedSVG.exe`。

## 验证样例

`sample/` 包含一张真实推理样图、生成的 SVG 和并排验收图。本次验证环境为 RTX 3090、HF BF16 后端，输出 XML 合法、灰边裁剪生效、文字保持可编辑。

## License

本项目代码采用 MIT License，见 `LICENSE`。Unlimited-SVG 上游许可见 `LICENSE-Unlimited-SVG.txt`，致谢见 `NOTICE.md`。
