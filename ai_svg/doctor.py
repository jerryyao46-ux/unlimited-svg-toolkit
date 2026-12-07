# -*- coding: utf-8 -*-
"""AI生图转SVG工具 · 环境与推理后端健康体检（doctor.py）。"""
from __future__ import annotations

import json
import os
import shutil
import socket
import struct
import subprocess
import sys
from pathlib import Path
from typing import Any

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

SCRIPT_DIR = Path(__file__).resolve().parent
try:
    from . import paths
except ImportError:  # direct script execution
    import paths  # type: ignore


def resolve_asset_root() -> Path:
    """Resolve the model runtime from portable, user-configurable locations."""
    return paths.resolve_asset_root()


def _probe_gpu() -> dict[str, Any]:
    smi = shutil.which("nvidia-smi")
    if not smi:
        return {"available": False, "name": None, "vram_mb": 0}
    try:
        out = subprocess.check_output(
            [smi, "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).strip()
        if out:
            first = out.splitlines()[0].split(",")
            return {
                "available": True,
                "name": first[0].strip(),
                "vram_mb": int(float(first[1].strip())) if len(first) > 1 else 0,
            }
    except Exception:
        pass
    return {"available": False, "name": None, "vram_mb": 0}


def _probe_tcp(host: str, port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def inspect_model(model_dir: Path) -> tuple[bool, str]:
    """Inspect local file structure, including complete safetensors payload boundaries."""
    try:
        config = json.loads((model_dir / "config.json").read_text(encoding="utf-8"))
        if not isinstance(config, dict):
            return False, "config.json 格式不正确"
        for filename in ("tokenizer.json", "tokenizer_config.json"):
            if not (model_dir / filename).is_file():
                return False, f"缺少 {filename}"
        for mapping in config.get("auto_map", {}).values():
            entries = mapping if isinstance(mapping, list) else [mapping]
            for entry in entries:
                if isinstance(entry, str):
                    module = entry.split("--")[-1].split(".")[0]
                    if not (model_dir / (module + ".py")).is_file():
                        return False, f"缺少模型代码 {module}.py"
        files = sorted(model_dir.glob("*.safetensors"))
        index_path = model_dir / "model.safetensors.index.json"
        if index_path.is_file():
            index = json.loads(index_path.read_text(encoding="utf-8"))
            shards = set(index.get("weight_map", {}).values())
            if not shards or any(not (model_dir / name).is_file() for name in shards):
                return False, "权重分片不完整"
            files = [model_dir / name for name in sorted(shards)]
        if not files:
            return False, "尚未下载模型权重"
        for weight in files:
            with weight.open("rb") as fh:
                head = fh.read(8)
                if len(head) != 8:
                    return False, "权重下载未完成"
                header_size = struct.unpack("<Q", head)[0]
                if not 2 <= header_size <= 100_000_000:
                    return False, "权重头格式不正确"
                metadata = json.loads(fh.read(header_size))
            offsets = [v["data_offsets"][1] for k, v in metadata.items() if k != "__metadata__"]
            if not offsets or 8 + header_size + max(offsets) != weight.stat().st_size:
                return False, "权重文件大小不完整"
        return True, "模型文件完整"
    except (OSError, ValueError, KeyError, TypeError, struct.error) as exc:
        return False, f"模型尚未就绪: {str(exc)[:160]}"


def inspect_runtime(venv_python: Path, deep: bool) -> tuple[bool, str]:
    if not venv_python.is_file():
        return False, "尚未安装 Python 推理环境"
    if not deep:
        # Lightweight callers only check installation paths; GUI also runs import checks.
        return True, "环境存在（启动扫描将检查依赖）"
    code = "import torch, transformers, safetensors, PIL, einops, addict, easydict, accelerate; print(torch.__version__, transformers.__version__)"
    try:
        result = subprocess.run([str(venv_python), "-c", code], capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=60,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if result.returncode == 0:
            return True, result.stdout.strip()
        return False, "依赖待修复: " + result.stderr.strip()[-240:]
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, "环境检查失败: " + str(exc)[:160]


def run_doctor(asset_root: Path | str | None = None, deep: bool = False) -> dict[str, Any]:
    asset_root = Path(asset_root).expanduser().absolute() if asset_root else resolve_asset_root()
    venv_py = asset_root / ".venv-svg-hf" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    model_dir = asset_root / "model"
    has_weights, model_detail = inspect_model(model_dir)
    has_venv, runtime_detail = inspect_runtime(venv_py, deep)
    gpu = _probe_gpu()
    vllm_up = _probe_tcp("127.0.0.1", 10000)
    has_vtracer = False
    if not has_vtracer:
        try:
            import importlib.util
            has_vtracer = bool(importlib.util.find_spec("vtracer"))
        except Exception:
            has_vtracer = False

    ds_ok = paths.resource_path("palettes/registry.json").is_file()
    mech_root = paths.resolve_mechanism_root()
    mech_ok = mech_root.is_dir()

    recommended = (
        "vllm" if vllm_up
        else "hf" if (gpu["available"] and gpu["vram_mb"] >= 11000 and has_venv and has_weights)
        else "remote" if os.environ.get("UNLIMITED_SVG_API_BASE")
        else "vtracer" if has_vtracer
        else "setup-required"
    )

    return {
        "ok": ds_ok and (recommended != "setup-required"),
        "recommended_backend": recommended,
        "gpu": gpu,
        "asset_root": str(asset_root),
        "venv_python": str(venv_py),
        "venv_ready": has_venv,
        "model_dir": str(model_dir),
        "weights_ready": has_weights,
        "model_ready": has_weights,
        "model_detail": model_detail,
        "runtime_ready": has_venv,
        "runtime_detail": runtime_detail,
        "local_assets_ready": has_weights and has_venv,
        "vllm_localhost_10000": vllm_up,
        "vtracer_available": has_vtracer,
        "shared_design_system_linked": ds_ok,
        "mechanism_harness_linked": mech_ok,
        "mechanism_export_root": str(mech_root),
    }


def main() -> int:
    as_json = "--json" in sys.argv
    report = run_doctor()
    if as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print("=== AI生图转SVG工具 · 环境体检 ===")
        g = report["gpu"]
        print(f"  GPU        : {g['name']} ({g['vram_mb']} MiB)" if g["available"] else "  GPU        : 未检测到 NVIDIA GPU")
        print(f"  资产目录   : {report['asset_root']}")
        print(f"  隔离环境   : {'[OK] ' + report['venv_python'] if report['venv_ready'] else '[未安装] 请运行 scripts/setup_runtime.ps1'}")
        print(f"  模型权重   : {'[OK] 已就绪' if report['weights_ready'] else '[未下载] 请运行 scripts/setup_runtime.ps1'}")
        print(f"  vLLM 服务  : {'[UP] http://127.0.0.1:10000/v1' if report['vllm_localhost_10000'] else '[未启动]'}")
        print(f"  46套配色联动: {'[OK]' if report['shared_design_system_linked'] else '[缺失]'}")
        print(f"  推荐后端   : {report['recommended_backend']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
