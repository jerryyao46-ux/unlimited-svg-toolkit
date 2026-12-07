"""Headless-ish GUI regression tests: no downloads, network or user assets."""
from __future__ import annotations

import gc
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from ai_svg import gui  # noqa: E402


class GUIFixtureTest(unittest.TestCase):
    # Each case is executed by the pytest wrapper below in a fresh process.
    # This matches the shipped app's one-Tk-per-process lifetime and avoids
    # Windows Tcl interpreter teardown/reinitialization between GUI cases.
    __test__ = False

    def setUp(self):
        # Tk objects are thread-affine. The previous fixture owns reference
        # cycles (widgets, callbacks, StringVars and ImageTk photos); collect
        # them on the main thread, never incidentally in a worker or Tk_Init.
        self.assertIs(threading.current_thread(), threading.main_thread())
        gc.collect()
        self.temp = tempfile.TemporaryDirectory(prefix="svg-gui-test-")
        self.addCleanup(self.temp.cleanup)
        try:
            self.app = gui.UnlimitedSVGApp(auto_scan=False)
        except gui.tk.TclError as exc:
            text = str(exc).lower()
            if sys.platform.startswith("linux") and (
                "no display name and no $display" in text
                or "couldn't connect to display" in text
                or "could not connect to display" in text
            ):
                self.skipTest(f"Linux display unavailable; use xvfb-run: {exc}")
            # In particular, tcl_findLibrary/Tk_Init errors on Windows must
            # fail visibly. Retrying or skipping would hide real regressions.
            raise
        self.addCleanup(self._close)
        self.app.withdraw()
        self.app.update()

    def _close(self):
        app = self.app
        try:
            # A queue completion event can precede Thread.run returning. Join
            # before releasing the app/mocks, including when a test failed
            # while its fixture worker was still waiting for cancellation.
            app.cancel_event.set()
            if app.worker is not None:
                app.worker.join(timeout=5)
                self.assertFalse(app.worker.is_alive(), "GUI fixture worker did not stop")
        finally:
            # Tcl variable traces hold Python callbacks outside Python's GC
            # graph. source_var's bound _source_changed callback keeps the
            # entire app/interpreter alive even after root.destroy().
            variables = [value for value in vars(app).values() if isinstance(value, gui.tk.Variable)]
            for variable in variables:
                for modes, command in variable.trace_info():
                    variable.trace_remove(modes, command)
            variables.clear()
            variable = None
            if not app._destroyed:
                app.destroy()
            app._photos.clear()
            app._images.clear()
            # unittest/pytest may keep the TestCase alive after cleanup, so
            # destroy alone is insufficient: release its entire Tk graph.
            self.app = None
            del app
            gc.collect()

    def wait(self, predicate, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.app.update()
            if predicate():
                return
            time.sleep(0.01)
        self.fail("GUI condition timed out")

    def test_pages_and_dpi(self):
        self.assertAlmostEqual(float(self.app.tk.call("tk", "scaling")), 96 / 72, places=2)
        self.app.show_page("assets")
        self.assertEqual(self.app.current_page, "assets")
        self.assertTrue(self.pages_drawn("assets"))
        self.app.show_page("convert")
        self.assertEqual(self.app.page_title.cget("text"), "图片转 SVG")
        with self.assertRaises(ValueError):
            self.app.show_page("unknown")

    def test_primary_actions_remain_visible_in_short_window(self):
        self.app.geometry("900x600")
        self.app.deiconify()
        self.app.update()
        for page, button in (("convert", self.app.convert_button), ("assets", self.app.setup_button)):
            self.app.show_page(page)
            self.app.update()
            self.assertTrue(button.winfo_ismapped())
            top = button.winfo_rooty() - self.app.winfo_rooty()
            self.assertGreater(top, 0)
            self.assertLess(top + button.winfo_height(), self.app.winfo_height())
        self.app.withdraw()

    def test_explicit_save_preserves_selected_junction_spelling(self):
        selected = str(Path(self.temp.name) / "portable-runtime")
        self.app.asset_root_var.set(selected)
        with mock.patch.object(gui.paths, "save_config") as save:
            self.assertTrue(self.app._persist_preferences())
        self.assertEqual(save.call_args.args[0]["asset_root"], selected)
        self.assertNotIn("api_key", save.call_args.args[0])

    def pages_drawn(self, page):
        return self.app.pages[page].winfo_manager() == "pack"

    def test_scan_stays_background_and_routes_to_assets(self):
        called = []

        def doctor(asset_root=None, deep=True):
            called.append((threading.get_ident(), asset_root, deep))
            time.sleep(0.15)
            return {"ok": False, "model_ready": False, "runtime_ready": False,
                    "local_assets_ready": False, "weights_ready": False, "venv_ready": False,
                    "gpu": {"available": True, "name": "Fixture GPU", "vram_mb": 12288},
                    "asset_root": str(asset_root), "free_bytes": 42 * 1024**3}

        with mock.patch.object(gui.doctor, "run_doctor", side_effect=doctor), mock.patch.object(gui.setup_runtime, "main") as setup, \
             mock.patch.object(gui.shutil, "disk_usage", return_value=mock.Mock(free=42 * 1024**3)):
            self.assertTrue(self.app.scan_assets())
            self.assertEqual(self.app.busy, "scan")
            self.wait(lambda: self.app.busy is None)
            self.assertNotEqual(called[0][0], threading.get_ident())
            self.assertEqual(self.app.current_page, "assets")
            self.assertIn("Fixture GPU", self.app.gpu_status_var.get())
            self.assertIn("42.0 GB", self.app.space_var.get())
            setup.assert_not_called()

    def test_ready_scan_routes_to_convert(self):
        report = {"ok": True, "model_ready": True, "runtime_ready": True, "local_assets_ready": True,
                  "weights_ready": True, "venv_ready": True, "gpu": {"available": True, "name": "GPU", "vram_mb": 16384}}
        self.app.show_page("assets")
        with mock.patch.object(gui.doctor, "run_doctor", return_value=report):
            self.app.scan_assets()
            self.wait(lambda: self.app.busy is None)
        self.assertEqual(self.app.current_page, "convert")
        self.assertEqual(self.app.model_status_var.get(), "已就绪")

    def test_source_values_follow_setup_parser(self):
        self.assertIn(self.app.source_var.get(), self.app._source_choices)
        self.assertEqual(set(self.app.source_box.cget("values")), {gui.SOURCE_LABELS.get(k, k) for k in self.app._source_choices})

    def test_log_redacts_secrets_split_between_writes(self):
        emitted = []
        redirect = gui._TextRedirect(emitted.append, ("SECRET",))
        redirect.write("API response SEC")
        redirect.write("RET\n")
        redirect.flush()
        self.assertNotIn("SECRET", "".join(emitted))
        self.assertIn("[已隐藏]", "".join(emitted))

    def test_select_input_preview_and_output_follows_filename(self):
        path = Path(self.temp.name) / "fixture.png"
        Image.new("RGBA", (320, 160), (35, 90, 180, 255)).save(path)
        self.assertTrue(self.app.select_input(path))
        self.assertEqual(self.app.input_var.get(), str(path.resolve()))
        self.assertEqual(Path(self.app.output_var.get()).resolve(), path.with_suffix(".svg").resolve())
        self.assertEqual(self.app._images["input"].size, (320, 160))
        self.assertIn("320 × 160", self.app.input_caption_var.get())
        self.assertFalse(self.app.select_input(Path(self.temp.name) / "missing.png"))

    def test_setup_is_optional_progress_pause_and_retry(self):
        received = []

        def setup(args, *, progress, cancel_event):
            received.append((args, cancel_event))
            progress({"phase": "download", "message": "下载分卷", "filename": "model.part-001",
                      "downloaded": 256, "total": 1024, "speed": 128, "eta": 6, "part": 1, "parts": 4})
            while not cancel_event.wait(0.02):
                pass
            raise RuntimeError("paused")

        with mock.patch.object(gui.setup_runtime, "main", side_effect=setup), mock.patch.object(gui.paths, "save_config") as save:
            self.assertTrue(self.app.start_setup())
            self.wait(lambda: self.app.percent_var.get() == "25.0%")
            self.assertEqual(self.app.speed_var.get(), "128 B/s")
            self.assertEqual(self.app.eta_var.get(), "6 秒")
            self.app.pause_setup()
            self.wait(lambda: self.app.busy is None)
            self.assertEqual(self.app._setup_state, "paused")
            self.assertEqual(self.app.setup_button.cget("text"), "继续下载")
            self.assertTrue(save.called)
            self.assertNotIn("api", save.call_args.args[0])

    def test_setup_failure_and_log_are_bounded(self):
        def setup(args, *, progress, cancel_event):
            progress({"phase": "error", "message": "网络失败"})
            raise RuntimeError("network connection failed")

        with mock.patch.object(gui.setup_runtime, "main", side_effect=setup), mock.patch.object(gui.paths, "save_config"):
            self.app.start_setup()
            self.wait(lambda: self.app.busy is None)
            self.assertEqual(self.app._setup_state, "failed")
            self.assertIn("connection failed", self.app.setup_error_var.get())
            self.assertEqual(self.app.setup_button.cget("text"), "重试下载")
            self.app._append_log(self.app.setup_log, "line\n" * 2100)
            self.assertLess(int(self.app.setup_log.index("end-1c").split(".")[0]), 1801)

    def test_conversion_progress_result_and_busy_mutex(self):
        source = Path(self.temp.name) / "fixture.png"
        output = Path(self.temp.name) / "fixture.svg"
        comparison = output.with_name("fixture_compare.png")
        Image.new("RGB", (180, 90), "white").save(source)
        Image.new("RGB", (1920, 960), "#f8f8f4").save(comparison)
        self.app.select_input(source)
        self.app.output_var.set(str(output))
        events = []

        def convert(args, *, progress, cancel_event):
            events.append((args, cancel_event))
            progress({"phase": "inference", "message": "正在生成矢量路径"})
            output.write_text('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><rect width="10" height="10" fill="#fff"/></svg>', encoding="utf-8")
            progress({"phase": "complete", "output": str(output), "comparison": str(comparison)})
            return 0

        with mock.patch.object(gui.cli, "main", side_effect=convert), mock.patch.object(gui.UnlimitedSVGApp, "_load_result_preview", return_value=Image.new("RGB", (900, 850))):
            self.assertTrue(self.app.start_convert())
            self.assertFalse(self.app.start_setup())
            self.assertEqual(self.app.busy, "convert")
            self.wait(lambda: self.app.busy is None)
            self.assertIn("转换完成", self.app.convert_status_var.get())
            # Windows runners may expose TEMP using its 8.3 short pathname.
            self.assertEqual(self.app.last_output.resolve(), output.resolve())
            self.assertEqual(self.app.last_compare.resolve(), comparison.resolve())
            self.assertEqual(str(self.app.open_output_button.cget("state")), "normal")
            self.assertIn("--asset-root", events[0][0])
            self.assertIn("input", self.app._images)

    def test_convert_key_never_persisted(self):
        source = Path(self.temp.name) / "key.png"
        Image.new("RGB", (20, 20), "white").save(source)
        self.app.select_input(source)
        self.app.backend_var.set("remote")
        self.app.api_key_var.set("SECRET")

        def convert(args, *, progress, cancel_event):
            self.assertIn("SECRET", args)
            raise RuntimeError("failed SECRET")

        with mock.patch.object(gui.cli, "main", side_effect=convert), mock.patch.object(gui.paths, "save_config") as save:
            self.app.start_convert()
            self.wait(lambda: self.app.busy is None)
            save.assert_not_called()
            self.assertNotIn("SECRET", self.app.convert_log.get("1.0", "end"))
            self.assertNotIn("SECRET", self.app.convert_status_var.get())

    def test_close_while_downloading_waits_for_worker(self):
        entered = threading.Event()

        def setup(args, *, progress, cancel_event):
            entered.set()
            cancel_event.wait(3)
            raise RuntimeError("cancelled")

        with mock.patch.object(gui.setup_runtime, "main", side_effect=setup), mock.patch.object(gui.paths, "save_config"), \
             mock.patch.object(gui.messagebox, "askokcancel", return_value=True):
            self.app.start_setup()
            self.assertTrue(entered.wait(2))
            self.app._on_close()
            self.assertTrue(self.app._closing)
            self.assertTrue(self.app.cancel_event.is_set())
            self.wait(lambda: self.app._destroyed)

    def test_close_during_conversion_can_cancel(self):
        source = Path(self.temp.name) / "cancel.png"
        Image.new("RGB", (20, 20), "white").save(source)
        self.app.select_input(source)
        entered = threading.Event()

        def convert(args, *, progress, cancel_event):
            entered.set()
            cancel_event.wait(3)
            return 1

        with mock.patch.object(gui.cli, "main", side_effect=convert), mock.patch.object(gui.messagebox, "askyesno", return_value=True):
            self.app.start_convert()
            self.assertTrue(entered.wait(2))
            self.app._on_close()
            self.wait(lambda: self.app._destroyed)
            self.assertTrue(self.app.cancel_event.is_set())


@pytest.mark.parametrize("method", sorted(name for name in vars(GUIFixtureTest) if name.startswith("test_")))
def test_gui_isolated(method):
    completed = subprocess.run(
        [sys.executable, "-m", "unittest", f"tests.test_gui.GUIFixtureTest.{method}", "-v"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    output = completed.stdout + completed.stderr
    assert completed.returncode == 0, output
    if "skipped=1" in output:
        # Preserve a real Linux/no-display skip in the parent test report.
        pytest.skip(output.strip())


if __name__ == "__main__":
    unittest.main()
