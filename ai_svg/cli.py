# -*- coding: utf-8 -*-
"""AI生图转SVG工具 · 统一多后端推理与清洗 CLI（image_to_svg.py）。

用法示例：
  python scripts/image_to_svg.py input.png -o output.svg --mode diagram --compare-png compare.png
  python scripts/image_to_svg.py organelle.png -o organelle.svg --mode illustration --palette P01
  python scripts/image_to_svg.py input.png -o output.svg --backend vllm --api-base http://127.0.0.1:10000/v1
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import subprocess
import sys
import tempfile
import time
import threading
import urllib.request
from pathlib import Path
from typing import Any, Callable

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

SCRIPT_DIR = Path(__file__).resolve().parent

try:
    from . import doctor as doc  # noqa: E402
    from . import svg_postprocess as post  # noqa: E402
except ImportError:  # direct script execution
    import doctor as doc  # type: ignore
    import svg_postprocess as post  # type: ignore


# 内联给隔离环境 (.venv-svg-hf) 执行的官方 HF Transformers BF16 推理工作脚本
HF_WORKER_CODE = r'''
import json, sys, torch
from pathlib import Path
from safetensors import safe_open
from safetensors.torch import load_file
from transformers import AutoModel, AutoTokenizer

cfg = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
model_path = cfg["model_dir"]
prepared_img = cfg["prepared_img"]
out_raw = Path(cfg["raw_out"])
work_dir = cfg["work_dir"]
temp = float(cfg["temperature"])
max_new = int(cfg["max_tokens"])

tokenizer = AutoTokenizer.from_pretrained(model_path, trust_remote_code=True)
options = {"low_cpu_mem_usage": True}
weights = list(Path(model_path).glob("model*.safetensors"))
if len(weights) == 1:
    with safe_open(weights[0], framework="pt", device="cpu") as shard:
        metadata = shard.metadata()
    if metadata is None:
        options = {"low_cpu_mem_usage": False, "state_dict": load_file(weights[0])}

model = AutoModel.from_pretrained(
    model_path,
    trust_remote_code=True,
    use_safetensors=True,
    torch_dtype=torch.bfloat16,
    attn_implementation="eager",
    **options,
).eval().cuda()

orig_generate = model.generate

def patched_generate(*args, **kwargs):
    kwargs.pop("temperature", None)
    gen_opts = dict(max_new_tokens=max_new, no_repeat_ngram_size=0, repetition_penalty=1.0)
    if temp <= 0.0:
        gen_opts["do_sample"] = False
    else:
        gen_opts["do_sample"] = True
        gen_opts["temperature"] = temp
        gen_opts["top_p"] = 0.95
    kwargs.update(gen_opts)
    return orig_generate(*args, **kwargs)

model.generate = patched_generate
with torch.inference_mode():
    raw = model.infer(
        tokenizer,
        prompt="<image> SVG:",
        image_file=prepared_img,
        output_path=work_dir,
        base_size=2048,
        image_size=2048,
        crop_mode=False,
        eval_mode=True,
    )
out_raw.write_text(raw if isinstance(raw, str) else str(raw), encoding="utf-8")
'''


def infer_via_openai_api(
    prepared_png: Path,
    *,
    api_base: str,
    api_key: str,
    model_name: str,
    temperature: float,
    max_tokens: int,
) -> str:
    """调用本地/WSL2 vLLM 或远程 OpenAI 兼容端点（零外部依赖，纯标准库 urllib）。"""
    b64 = base64.b64encode(prepared_png.read_bytes()).decode("ascii")
    payload = {
        "model": model_name,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
                    {"type": "text", "text": "<image> SVG:"},
                ],
            }
        ],
        "temperature": temperature,
        "top_p": 1.0 if temperature <= 0 else 0.95,
        "max_tokens": max_tokens,
        "stream": False,
        "repetition_penalty": 1.0,
    }
    url = api_base.rstrip("/") + "/chat/completions"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=1800) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data["choices"][0]["message"]["content"]


def infer_via_hf_venv(
    prepared_png: Path,
    *,
    venv_python: Path,
    model_dir: Path,
    temperature: float,
    max_tokens: int,
    cancel_event: threading.Event | None = None,
) -> str:
    """在独立隔离环境 (.venv-svg-hf) 中执行本地 BF16 Transformers 推理，彻底避免污染系统 Python。"""
    with tempfile.TemporaryDirectory() as td:
        td_p = Path(td)
        worker_py = td_p / "worker.py"
        cfg_json = td_p / "cfg.json"
        raw_out = td_p / "raw_output.txt"
        worker_py.write_text(HF_WORKER_CODE, encoding="utf-8")
        cfg_json.write_text(
            json.dumps(
                {
                    "model_dir": str(model_dir),
                    "prepared_img": str(prepared_png),
                    "raw_out": str(raw_out),
                    "work_dir": str(td_p),
                    "temperature": temperature,
                    "max_tokens": max_tokens,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        env = os.environ.copy()
        env.setdefault("PYTHONUTF8", "1")
        # Keep dynamic-model modules and framework caches with the chosen assets.
        cache_root = model_dir.parent
        env["HF_HOME"] = str(cache_root / ".hf-cache")
        env["HF_MODULES_CACHE"] = str(cache_root / ".hf-cache" / "modules")
        env["TORCH_HOME"] = str(cache_root / ".torch-cache")
        env["PYTHONNOUSERSITE"] = "1"
        for key in ("PYTHONHOME", "PYTHONPATH"):
            env.pop(key, None)
        proc = subprocess.Popen(
            [str(venv_python), str(worker_py), str(cfg_json)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        started = time.monotonic()
        try:
            while True:
                if cancel_event and cancel_event.is_set():
                    raise InterruptedError("转换已取消。")
                if time.monotonic() - started > 1800:
                    raise TimeoutError("模型推理超过 30 分钟，请减少图像复杂度或输出长度后重试。")
                try:
                    stdout, stderr = proc.communicate(timeout=0.25)
                    break
                except subprocess.TimeoutExpired:
                    continue
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.communicate(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.communicate()
        if proc.returncode != 0 or not raw_out.is_file():
            raise RuntimeError(
                f"Unlimited-SVG 本地 HF 推理失败 (rc={proc.returncode}):\nSTDOUT:\n{stdout[-2000:]}\nSTDERR:\n{stderr[-2000:]}"
            )
        return raw_out.read_text(encoding="utf-8")


def infer_via_vtracer(input_path: Path, out_svg: Path) -> str:
    """无 GPU 用户的轻量本地 CPU 兜底（需已安装 vtracer）。"""
    import vtracer  # type: ignore

    vtracer.convert_image_to_svg_py(
        str(input_path),
        str(out_svg),
        colormode="color",
        hierarchical="stacked",
        mode="spline",
        filter_speckle=4,
        color_precision=6,
        layer_difference=16,
    )
    return out_svg.read_text(encoding="utf-8")


def main(argv: list[str] | None = None, *, progress: Callable[[dict], None] | None = None,
         cancel_event: threading.Event | None = None) -> int:
    def notify(phase: str, message: str, **details: Any) -> None:
        if cancel_event and cancel_event.is_set():
            raise InterruptedError("转换已取消。")
        if progress:
            progress({"phase": phase, "message": message, **details})

    arg_list = list(argv) if argv is not None else sys.argv[1:]
    if "--setup" in arg_list:
        try:
            from .setup_runtime import main as setup_main
        except ImportError:  # direct script execution
            from setup_runtime import main as setup_main  # type: ignore
        return setup_main(arg_list[arg_list.index("--setup") + 1 :], progress=progress, cancel_event=cancel_event)

    if "--doctor" in arg_list:
        health_parser = argparse.ArgumentParser(description="检查本地模型、运行环境与 GPU")
        health_parser.add_argument("--doctor", action="store_true")
        health_parser.add_argument("--asset-root", type=Path, default=None)
        health_parser.add_argument("--deep", action="store_true", help="验证隔离环境的实际依赖导入")
        health_args = health_parser.parse_args(arg_list)
        print(json.dumps(doc.run_doctor(health_args.asset_root, deep=health_args.deep), ensure_ascii=False, indent=2))
        return 0
    if "--version" in arg_list:
        try:
            from . import __version__
        except ImportError:
            __version__ = "1.1.0"

        print(f"UnlimitedSVG Toolkit {__version__}")
        return 0

    parser = argparse.ArgumentParser(description="AI 生图 / 科研图 → 可编辑 SVG 矢量转换器（Unlimited-SVG）")
    parser.add_argument("input_image", type=Path, help="输入光栅图路径（PNG/JPG/WebP）")
    parser.add_argument("-o", "--output", type=Path, required=True, help="输出 SVG 路径")
    parser.add_argument("--mode", choices=("diagram", "illustration"), default="diagram", help="diagram=低温高精度(0.0); illustration=中温防循环(0.55)")
    parser.add_argument("--temperature", type=float, default=None, help="手动覆盖采样温度（0.0–0.8）")
    parser.add_argument("--max-tokens", type=int, default=30000, help="最大生成 SVG Token 数（默认 30000）")
    parser.add_argument("--backend", choices=("auto", "hf", "vllm", "remote", "vtracer"), default="auto", help="推理后端")
    parser.add_argument("--api-base", default=os.environ.get("UNLIMITED_SVG_API_BASE", "http://127.0.0.1:10000/v1"))
    parser.add_argument("--api-key", default=os.environ.get("UNLIMITED_SVG_API_KEY", "EMPTY"))
    parser.add_argument("--model-name", default="Unlimited-SVG")
    parser.add_argument("--no-crop-pad", action="store_true", help="保留 2048 方形灰边而不按原图比例裁剪 viewBox")
    parser.add_argument("--palette", default=None, help="可选：按全仓 46 套配色之一重映射主色（如 P01 / D01 / C01）")
    parser.add_argument("--compare-png", type=Path, default=None, help="可选：输出左右并排验收对比 PNG")
    parser.add_argument("--export-mechanism-asset", default=None, help="可选：同时导出到便携素材目录 mechanism_assets/ai_vectorized/<名称>.svg")
    parser.add_argument("--save-raw", type=Path, default=None, help="可选：保存模型原始文本输出用于排查")
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出结构化质检回执")
    parser.add_argument("--asset-root", type=Path, default=None, help="指定模型与推理环境目录")
    args = parser.parse_args(arg_list)

    if not args.input_image.is_file():
        raise SystemExit(f"[ERR] 找不到输入图片: {args.input_image}")
    if args.input_image.resolve() == args.output.resolve():
        raise ValueError("输出路径应与输入图片不同。")
    if args.max_tokens <= 0 or (args.temperature is not None and not 0 <= args.temperature <= 2):
        raise ValueError("输出长度必须大于 0；温度必须在 0–2 之间。")

    temp = args.temperature if args.temperature is not None else (0.0 if args.mode == "diagram" else 0.55)
    notify("scan", "正在检查运行环境")
    env_info = doc.run_doctor(asset_root=args.asset_root)
    backend = env_info["recommended_backend"] if args.backend == "auto" else args.backend
    if backend == "setup-required":
        raise SystemExit(
            "[ERR] 尚未检测到可用的 Unlimited-SVG 推理后端。请打开图形界面的模型与下载页，或运行:\n"
            "  UnlimitedSVG-CLI.exe --setup\n"
            "或指定 --backend remote --api-base <端点URL>"
        )

    with tempfile.TemporaryDirectory() as td:
        td_p = Path(td)
        prep_png = td_p / "input_2048.png"
        notify("prepare", "正在预处理图片 · 2048 × 2048")
        prep_meta = post.prepare_canvas_2048(args.input_image, prep_png, canvas_size=2048)

        if backend == "hf":
            if not env_info["venv_ready"] or not env_info["weights_ready"]:
                raise SystemExit(
                    "[ERR] HF 后端尚未就绪。请在模型与下载页准备运行时，"
                    "或设置 UNLIMITED_SVG_ROOT 指向已有 Unlimited-SVG 运行时。"
                )
            notify("inference", "模型正在重绘 · 复杂图片可能需要数分钟")
            raw_text = infer_via_hf_venv(
                prep_png,
                venv_python=Path(env_info["venv_python"]),
                model_dir=Path(env_info["model_dir"]),
                temperature=temp,
                max_tokens=args.max_tokens,
                cancel_event=cancel_event,
            )
        elif backend in ("vllm", "remote"):
            notify("inference", "正在请求远程模型")
            raw_text = infer_via_openai_api(
                prep_png,
                api_base=args.api_base,
                api_key=args.api_key,
                model_name=args.model_name,
                temperature=temp,
                max_tokens=args.max_tokens,
            )
        elif backend == "vtracer":
            raw_text = infer_via_vtracer(args.input_image, td_p / "vtracer_raw.svg")
        else:
            raise SystemExit(f"[ERR] 未知后端: {backend}")

    if args.save_raw:
        args.save_raw.parent.mkdir(parents=True, exist_ok=True)
        args.save_raw.write_text(raw_text, encoding="utf-8")

    notify("clean", "正在修复 SVG、裁剪灰边和规范字体")
    svg_text, repaired = post.extract_and_repair_svg(raw_text)
    crop_box = None if (args.no_crop_pad or backend == "vtracer") else prep_meta["crop_box"]
    svg_clean, metrics = post.clean_and_normalize_svg(svg_text, crop_box=crop_box)

    palette_map: dict[str, str] = {}
    if args.palette:
        svg_clean, palette_map = post.remap_svg_palette(svg_clean, args.palette)

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(svg_clean, encoding="utf-8", newline="\n")

    mech_export_path = None
    if args.export_mechanism_asset:
        mech_export_path = str(post.export_to_mechanism_asset(args.output, args.export_mechanism_asset))

    cmp_path = None
    if args.compare_png:
        notify("preview", "正在生成对比预览")
        cmp_path = str(post.render_comparison_png(args.input_image, args.output, args.compare_png))

    receipt: dict[str, Any] = {
        "ok": True,
        "backend": backend,
        "mode": args.mode,
        "temperature": temp,
        "input": str(args.input_image.resolve()),
        "output": str(args.output.resolve()),
        "orig_size": prep_meta["orig_size"],
        "repaired_truncated_xml": repaired,
        "palette_applied": args.palette,
        "palette_remapped_count": len(palette_map),
        "comparison_png": cmp_path,
        "mechanism_asset_exported": mech_export_path,
        "metrics": metrics,
    }
    if args.json:
        print(json.dumps(receipt, ensure_ascii=False, indent=2))
    else:
        print(f"[OK] 矢量化完成 ({backend}, T={temp}) -> {args.output}")
        print(
            f"     viewBox={metrics['viewBox']} | paths={metrics['path_count']} | shapes={metrics['shape_count']} "
            f"| texts={metrics['text_count']} | size={metrics['size_kb']} KB | crop={metrics['crop_applied']}"
        )
        if cmp_path:
            print(f"     并排验收图: {cmp_path}")
        if mech_export_path:
            print(f"     机制图素材入库: {mech_export_path}")
    notify("complete", "转换完成", output=str(args.output.resolve()),
           comparison=str(args.compare_png.resolve()) if args.compare_png else None, metrics=metrics)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
