# -*- coding: utf-8 -*-
"""AI生图转SVG工具 · 环境与推理后端健康体检（doctor.py）。"""
from __future__ import annotations

import json
import os
import shutil
import socket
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


def run_doctor() -> dict[str, Any]:
    asset_root = resolve_asset_root()
    venv_py = asset_root / ".venv-svg-hf" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    model_dir = asset_root / "model"
    has_weights = model_dir.is_dir() and any(model_dir.glob("*.safetensors"))
    has_venv = venv_py.is_file()
    gpu = _probe_gpu()
    vllm_up = _probe_tcp("127.0.0.1", 10000)
    has_vtracer = bool(shutil.which("vtracer"))
    if not has_vtracer:
        try:
            import importlib.util
            has_vtracer = bool(importlib.util.find_spec("vtracer"))
        except Exception:
            has_vtracer = False

    ds_ok = paths.resource_path("palettes/registry.json").is_file()
    mech_root = paths.resolve_mechanism_root()
    mech_ok = mech_root.is_dir() or bool(mech_root.parent)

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
