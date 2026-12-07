# -*- coding: utf-8 -*-
"""YZZ的AI工具 · 统一配色底座公共 Python API（shared/design-system/palette_api.py）。

任何 Harness 或脚本均可导入本模块，按统一编号（P01..P30 / C01..C16）或生信 ID（rmb.paper_real / clear.c01）
读取同源色板，或自动从课题级 `project.config.json` 解析当前课题锁定配色。
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

DESIGN_SYSTEM_ROOT = Path(__file__).resolve().parent
REGISTRY_PATH = DESIGN_SYSTEM_ROOT / "palettes" / "registry.json"
HEX_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")


def hex_to_rgb(h: str) -> tuple[int, int, int]:
    h = h.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def rgb_str(h: str) -> str:
    r, g, b = hex_to_rgb(h)
    return f"{r}, {g}, {b}"


def mix_hex(c1: str, c2: str, w1: float) -> str:
    r1, g1, b1 = hex_to_rgb(c1)
    r2, g2, b2 = hex_to_rgb(c2)
    return "#{:02X}{:02X}{:02X}".format(
        round(r1 * w1 + r2 * (1 - w1)),
        round(g1 * w1 + g2 * (1 - w1)),
        round(b1 * w1 + b2 * (1 - w1)),
    )


def rel_luminance(h: str) -> float:
    def ch(v: int) -> float:
        s = v / 255.0
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

    r, g, b = hex_to_rgb(h)
    return 0.2126 * ch(r) + 0.7152 * ch(g) + 0.0722 * ch(b)


def contrast_ratio(h1: str, h2: str) -> float:
    l1, l2 = rel_luminance(h1), rel_luminance(h2)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def derive_flowchart_roles(entry: dict[str, Any]) -> list[dict[str, str]]:
    """当新增配色未手写 flowchart_roles 时，按 W3C AA 对比度规则自动推导出 8 角色色卡。"""
    if entry.get("flowchart_roles"):
        return entry["flowchart_roles"]
    cats = entry["categorical"]
    c0 = cats[0]
    c1 = cats[1] if len(cats) > 1 else c0
    c2 = cats[2] if len(cats) > 2 else c0
    c3 = cats[3] if len(cats) > 3 else c1
    paper = entry.get("paper", "#FFFFFF")
    dark = bool(entry.get("dark_mode", False))

    if dark:
        roles = [
            {"role": "阶段标题 / 顶栏深底", "hex": mix_hex(c0, paper, 0.22)},
            {"role": "主体卡片 / 核心深底", "hex": mix_hex("#FFFFFF", paper, 0.06)},
            {"role": "辅助 / 第二组深底", "hex": mix_hex(c2, paper, 0.18)},
            {"role": "少量重点深底", "hex": mix_hex(c1, paper, 0.24)},
            {"role": "可选分区深底", "hex": mix_hex("#FFFFFF", paper, 0.03)},
            {"role": "结构线 / 主色", "hex": c0.upper()},
            {"role": "重点描边 / 强调色", "hex": c1.upper()},
            {"role": "第三组深底", "hex": mix_hex(c3, paper, 0.18)},
        ]
    else:
        dark_base = "#4D5358"
        light_gray = "#F2F2F2"
        line = c0.upper() if contrast_ratio(c0, paper) >= 3.2 else mix_hex(c0, dark_base, 0.35)
        focus = c1.upper() if contrast_ratio(c1, paper) >= 3.2 else mix_hex(c1, dark_base, 0.35)
        roles = [
            {"role": "阶段标题 / 结果浅底", "hex": mix_hex(c0, light_gray, 0.22)},
            {"role": "主体节点浅底", "hex": mix_hex(c0, paper, 0.14)},
            {"role": "辅助 / 第二组浅底", "hex": mix_hex(c2, paper, 0.14)},
            {"role": "少量重点浅底", "hex": mix_hex(c1, light_gray, 0.22)},
            {"role": "可选分区极浅底", "hex": mix_hex(c0, paper, 0.06)},
            {"role": "结构线 / 普通描边", "hex": line},
            {"role": "重点描边 / 强调色", "hex": focus},
            {"role": "第三组浅底", "hex": mix_hex(c3, paper, 0.14)},
        ]
    return roles


def compute_palette_contrast(entry: dict[str, Any]) -> tuple[float, float, float]:
    """返回 (文字最低对比度, 结构线最低对比度, 重点描边最低对比度)。"""
    roles = derive_flowchart_roles(entry)
    dark = bool(entry.get("dark_mode", False))
    paper = entry.get("paper", "#090D16" if dark else "#FFFFFF")
    text_hex = "#F1F5F9" if dark else "#374151"

    fills = [r["hex"] for r in roles if "底" in r["role"]]
    line_hex = next((r["hex"] for r in roles if "结构线" in r["role"]), roles[5]["hex"])
    focus_hex = next((r["hex"] for r in roles if "重点描边" in r["role"]), roles[6]["hex"])

    bg_pool = fills + [paper]
    min_text = min(contrast_ratio(text_hex, bg) for bg in bg_pool)
    min_line = min(contrast_ratio(line_hex, bg) for bg in bg_pool)
    min_focus = min(contrast_ratio(focus_hex, bg) for bg in bg_pool)
    return round(min_text, 2), round(min_line, 2), round(min_focus, 2)


def load_registry(path: Path | None = None) -> dict[str, Any]:
    p = path or REGISTRY_PATH
    return json.loads(p.read_text(encoding="utf-8-sig"))


def list_palettes(family: str | None = None) -> list[dict[str, Any]]:
    reg = load_registry()
    items = reg.get("palettes", [])
    if family:
        items = [p for p in items if p.get("family") == family]
    return items


def get_palette(palette_id: str | None = None) -> dict[str, Any]:
    reg = load_registry()
    pid = (palette_id or reg.get("default_palette", "P01")).strip()
    pid_low = pid.lower()
    for p in reg.get("palettes", []):
        if p["id"].lower() == pid_low or p.get("bio_id", "").lower() == pid_low:
            out = dict(p)
            out["flowchart_roles"] = derive_flowchart_roles(p)
            return out
    raise KeyError(f"未在统一配色库中找到配色 ID: {palette_id}")


def resolve_project_palette(project_config: str | Path | None = None, fallback: str = "P01") -> dict[str, Any]:
    """优先从课题级 project.config.json 读取 palette_id，否则回落到默认配色。"""
    if project_config:
        cfg_path = Path(project_config)
        if cfg_path.is_dir():
            cfg_path = cfg_path / "project.config.json"
        if cfg_path.exists():
            cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
            pid = cfg.get("palette_id") or cfg.get("theme", {}).get("palette_id")
            if pid:
                return get_palette(pid)
    return get_palette(fallback)
