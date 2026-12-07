# -*- coding: utf-8 -*-
"""AI生图转SVG工具 · 零 GPU 自动化单元测试套件。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from xml.etree import ElementTree as ET

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ai_svg import doctor as doc  # noqa: E402
from ai_svg import svg_postprocess as post  # noqa: E402


class TestAiToSvgHarness(unittest.TestCase):
    def test_manifest_and_entrypoint_exist(self):
        self.assertTrue((ROOT / "ai_svg" / "cli.py").is_file())
        self.assertTrue((ROOT / "ai_svg" / "palettes" / "registry.json").is_file())
        self.assertTrue((ROOT / "README.md").is_file())

    def test_prepare_canvas_2048_alpha_and_crop_box(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            src = td_p / "wide_rgba.png"
            out = td_p / "padded.png"
            # 800x400 RGBA image with transparent corner and red center
            img = Image.new("RGBA", (800, 400), (0, 0, 0, 0))
            for x in range(200, 600):
                for y in range(100, 300):
                    img.putpixel((x, y), (220, 40, 40, 255))
            img.save(src)

            meta = post.prepare_canvas_2048(src, out, canvas_size=2048)
            self.assertEqual(meta["orig_size"], [800, 400])
            self.assertEqual(meta["crop_box"], [0, 512, 2048, 1024])
            with Image.open(out) as padded:
                self.assertEqual(padded.size, (2048, 2048))
                # Top bar is official gray (127, 127, 127)
                self.assertEqual(padded.getpixel((100, 100)), (127, 127, 127))
                # Transparent corner inside content was flattened onto white (255, 255, 255)
                self.assertEqual(padded.getpixel((20, 540)), (255, 255, 255))

    def test_extract_and_repair_truncated_svg(self):
        raw = '```svg\n<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 2048 2048"><g id="layer1"><rect x="0" y="0" width="2048" height="2048" fill="#7F7F7F"/><path d="M 10 20 L 300 400" stroke="#1E40AF"/><path d="M 50 60'
        svg, repaired = post.extract_and_repair_svg(raw)
        self.assertTrue(repaired)
        root = ET.fromstring(svg)
        self.assertTrue(root.tag.endswith("svg"))

    def test_clean_and_crop_removes_gray_backdrop_and_normalizes_font(self):
        raw_svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 2048 2048" width="2048" height="2048">'
            '<rect x="0" y="0" width="2048" height="2048" fill="#7f7f7f"/>'
            '<rect x="100" y="600" width="1800" height="800" fill="#ffffff" stroke="#0047FF"/>'
            '<text x="500" y="900" font-family="SimSun">细胞通路示意</text>'
            '</svg>'
        )
        cleaned, metrics = post.clean_and_normalize_svg(raw_svg, crop_box=[0, 512, 2048, 1024])
        self.assertTrue(metrics["valid_xml"])
        self.assertTrue(metrics["crop_applied"])
        self.assertEqual(metrics["removed_gray_rects"], 1)
        self.assertEqual(metrics["text_count"], 1)
        self.assertIn("0.00 512.00 2048.00 1024.00", metrics["viewBox"])
        self.assertIn("Microsoft YaHei", cleaned)
        self.assertNotIn("#7f7f7f", cleaned.lower())

    def test_remap_svg_palette_with_shared_design_system(self):
        svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 400 200">'
            '<rect x="0" y="0" width="400" height="200" fill="#FFFFFF"/>'
            '<rect x="20" y="20" width="120" height="80" fill="#FF3333" stroke="#112233"/>'
            '<circle cx="260" cy="80" r="40" fill="#22AA55"/>'
            '</svg>'
        )
        out_p01, cmap_p01 = post.remap_svg_palette(svg, "P01")
        self.assertGreaterEqual(len(cmap_p01), 2)
        self.assertIn("#FFFFFF", out_p01)
        ET.fromstring(out_p01)

        out_d01, cmap_d01 = post.remap_svg_palette(svg, "D01")
        self.assertGreaterEqual(len(cmap_d01), 2)
        ET.fromstring(out_d01)

    def test_doctor_returns_structured_report(self):
        rep = doc.run_doctor()
        self.assertIn("recommended_backend", rep)
        self.assertTrue(rep["shared_design_system_linked"])
        self.assertIn("mechanism_export_root", rep)


if __name__ == "__main__":
    unittest.main()
