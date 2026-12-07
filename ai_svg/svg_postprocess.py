# -*- coding: utf-8 -*-
"""AI 生图转 SVG 工具 · 零 GPU 前后处理、清洗修复、46 套配色重映射与并排验收图引擎。

功能：
  1. prepare_canvas_2048(): 官方规范预处理（EXIF 旋转 → 透明通道白底铺平 → 2048×2048 灰底 (127,127,127) 居中补边），
     并返回原图在 2048 空间内的精确内容框 crop_box = (x0, y0, w, h)，供后处理精准剔除灰边。
  2. extract_and_repair_svg(): 从模型原始输出提取 <svg>...</svg>；若长序列轻微截断，自动闭合未关闭的 <g>/<svg> 标签并做 XML 合法性校验。
  3. clean_and_normalize_svg(): 去除整页 #7F7F7F 灰底矩形、按 crop_box 还原原图比例 viewBox、规范中英文字体栈并输出质量统计。
  4. remap_svg_palette(): 读取全仓 shared/design-system 46 套色板（P01–P30 / C01–C16 / D01–D11），保留黑白灰中性色，将主要彩色智能重映射为同源色板。
  5. export_to_mechanism_asset(): 将清洗后的 SVG 导出为 机制图绘制指南 的自定义矢量素材。
  6. render_comparison_png(): 将原图与生成的 SVG 并排渲染为高分辨率验收 PNG（自动探测 Edge/Chrome headless 或 LibreOffice）。
"""
from __future__ import annotations

import argparse
import colorsys
import json
import re
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

from PIL import Image, ImageDraw, ImageFont, ImageOps

SCRIPT_DIR = Path(__file__).resolve().parent
try:
    from . import paths
except ImportError:  # direct script execution
    import paths  # type: ignore

DEFAULT_FONT_STACK = "Microsoft YaHei, PingFang SC, Arial, Helvetica, sans-serif"
HEX_COLOR_RE = re.compile(r"#([0-9a-fA-F]{6}|[0-9a-fA-F]{3})\b")
RGB_COLOR_RE = re.compile(r"rgb\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})\s*\)", re.I)


def flatten_alpha(image: Image.Image) -> Image.Image:
    """将透明通道铺在纯白底上，防止直接转 RGB 变黑。"""
    if image.mode not in ("RGBA", "LA", "PA") and "transparency" not in image.info:
        return image.convert("RGB")
    rgba = image.convert("RGBA")
    white = Image.new("RGB", rgba.size, (255, 255, 255))
    white.paste(rgba, mask=rgba.getchannel("A"))
    return white


def prepare_canvas_2048(input_path: Path, output_path: Path, canvas_size: int = 2048) -> dict[str, Any]:
    """按 Unlimited-SVG 官方规范生成 2048×2048 灰底 (127,127,127) 输入图，并返回原图内容坐标框。"""
    with Image.open(input_path) as raw:
        img = flatten_alpha(ImageOps.exif_transpose(raw))
        orig_w, orig_h = img.size
        scale = canvas_size / max(orig_w, orig_h)
        scaled_w = max(1, int(round(orig_w * scale)))
        scaled_h = max(1, int(round(orig_h * scale)))
        x0 = (canvas_size - scaled_w) // 2
        y0 = (canvas_size - scaled_h) // 2

        padded = ImageOps.pad(
            img,
            (canvas_size, canvas_size),
            method=Image.Resampling.BICUBIC,
            color=(127, 127, 127),
        )
        output_path.parent.mkdir(parents=True, exist_ok=True)
        padded.save(output_path, format="PNG")

    return {
        "orig_size": [orig_w, orig_h],
        "canvas_size": canvas_size,
        "crop_box": [x0, y0, scaled_w, scaled_h],
        "prepared_path": str(output_path),
    }


