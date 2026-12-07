"""Portable runtime path resolution for source and frozen builds."""
from __future__ import annotations

import json
import os
import sys
import tempfile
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


def user_data_dir() -> Path:
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / "UnlimitedSVG"
    return Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / "UnlimitedSVG"


def _config_record() -> tuple[dict[str, Any], Path]:
    candidates = [app_dir() / "unlimited_svg_config.json", user_data_dir() / "unlimited_svg_config.json"]
    for cfg_path in candidates:
        if cfg_path.is_file():
            try:
                data = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
                if isinstance(data, dict):
                    return data, cfg_path.parent
            except (OSError, ValueError):
                continue
    return {}, app_dir()


def load_config() -> dict[str, Any]:
    data, base = _config_record()
    result = dict(data)
    for key in ("unlimited_svg_root", "asset_root", "mechanism_asset_root"):
        if result.get(key):
            p = Path(str(result[key])).expanduser()
            result[key] = str(p if p.is_absolute() else base / p)
    return result


def _read_config() -> dict[str, Any]:
    return load_config()


def save_config(updates: dict[str, Any]) -> Path:
    """Persist non-secret preferences atomically; keep portable child paths relative."""
    allowed = {"unlimited_svg_root", "asset_root", "mechanism_asset_root", "source", "download_source", "mode", "palette"}
    data = load_config()
    updates = dict(updates)
    if "asset_root" in updates and "unlimited_svg_root" not in updates:
        updates["unlimited_svg_root"] = updates["asset_root"]
    data.update({k: v for k, v in updates.items() if k in allowed})
    data = {k: v for k, v in data.items() if k in allowed}
    if "unlimited_svg_root" in data:
        data.pop("asset_root", None)
    last_error = None
    for base in (app_dir(), user_data_dir()):
        tmp = None
        try:
            base.mkdir(parents=True, exist_ok=True)
            encoded = dict(data)
            for key in ("unlimited_svg_root", "asset_root", "mechanism_asset_root"):
                if encoded.get(key):
                    # abspath intentionally preserves runtime junctions next to the EXE.
                    value = Path(os.path.abspath(Path(str(encoded[key])).expanduser()))
                    try:
                        encoded[key] = value.relative_to(base).as_posix()
                    except ValueError:
                        encoded[key] = str(value)
            fd, name = tempfile.mkstemp(dir=base, prefix=".svg-config-", suffix=".tmp")
            tmp = Path(name)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(encoded, fh, ensure_ascii=False, indent=2)
                fh.write("\n")
            destination = base / "unlimited_svg_config.json"
            os.replace(tmp, destination)
            return destination
        except OSError as exc:
            last_error = exc
            if tmp and tmp.is_file():
                tmp.unlink()
    raise OSError(f"保存设置失败: {last_error}")


def resolve_asset_root() -> Path:
    """Resolve Unlimited-SVG runtime without embedding user-specific paths."""
    env_override = os.environ.get("UNLIMITED_SVG_ROOT", "").strip()
    if env_override:
        return Path(os.path.abspath(Path(env_override).expanduser()))

    cfg = _read_config()
    configured = cfg.get("unlimited_svg_root") or cfg.get("asset_root")
    if configured:
        p = Path(str(configured)).expanduser()
        return p if p.is_absolute() else (app_dir() / p)

    local_appdata = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    candidates = [
        app_dir() / "runtime" / "Unlimited-SVG",
        app_dir() / "Unlimited-SVG",
        user_data_dir() / "runtime" / "Unlimited-SVG",
        local_appdata / "Unlimited-SVG",
        Path.cwd() / "runtime" / "Unlimited-SVG",
        Path.cwd() / "_assets" / "Unlimited-SVG",
    ]
    for candidate in candidates:
        if candidate.is_dir():
            return candidate.absolute()
    # Installed under Program Files: default to the per-user writable directory.
    if not os.access(app_dir(), os.W_OK):
        return candidates[2].absolute()
    return candidates[0].absolute()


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
