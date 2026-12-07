# Unlimited-SVG Toolkit

**双击即用的 Windows 图片转 SVG 桌面工具。** 选择图片、预览结果、导出可编辑 SVG；模型在应用内按需下载，不在安装/首次启动时强制下载。

[下载最新版](https://github.com/jerryyao46-ux/unlimited-svg-toolkit/releases/latest) · [百度 Unlimited-SVG](https://github.com/baidu/Unlimited-SVG) · [验证样例](sample/)

## 使用方式

1. 下载 `UnlimitedSVG.exe` 并放在自己的工具文件夹中，双击打开图形界面。无需预装 Python。
2. 程序在后台扫描模型、推理环境和 GPU。缺少重资产时进入「模型与下载」页；已有资源可直接选择目录使用。
3. 点击下载按钮后才联网准备资源。模型从所选平台直达你的电脑，不经过项目作者的电脑或个人服务器。
4. 准备完成后，选择 PNG/JPG/WebP 图片，设置输出位置，点击「开始转换」。可查看原图/结果预览，打开 SVG 或并排对比 PNG。

`UnlimitedSVG-CLI.exe` 是另附的命令行版；日常双击使用 **UnlimitedSVG.exe**。

## 下载与恢复

- 默认从 **Hugging Face 的百度官方模型仓库**下载；也可选择 **GitHub 第三方镜像**或 HF 镜像，界面会标明来源。
- 模型文件约 **6.7 GB**，另需下载 Python、PyTorch CUDA 与推理依赖；建议保留 **25 GB** 空闲磁盘空间。
- 模型下载支持 HTTP Range 断点续传、暂停/继续、跨次启动恢复；`.part` 与下载状态保存在所选资产目录。
- 网络断开、超时、429 或临时服务器错误会限次退避重试。服务器忽略续传或资源发生变化时重新下载当前文件，不拼接错误内容。
- 文件经大小及 SHA256 校验后再启用；校验失败的文件不会被标记为可用。
- 依赖安装可中断，下一次按缓存重试与修复；这与模型文件的字节级续传不同。
- 内置独立 `uv` 引导程序，在资产目录内准备 Python 3.12 和隔离依赖，不向系统 Python 安装软件包。
- 本地推理使用 NVIDIA CUDA / BF16。实测 RTX 3090 24 GB；显存需求随图片复杂度和输出长度变化。没有合适显卡时，可在高级设置中连接远程兼容服务。

GitHub 镜像来自 [etiennescheid/Unlimited-SVG-Model](https://github.com/etiennescheid/Unlimited-SVG-Model)，并非百度官方 Release。固定分卷哈希用于完整性校验，不代表百度官方对该镜像的认证。

## 图片处理

- 自动 EXIF 旋转、透明通道白底铺平、2048×2048 灰底居中补边。
- 模型重绘后裁剪灰边、修复截断 XML、规范中英文字体。
- `diagram` 用于流程图/架构图；`illustration` 用于插画。
- 内置 46 套色板，留空保留原色，可选 P01、C01、D01 等。
- 并排对比 PNG、机制图素材导出，文字与路径可继续编辑。

模型进行的是重绘，几何和字形可能与原图有差异，导出前应检查预览。

## 便携路径

运行时含 `.venv-svg-hf/` 和 `model/`，支持中文、空格、相对路径与本地目录链接。选择目录后设置会持久保存，API Key 不写入配置。

查找顺序为环境变量 `UNLIMITED_SVG_ROOT`、应用配置、EXE 附近的 `runtime/Unlimited-SVG` / `Unlimited-SVG`、用户数据目录以及当前目录兼容位置。配置中的相对路径以配置所在目录为基准。程序目录不可写时，设置保存到用户数据目录。

```text
你的工具文件夹/
├── UnlimitedSVG.exe
├── unlimited_svg_config.json       # 按需生成的本地设置
└── runtime/Unlimited-SVG/
    ├── .venv-svg-hf/
    ├── model/
    └── downloads/                  # 断点缓存，保留它可继续下载
```

复制 `unlimited_svg_config.example.json` 为 `unlimited_svg_config.json` 可手工指定目录。模型、缓存、API Key 和用户设置不会上传到仓库。

## 命令行（可选）

```powershell
.\UnlimitedSVG-CLI.exe --version
.\UnlimitedSVG-CLI.exe --doctor
.\UnlimitedSVG-CLI.exe --setup --source hf --asset-root .\runtime\Unlimited-SVG
.\UnlimitedSVG-CLI.exe input.png -o output.svg --backend hf --compare-png compare.png --json
.\UnlimitedSVG-CLI.exe input.png -o recolored.svg --palette P01
```

远程服务可指定 `--backend remote --api-base URL`；密钥通过 `UNLIMITED_SVG_API_KEY` 环境变量设置。

## 开发与构建

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe run_ai_svg_gui.py
powershell -ExecutionPolicy Bypass -File build_exe.ps1
```

输出为 `dist/UnlimitedSVG.exe`（GUI）和 `dist/UnlimitedSVG-CLI.exe`（CLI）。构建脚本显式定位自身目录，构建工具和缓存位于 `build/`。GitHub Actions 执行 Windows/Linux 测试和 Windows 构建。

## License 与来源

工具自身源码采用 MIT License；模型与上游代码的 MIT 许可保留在 `LICENSE-Unlimited-SVG.txt`。EXE 中包含的第三方组件保留各自许可（包括 uv、Pillow、PyMuPDF）；这些组件不因本项目 MIT 许可而改变许可。详见 `NOTICE.md`。模型权重未打包进 EXE，也未上传至本仓库。