def extract_and_repair_svg(raw_text: str) -> tuple[str, bool]:
    """提取 <svg>...</svg>；若长序列输出被截断，自动补全尾部闭合标签。返回 (svg_text, was_repaired)。"""
    cleaned = raw_text.strip()
    # 剥离可能存在的 markdown 代码块包裹
    cleaned = re.sub(r"^```(?:svg|xml)?\s*", "", cleaned, flags=re.I)
    cleaned = re.sub(r"\s*```$", "", cleaned)

    m = re.search(r"<svg\b.*?</svg>", cleaned, re.DOTALL | re.I)
    if m:
        svg = m.group(0)
        try:
            ET.fromstring(svg)
            return svg, False
        except ET.ParseError:
            pass

    # 若发生截断（有 <svg 但无完整闭合 </svg> 或最后一个标签残缺），尝试安全修复
    start_m = re.search(r"<svg\b", cleaned, re.I)
    if not start_m:
        raise ValueError("未在模型输出中找到 <svg> 起始标签。")

    frag = cleaned[start_m.start():]
    # 剔除末尾残缺未闭合的半截标签（如 `<path d="M 10 20`）
    last_gt = frag.rfind(">")
    if last_gt == -1:
        raise ValueError("SVG 起始标签不完整，无法修复。")
    frag = frag[: last_gt + 1]

    # 若包含 </svg>，保留到最后一个 </svg>
    end_idx = frag.lower().rfind("</svg>")
    if end_idx != -1:
        frag = frag[: end_idx + 6]
    else:
        # 追踪所有未闭合的嵌套容器标签并按栈逆序闭合
        stack: list[str] = []
        for tm in re.finditer(r"<(/?)([a-zA-Z_][\w:.-]*)([^>]*)>", frag):
            is_close, tag, attrs = tm.group(1) == "/", tm.group(2), tm.group(3)
            if attrs.rstrip().endswith("/") or tag.startswith("?") or tag.startswith("!"):
                continue
            if not is_close:
                stack.append(tag)
            else:
                if stack and stack[-1] == tag:
                    stack.pop()
                elif tag in stack:
                    while stack and stack[-1] != tag:
                        stack.pop()
                    if stack:
                        stack.pop()
        if not stack:
            stack = ["svg"]
        frag = frag + "".join(f"</{t}>" for t in reversed(stack))

    # 校验 XML 合法性；若仍因非法字符失败则转义裸 &
    try:
        ET.fromstring(frag)
        return frag, True
    except ET.ParseError:
        frag2 = re.sub(r"&(?!amp;|lt;|gt;|quot;|apos;|#\d+;|#x[0-9a-fA-F]+;)", "&amp;", frag)
        ET.fromstring(frag2)
        return frag2, True


def _parse_hex(color: str) -> tuple[int, int, int] | None:
    c = color.strip().lower()
    if c.startswith("#"):
        h = c[1:]
        if len(h) == 3:
            h = "".join(ch * 2 for ch in h)
        if len(h) == 6 and re.fullmatch(r"[0-9a-f]{6}", h):
            return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    rm = RGB_COLOR_RE.fullmatch(c)
    if rm:
        return int(rm.group(1)), int(rm.group(2)), int(rm.group(3))
    return None


def _is_pad_gray(color: str, tol: int = 8) -> bool:
    rgb = _parse_hex(color)
    if not rgb:
        return False
    return all(abs(ch - 127) <= tol for ch in rgb)


