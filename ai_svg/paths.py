"""Portable runtime path resolution for source and frozen builds."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any


def app_dir() -> Path:
    """Directory that owns the executable, or the source tree in dev mode."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def resource_path(relative: str) -> Path:
    """Resolve a bundled resource in both PyInstaller and source layouts."""
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent)) / "ai_svg" / relative
    return Path(__file__).resolve().parent / relative


def _read_config() -> dict[str, Any]:
    for cfg_path in (app_dir() / "unlimited_svg_config.json", Path.cwd() / "unlimited_svg_config.json"):
        if cfg_path.is_file():
            try:
                data = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
                if isinstance(data, dict):
                    return data
            except Exception:
                pass
    return {}


def resolve_asset_root() -> Path:
    """Resolve Unlimited-SVG runtime without embedding user-specific paths."""
    env_override = os.environ.get("UNLIMITED_SVG_ROOT", "").strip()
    if env_override:
        return Path(env_override).expanduser().resolve()

    cfg = _read_config()
    configured = cfg.get("unlimited_svg_root") or cfg.get("asset_root")
    if configured:
        p = Path(str(configured)).expanduser()
        return p.resolve() if p.is_absolute() else (app_dir() / p).resolve()

    local_appdata = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    candidates = [
        app_dir() / "runtime" / "Unlimited-SVG",
        app_dir() / "Unlimited-SVG",
        local_appdata / "Unlimited-SVG",
        Path.cwd() / "runtime" / "Unlimited-SVG",
        Path.cwd() / "_assets" / "Unlimited-SVG",
    ]
    for candidate in candidates:
        if candidate.is_dir():
            return candidate.resolve()
    return candidates[0].resolve()


def resolve_mechanism_root() -> Path:
    env_override = os.environ.get("UNLIMITED_SVG_MECHANISM_ROOT", "").strip()
    if env_override:
        return Path(env_override).expanduser().resolve()
    cfg = _read_config()
    configured = cfg.get("mechanism_asset_root")
    if configured:
        p = Path(str(configured)).expanduser()
        return p.resolve() if p.is_absolute() else (app_dir() / p).resolve()
    return (app_dir() / "mechanism_assets").resolve()