def _strip_ns(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


def clean_and_normalize_svg(
    svg_text: str,
    *,
    crop_box: list[int] | tuple[int, int, int, int] | None = None,
    canvas_size: int = 2048,
    font_family: str = DEFAULT_FONT_STACK,
    remove_gray_backdrop: bool = True,
) -> tuple[str, dict[str, Any]]:
    """清洗 SVG：去灰边背景、按原图比例裁切 viewBox、规范字体并返回质量指标。"""
    ET.register_namespace("", "http://www.w3.org/2000/svg")
    ET.register_namespace("xlink", "http://www.w3.org/1999/xlink")
    root = ET.fromstring(svg_text)

    # 读取原 viewBox 尺寸以把 2048 空间中的 crop_box 映射到实际 SVG 坐标系
    vb_str = root.attrib.get("viewBox", "")
    vb_parts = [float(x) for x in re.findall(r"[-+]?\d*\.?\d+", vb_str)]
    if len(vb_parts) == 4:
        vb_x, vb_y, vb_w, vb_h = vb_parts
    else:
        w_attr = re.findall(r"[\d.]+", root.attrib.get("width", str(canvas_size)))
        h_attr = re.findall(r"[\d.]+", root.attrib.get("height", str(canvas_size)))
        vb_x, vb_y = 0.0, 0.0
        vb_w = float(w_attr[0]) if w_attr else float(canvas_size)
        vb_h = float(h_attr[0]) if h_attr else float(canvas_size)
        root.set("viewBox", f"0 0 {vb_w:g} {vb_h:g}")

    removed_gray_rects = 0
    if remove_gray_backdrop:
        to_remove = []
        for child in list(root):
            if _strip_ns(child.tag) == "rect":
                fill = child.attrib.get("fill", "")
                style = child.attrib.get("style", "")
                if not fill and "fill:" in style:
                    fm = re.search(r"fill\s*:\s*([^;]+)", style)
                    if fm:
                        fill = fm.group(1).strip()
                if fill and _is_pad_gray(fill):
                    rw = re.findall(r"[\d.]+", child.attrib.get("width", "0"))
                    rh = re.findall(r"[\d.]+", child.attrib.get("height", "0"))
                    w_val = float(rw[0]) if rw else 0.0
                    h_val = float(rh[0]) if rh else 0.0
                    if (child.attrib.get("width", "").endswith("%") or w_val >= vb_w * 0.92) and (
                        child.attrib.get("height", "").endswith("%") or h_val >= vb_h * 0.92
                    ):
                        to_remove.append(child)
        for node in to_remove:
            root.remove(node)
            removed_gray_rects += 1

    crop_applied = False
    if crop_box and len(crop_box) == 4:
        cx0, cy0, cw, ch = crop_box
        # 仅当输入图非 1:1 正方形（存在灰边补齐）时重设 viewBox 去除灰边
        if cw < canvas_size - 2 or ch < canvas_size - 2:
            sx = vb_w / float(canvas_size)
            sy = vb_h / float(canvas_size)
            nx = vb_x + cx0 * sx
            ny = vb_y + cy0 * sy
            nw = cw * sx
            nh = ch * sy
            root.set("viewBox", f"{nx:.2f} {ny:.2f} {nw:.2f} {nh:.2f}")
            root.set("width", f"{nw:.0f}")
            root.set("height", f"{nh:.0f}")
            crop_applied = True

    path_count = 0
    text_count = 0
    group_count = 0
    shape_count = 0
    for el in root.iter():
        tname = _strip_ns(el.tag)
        if tname == "path":
            path_count += 1
        elif tname in ("text", "tspan"):
            if tname == "text":
                text_count += 1
            if font_family:
                el.set("font-family", font_family)
        elif tname == "g":
            group_count += 1
        elif tname in ("rect", "circle", "ellipse", "polygon", "polyline", "line"):
            shape_count += 1

    out_xml = ET.tostring(root, encoding="unicode")
    if not out_xml.startswith("<?xml"):
        out_xml = '<?xml version="1.0" encoding="UTF-8"?>\n' + out_xml + "\n"

    metrics = {
        "valid_xml": True,
        "viewBox": root.attrib.get("viewBox", ""),
        "crop_applied": crop_applied,
        "removed_gray_rects": removed_gray_rects,
        "path_count": path_count,
        "shape_count": shape_count,
        "text_count": text_count,
        "group_count": group_count,
        "size_kb": round(len(out_xml.encode("utf-8")) / 1024.0, 2),
    }
    return out_xml, metrics


def _load_shared_palette(palette_id: str) -> dict[str, Any]:
    try:
        from . import palette_api as pa  # noqa: E402
    except ImportError:  # direct script execution
        import palette_api as pa  # type: ignore
    return pa.get_palette(palette_id)


def _norm_hex6(color_str: str) -> str | None:
    rgb = _parse_hex(color_str)
    if not rgb:
        return None
    return "#{:02X}{:02X}{:02X}".format(*rgb)


def _is_chromatic(hex6: str) -> bool:
    rgb = _parse_hex(hex6)
    if not rgb:
        return False
    r, g, b = [x / 255.0 for x in rgb]
    _, lit, sat = colorsys.rgb_to_hls(r, g, b)
    return sat >= 0.14 and 0.12 <= lit <= 0.92


def _blend_hex(c1: str, c2: str, t: float) -> str:
    r1, g1, b1 = _parse_hex(c1) or (0, 0, 0)
    r2, g2, b2 = _parse_hex(c2) or (255, 255, 255)
    r = int(round(r1 * (1 - t) + r2 * t))
    g = int(round(g1 * (1 - t) + g2 * t))
    b = int(round(b1 * (1 - t) + b2 * t))
    return "#{:02X}{:02X}{:02X}".format(r, g, b)


def remap_svg_palette(svg_text: str, palette_id: str) -> tuple[str, dict[str, str]]:
    """将 SVG 中出现频率最高的彩色簇平滑映射到全仓 46 套统一色板（保留黑白灰中性色与明暗层次）。"""
    pal = _load_shared_palette(palette_id)
    target_cats = [c.upper() for c in pal["categorical"]]
    paper_hex = pal.get("paper", "#FFFFFF").upper()

    # 统计全部非中性色（按色相桶聚类，保持同色系深浅层次）
    counts: Counter[str] = Counter()
    for m in HEX_COLOR_RE.finditer(svg_text):
        h6 = _norm_hex6(m.group(0))
        if h6 and _is_chromatic(h6):
            counts[h6] += 1
    for m in RGB_COLOR_RE.finditer(svg_text):
        h6 = _norm_hex6(m.group(0))
        if h6 and _is_chromatic(h6):
            counts[h6] += 1

    if not counts:
        return svg_text, {}

    # 将色彩按 12 个色相桶归类，按频次把桶依次映射到目标色板的 categorical[0..N]
    buckets: dict[int, list[tuple[str, int]]] = {}
    for hx, cnt in counts.items():
        r, g, b = [x / 255.0 for x in (_parse_hex(hx) or (0, 0, 0))]
        hue, _, _ = colorsys.rgb_to_hls(r, g, b)
        b_idx = int(((hue * 360.0 + 15.0) % 360.0) // 30.0)
        buckets.setdefault(b_idx, []).append((hx, cnt))

    sorted_buckets = sorted(buckets.items(), key=lambda kv: sum(c for _, c in kv[1]), reverse=True)
    color_map: dict[str, str] = {}
    for rank, (_, members) in enumerate(sorted_buckets):
        base_target = target_cats[rank % len(target_cats)]
        for hx, _ in members:
            r, g, b = [x / 255.0 for x in (_parse_hex(hx) or (0, 0, 0))]
            _, orig_lit, _ = colorsys.rgb_to_hls(r, g, b)
            # 保留原图浅底填充 vs 深色描边的明暗关系
            if orig_lit >= 0.78:
                mapped = _blend_hex(base_target, paper_hex, 0.74)
            elif orig_lit >= 0.62:
                mapped = _blend_hex(base_target, paper_hex, 0.42)
            else:
                mapped = base_target
            color_map[hx] = mapped

    def repl_hex(m: re.Match[str]) -> str:
        h6 = _norm_hex6(m.group(0))
        return color_map.get(h6, m.group(0)) if h6 else m.group(0)

    def repl_rgb(m: re.Match[str]) -> str:
        h6 = _norm_hex6(m.group(0))
        return color_map.get(h6, m.group(0)) if h6 else m.group(0)

    out = HEX_COLOR_RE.sub(repl_hex, svg_text)
    out = RGB_COLOR_RE.sub(repl_rgb, out)
    return out, color_map


def export_to_mechanism_asset(svg_path: Path, asset_name: str, category: str = "ai_vectorized") -> Path:
    """Export to a portable mechanism-asset root next to the executable or source tree."""
    safe_name = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", asset_name.strip()).strip("_") or "custom_vector"
    dest_dir = paths.resolve_mechanism_root() / category
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_svg = dest_dir / f"{safe_name}.svg"
    shutil.copy2(svg_path, dest_svg)
    meta = {
        "name": safe_name,
        "category": category,
        "source_tool": "AI生图转SVG工具 (Unlimited-SVG)",
        "file": dest_svg.name,
    }
    (dest_dir / f"{safe_name}.meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return dest_svg


def _find_browser() -> str | None:
    candidates = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ]
    for c in candidates:
        if Path(c).is_file():
            return c
    for name in ("msedge", "chrome", "chromium", "google-chrome"):
        found = shutil.which(name)
        if found:
            return found
    return None


def rasterize_svg_to_png(svg_path: Path, out_png: Path, width: int = 1200) -> Path:
    """将 SVG 渲染为 PNG：优先使用 LibreOffice+PyMuPDF 或 PyMuPDF 原生渲染（零沙箱阻塞），最后回退 Edge/Chrome。"""
    svg_abs = svg_path.resolve()
    out_abs = out_png.resolve()
    out_abs.parent.mkdir(parents=True, exist_ok=True)

    root = ET.fromstring(svg_abs.read_text(encoding="utf-8"))
    vb = [float(x) for x in re.findall(r"[-+]?\d*\.?\d+", root.attrib.get("viewBox", "0 0 1000 1000"))]
    aspect = (vb[3] / vb[2]) if len(vb) == 4 and vb[2] > 0 else 1.0
    height = max(240, min(2400, int(round(width * aspect))))

    # 1) PyMuPDF 原生 SVG 渲染（毫秒级、零外部进程，首选）
    try:
        import fitz  # type: ignore

        doc = fitz.open(str(svg_abs))
        page = doc[0]
        zoom = width / max(page.rect.width, 1.0)
        pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False)
        pix.save(str(out_abs))
        doc.close()
        if out_abs.is_file() and out_abs.stat().st_size > 100:
            return out_abs
    except Exception:
        pass

    # 2) Edge / Chrome headless（带临时 user-data-dir 与超时保护）
    browser = _find_browser()
    if browser:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            html_file = td_p / "render.html"
            profile_dir = td_p / "profile"
            svg_uri = svg_abs.as_uri()
            html_file.write_text(
                f'<!doctype html><html><body style="margin:0;padding:0;background:#fff;overflow:hidden">'
                f'<img src="{svg_uri}" style="width:{width}px;height:{height}px;display:block;object-fit:contain"/>'
                f'</body></html>',
                encoding="utf-8",
            )
            cmd = [
                browser,
                "--headless=new",
                "--disable-gpu",
                "--no-sandbox",
                "--hide-scrollbars",
                f"--user-data-dir={profile_dir}",
                f"--window-size={width},{height}",
                f"--screenshot={out_abs}",
                html_file.as_uri(),
            ]
            try:
                proc = subprocess.run(cmd, capture_output=True, timeout=20)
                if proc.returncode == 0 and out_abs.is_file() and out_abs.stat().st_size > 100:
                    return out_abs
            except subprocess.TimeoutExpired:
                pass

    # 3) 回退：LibreOffice 转 PDF + PyMuPDF 栅格化
    soffice = shutil.which("soffice") or r"C:\Program Files\LibreOffice\program\soffice.COM"
    if Path(soffice).is_file():
        import fitz  # type: ignore

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            subprocess.run(
                [soffice, "--headless", "--convert-to", "pdf", "--outdir", str(td_p), str(svg_abs)],
                capture_output=True,
                timeout=60,
            )
            pdfs = list(td_p.glob("*.pdf"))
            if pdfs:
                doc = fitz.open(pdfs[0])
                pix = doc[0].get_pixmap(dpi=180)
                pix.save(str(out_abs))
                doc.close()
                return out_abs

    raise RuntimeError("未能找到可用的 SVG 渲染器（PyMuPDF / Edge headless / LibreOffice）。")


def render_comparison_png(orig_img_path: Path, svg_path: Path, out_png_path: Path, panel_w: int = 960) -> Path:
    """生成左右并排对比验收图（左：原始光栅图；右：Unlimited-SVG 矢量渲染图）。"""
    with tempfile.TemporaryDirectory() as td:
        vec_png = Path(td) / "vec.png"
        rasterize_svg_to_png(svg_path, vec_png, width=panel_w)

        with Image.open(orig_img_path) as im_l_raw, Image.open(vec_png) as im_r_raw:
            im_l = flatten_alpha(ImageOps.exif_transpose(im_l_raw))
            im_r = flatten_alpha(im_r_raw)

            target_h = int(round(panel_w * (im_l.height / max(im_l.width, 1))))
            target_h = max(360, min(1400, target_h))
            im_l = ImageOps.contain(im_l, (panel_w, target_h), method=Image.Resampling.LANCZOS)
            im_r = ImageOps.contain(im_r, (panel_w, target_h), method=Image.Resampling.LANCZOS)

            pad = 28
            hdr_h = 46
            canvas_w = panel_w * 2 + pad * 3
            canvas_h = max(im_l.height, im_r.height) + hdr_h + pad * 2
            canvas = Image.new("RGB", (canvas_w, canvas_h), (252, 251, 248))
            draw = ImageDraw.Draw(canvas)
            try:
                font = ImageFont.truetype(r"C:\Windows\Fonts\msyhbd.ttc", 22)
            except Exception:
                font = ImageFont.load_default()

            draw.text((pad, 14), "Original Raster (原图)", fill=(38, 61, 73), font=font)
            draw.text((panel_w + pad * 2, 14), "Unlimited-SVG Vector (矢量重绘)", fill=(2, 132, 199), font=font)

            lx = pad + (panel_w - im_l.width) // 2
            ly = hdr_h + pad + (max(im_l.height, im_r.height) - im_l.height) // 2
            rx = panel_w + pad * 2 + (panel_w - im_r.width) // 2
            ry = hdr_h + pad + (max(im_l.height, im_r.height) - im_r.height) // 2

            canvas.paste(im_l, (lx, ly))
            canvas.paste(im_r, (rx, ry))
            draw.rectangle([pad - 1, hdr_h + pad - 1, pad + panel_w + 1, canvas_h - pad + 1], outline=(203, 213, 225), width=2)
            draw.rectangle([panel_w + pad * 2 - 1, hdr_h + pad - 1, canvas_w - pad + 1, canvas_h - pad + 1], outline=(56, 189, 248), width=2)

            out_png_path.parent.mkdir(parents=True, exist_ok=True)
            canvas.save(out_png_path, format="PNG")
    return out_png_path


def main() -> int:
    parser = argparse.ArgumentParser(description="SVG 清洗、46 套配色重映射与并排对比图工具")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_clean = sub.add_parser("clean", help="清洗并规范化已有 SVG")
    p_clean.add_argument("input_svg", type=Path)
    p_clean.add_argument("-o", "--output", type=Path, required=True)

    p_rec = sub.add_parser("recolor", help="按全仓 46 套色板重映射 SVG 颜色")
    p_rec.add_argument("input_svg", type=Path)
    p_rec.add_argument("-o", "--output", type=Path, required=True)
    p_rec.add_argument("--palette", required=True, help="如 P01 / D01 / D09 / C01")

    p_cmp = sub.add_parser("compare", help="生成原图 vs SVG 并排对比验收 PNG")
    p_cmp.add_argument("orig_image", type=Path)
    p_cmp.add_argument("svg_file", type=Path)
    p_cmp.add_argument("-o", "--output", type=Path, required=True)

    args = parser.parse_args()
    if args.cmd == "clean":
        raw = args.input_svg.read_text(encoding="utf-8-sig")
        svg, repaired = extract_and_repair_svg(raw)
        svg, metrics = clean_and_normalize_svg(svg)
        metrics["repaired"] = repaired
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(svg, encoding="utf-8", newline="\n")
        print(json.dumps(metrics, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "recolor":
        raw = args.input_svg.read_text(encoding="utf-8-sig")
        out_svg, cmap = remap_svg_palette(raw, args.palette)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(out_svg, encoding="utf-8", newline="\n")
        print(json.dumps({"palette": args.palette, "remapped_colors": len(cmap), "map": cmap}, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "compare":
        out = render_comparison_png(args.orig_image, args.svg_file, args.output)
        print(f"[OK] comparison saved: {out}")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
