"""Native Windows/Tk desktop UI; slow work never runs on the Tk thread.

Automation hooks: UnlimitedSVGApp(auto_scan=False), select_input(path),
show_page('convert'|'assets'), scan_assets(), start_convert(), start_setup(),
pause_setup().  ``controls``, ``busy``, ``current_page`` and the named Tk
variables are deliberately public. No download is started by construction.
"""
from __future__ import annotations

import contextlib
import os
import queue
import re
import shutil
import tempfile
import threading
import traceback
from pathlib import Path
from typing import Any, Callable
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from tkinter.scrolledtext import ScrolledText

from PIL import Image, ImageOps, ImageTk

try:
    from . import cli, doctor, paths, setup_runtime
except ImportError:  # direct script execution
    import cli  # type: ignore
    import doctor  # type: ignore
    import paths  # type: ignore
    import setup_runtime  # type: ignore

BG = "#F6F5F1"
WHITE = "#FFFFFF"
INK = "#192C43"
MUTED = "#748093"
LINE = "#E3E7EC"
BLUE = "#2863D7"
PALE_BLUE = "#EAF0FD"
GREEN = "#237A59"
AMBER = "#A66B23"
RED = "#B74242"
FONT = "Microsoft YaHei UI"
SOURCE_LABELS = {
    "github": "GitHub · 第三方分卷镜像",
    "hf": "Hugging Face · 官方仓库",
    "auto": "自动 · 默认官方来源",
    "hf-mirror": "HF Mirror · 第三方镜像",
}
SOURCE_HINTS = {
    "github": "第三方 GitHub 分卷镜像，下载后校验 SHA256；支持断点续传。",
    "hf": "从 baidu/Unlimited-SVG 官方 Hugging Face 仓库下载。",
    "auto": "使用默认官方 Hugging Face 来源。",
    "hf-mirror": "使用 Hugging Face 第三方镜像源下载。",
}
PHASE_LABELS = {
    "download": "正在下载", "downloading": "正在下载", "verify": "校验文件",
    "verifying": "校验文件", "extract": "解压模型", "extracting": "解压模型",
    "merge": "合并分卷", "merging": "合并分卷", "install": "安装依赖",
    "runtime": "准备运行时", "venv": "准备隔离环境", "setup": "准备环境",
    "retry": "等待重试", "paused": "下载已暂停", "complete": "已完成",
    "done": "已完成", "prepare": "准备图片", "infer": "模型转换中",
    "inference": "模型转换中", "postprocess": "整理矢量图", "render": "生成预览",
    "comparison": "生成对比图", "cancelled": "已取消", "error": "执行失败",
    "doctor": "检查运行环境", "scan": "检查运行环境",
}


def _enable_dpi() -> None:
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except (AttributeError, OSError):
            pass


def _redact(value: str, secrets: tuple[str, ...] = ()) -> str:
    for secret in secrets:
        if secret and secret != "EMPTY":
            value = value.replace(secret, "[已隐藏]")
    value = re.sub(r"(?i)(bearer\s+)[^\s\"']+", r"\1[已隐藏]", value)
    return re.sub(r"(?i)((?:api[_-]?key|authorization)\s*[:=]\s*)[^\s,;]+", r"\1[已隐藏]", value)


def _bytes(value: Any) -> str:
    try:
        size = max(0.0, float(value or 0))
    except (TypeError, ValueError):
        size = 0.0
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{size:.0f} B"
        size /= 1024
    return "0 B"


def _eta(value: Any) -> str:
    try:
        seconds = max(0, int(float(value)))
    except (TypeError, ValueError, OverflowError):
        return "估算中"
    if seconds >= 3600:
        return f"{seconds // 3600} 小时 {(seconds % 3600) // 60} 分"
    if seconds >= 60:
        return f"{seconds // 60} 分 {seconds % 60} 秒"
    return f"{seconds} 秒"


class _TextRedirect:
    """Line buffering also prevents a secret split across writes leaking out."""
    def __init__(self, emit: Callable[[str], None], secrets: tuple[str, ...]) -> None:
        self.emit = emit
        self.secrets = secrets
        self.buffer = ""

    def write(self, text: str) -> int:
        self.buffer += str(text).replace("\r", "\n")
        while "\n" in self.buffer:
            line, self.buffer = self.buffer.split("\n", 1)
            self.emit(_redact(line, self.secrets) + "\n")
        return len(text)

    def flush(self) -> None:
        if self.buffer:
            self.emit(_redact(self.buffer, self.secrets))
            self.buffer = ""


class _ScrollPage(tk.Frame):
    def __init__(self, parent: tk.Misc) -> None:
        super().__init__(parent, bg=BG)
        # A persistent action rail keeps the primary button visible even when
        # settings/logs expand or the user makes the window shorter.
        self.footer = tk.Frame(self, bg=BG)
        self.footer.pack(side="bottom", fill="x", pady=(12, 0), padx=(0, 13))
        viewport = tk.Frame(self, bg=BG)
        viewport.pack(fill="both", expand=True)
        self.canvas = tk.Canvas(viewport, bg=BG, highlightthickness=0, bd=0)
        self.scrollbar = ttk.Scrollbar(viewport, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=self.scrollbar.set)
        self.scrollbar.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)
        self.content = tk.Frame(self.canvas, bg=BG)
        self.window = self.canvas.create_window(0, 0, window=self.content, anchor="nw")
        self.content.bind("<Configure>", self._sync)
        self.canvas.bind("<Configure>", self._resize)

    def _sync(self, _event: tk.Event | None = None) -> None:
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))

    def _resize(self, event: tk.Event) -> None:
        self.canvas.itemconfigure(self.window, width=event.width)

    def wheel(self, event: tk.Event) -> None:
        if self.content.winfo_reqheight() > self.canvas.winfo_height():
            delta = -1 if event.delta > 0 else 1
            self.canvas.yview_scroll(delta * max(1, abs(event.delta) // 120), "units")


class UnlimitedSVGApp(tk.Tk):
    def __init__(self, *, auto_scan: bool = True) -> None:
        _enable_dpi()
        super().__init__()
        # Geometry, cards and previews use design pixels. Normalize Tk point
        # fonts to the same 96-DPI coordinate system; Windows still renders this
        # DPI-aware window sharply instead of bitmap-stretching it. Otherwise a
        # 150% desktop scales only the text and clips a fixed-pixel sidebar.
        self.tk.call("tk", "scaling", 96 / 72)
        self.title("Unlimited SVG · 图片转矢量")
        self.configure(bg=BG)
        self.geometry("1120x780")
        self.minsize(780, 580)
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.output_queue: queue.Queue = queue.Queue()
        self.worker: threading.Thread | None = None
        self.cancel_event = threading.Event()
        self.busy: str | None = None
        self.current_page = "convert"
        self.report: dict[str, Any] = {}
        self.last_compare: Path | None = None
        self.last_output: Path | None = None
        self._closing = False
        self._destroyed = False
        self._queue_after: str | None = None
        self._initial_after: str | None = None
        self._setup_state = "idle"
        self._scan_route = True
        self._last_setup_args: list[str] | None = None
        self._secrets: tuple[str, ...] = ()
        self._images: dict[str, Image.Image] = {}
        self._photos: dict[str, ImageTk.PhotoImage] = {}
        self._resize_jobs: dict[str, str] = {}
        self._interactive: list[tuple[tk.Widget, str]] = []
        self.controls: dict[str, tk.Widget] = {}
        self._folds: dict[str, tuple[tk.Widget, tk.Widget, str]] = {}
        self._fold_open: set[str] = set()
        self._main_thread = threading.get_ident()
        try:
            config = paths.load_config()
        except (AttributeError, OSError, ValueError):
            config = {}
        self.asset_root_var = tk.StringVar(value=str(paths.resolve_asset_root()))
        self.source_var = tk.StringVar(value=str(config.get("source", setup_runtime.build_parser().get_default("source"))))
        self.source_label_var = tk.StringVar()
        self.source_hint_var = tk.StringVar()
        self.asset_status_var = tk.StringVar(value="正在后台检查本地模型和运行环境…" if auto_scan else "选择目录后可重新扫描；下载由你决定。")
        self.input_var = tk.StringVar()
        self.output_var = tk.StringVar()
        self.backend_var = tk.StringVar(value="auto")
        self.mode_var = tk.StringVar(value="diagram")
        self.palette_var = tk.StringVar()
        self.api_base_var = tk.StringVar(value=os.environ.get("UNLIMITED_SVG_API_BASE", "http://127.0.0.1:10000/v1"))
        self.api_key_var = tk.StringVar(value=os.environ.get("UNLIMITED_SVG_API_KEY", ""))
        self.compare_var = tk.BooleanVar(value=True)
        self.export_var = tk.BooleanVar(value=False)
        self.export_name_var = tk.StringVar(value="custom_vector")
        self.convert_status_var = tk.StringVar(value="选择一张图片，开始你的矢量创作。")
        self.setup_status_var = tk.StringVar(value="尚未开始下载")
        self.file_status_var = tk.StringVar(value="分卷 / 文件  —")
        self.speed_var = tk.StringVar(value="—")
        self.eta_var = tk.StringVar(value="—")
        self.transfer_var = tk.StringVar(value="等待开始")
        self.percent_var = tk.StringVar(value="0%")
        self.space_var = tk.StringVar(value="模型约 6.7 GB · 建议至少预留 25 GB 空余空间")
        self.setup_error_var = tk.StringVar()
        self.input_caption_var = tk.StringVar(value="PNG / JPG / WebP / BMP")
        self.result_caption_var = tk.StringVar(value="转换完成后显示预览")
        self.model_status_var = tk.StringVar(value="等待检查")
        self.runtime_status_var = tk.StringVar(value="等待检查")
        self.gpu_status_var = tk.StringVar(value="等待检查")
        self._configure_style()
        self._build_ui()
        self.show_page("convert")
        self._set_chip("正在检查" if auto_scan else "就绪", "neutral")
        self.bind_all("<MouseWheel>", self._mousewheel, add="+")
        self._queue_after = self.after(70, self._drain_queue)
        if auto_scan:
            self._initial_after = self.after(120, self.scan_assets)

    def _configure_style(self) -> None:
        self.option_add("*Font", (FONT, 10))
        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure("TFrame", background=WHITE)
        style.configure("TLabel", background=WHITE, foreground=INK)
        style.configure("TEntry", fieldbackground=WHITE, foreground=INK, bordercolor=LINE,
                        lightcolor=LINE, darkcolor=LINE, padding=7, insertcolor=INK)
        style.map("TEntry", bordercolor=[("focus", BLUE)])
        style.configure("TCombobox", fieldbackground=WHITE, background=WHITE, foreground=INK,
                        bordercolor=LINE, arrowcolor=MUTED, padding=7)
        style.map("TCombobox", fieldbackground=[("readonly", WHITE)], selectbackground=[("readonly", WHITE)],
                  selectforeground=[("readonly", INK)])
        style.configure("TButton", background=WHITE, foreground=INK, bordercolor=LINE,
                        lightcolor=LINE, darkcolor=LINE, padding=(14, 8), font=(FONT, 10))
        style.map("TButton", background=[("active", "#F0F3F8"), ("disabled", "#F5F6F8")],
                  foreground=[("disabled", "#A3ACB8")])
        style.configure("Primary.TButton", background=BLUE, foreground=WHITE, bordercolor=BLUE,
                        lightcolor=BLUE, darkcolor=BLUE, padding=(24, 10), font=(FONT, 10, "bold"))
        style.map("Primary.TButton", background=[("active", "#1F53BA"), ("disabled", "#B8C9E9")],
                  foreground=[("disabled", "#F6F8FD")], bordercolor=[("disabled", "#B8C9E9")])
        style.configure("TCheckbutton", background=WHITE, foreground=INK, padding=(0, 3))
        style.map("TCheckbutton", background=[("active", WHITE)])
        style.configure("Horizontal.TProgressbar", troughcolor="#EDF1F6", background=BLUE,
                        bordercolor="#EDF1F6", lightcolor=BLUE, darkcolor=BLUE, thickness=7)
        style.configure("Vertical.TScrollbar", background=LINE, troughcolor=BG, bordercolor=BG,
                        lightcolor=LINE, darkcolor=LINE, arrowsize=12)

    @staticmethod
    def _label(parent: tk.Misc, text: str = "", *, variable: tk.Variable | None = None,
               size: int = 10, color: str = INK, bold: bool = False, bg: str = WHITE, **kwargs: Any) -> tk.Label:
        return tk.Label(parent, text=text, textvariable=variable, bg=bg, fg=color,
                        font=(FONT, size, "bold" if bold else "normal"), anchor="w", **kwargs)

    def _track(self, name: str, widget: tk.Widget, state: str = "normal") -> tk.Widget:
        self.controls[name] = widget
        self._interactive.append((widget, state))
        return widget

    def _button(self, parent: tk.Misc, text: str, command: Callable, *, name: str,
                primary: bool = False) -> ttk.Button:
        button = ttk.Button(parent, text=text, command=command, style="Primary.TButton" if primary else "TButton")
        self._track(name, button)
        return button

    def _card(self, parent: tk.Misc, *, pady: tuple[int, int] = (0, 14)) -> tk.Frame:
        outer = tk.Frame(parent, bg=WHITE, highlightbackground=LINE, highlightthickness=1, bd=0)
        outer.pack(fill="x", pady=pady)
        inner = tk.Frame(outer, bg=WHITE)
        inner.pack(fill="both", expand=True, padx=20, pady=17)
        return inner

    def _build_ui(self) -> None:
        nav = tk.Frame(self, width=178, bg="#EEF0F3")
        nav.pack(side="left", fill="y")
        nav.pack_propagate(False)
        logo = tk.Canvas(nav, width=44, height=44, bg="#EEF0F3", highlightthickness=0)
        logo.pack(anchor="w", padx=23, pady=(29, 12))
        logo.create_rectangle(1, 1, 43, 43, fill=BLUE, outline=BLUE)
        logo.create_line(11, 28, 21, 12, 33, 29, fill=WHITE, width=2.5)
        logo.create_line(11, 28, 33, 29, fill=WHITE, width=2.5)
        for x, y in ((11, 28), (21, 12), (33, 29)):
            logo.create_rectangle(x - 2, y - 2, x + 2, y + 2, fill=WHITE, outline=WHITE)
        self._label(nav, "Unlimited", size=17, bold=True, bg="#EEF0F3").pack(anchor="w", padx=23)
        self._label(nav, "SVG STUDIO", size=9, color=MUTED, bg="#EEF0F3").pack(anchor="w", padx=24, pady=(2, 28))
        self.nav_buttons: dict[str, tk.Button] = {}
        for page, text in (("convert", "▧   图片转换"), ("assets", "↓   模型与下载")):
            button = tk.Button(nav, text=text, anchor="w", font=(FONT, 10, "bold"), relief="flat", bd=0,
                               padx=14, pady=12, cursor="hand2", command=lambda p=page: self.show_page(p))
            button.pack(fill="x", padx=12, pady=4)
            self.nav_buttons[page] = button
        foot = tk.Frame(nav, bg="#EEF0F3")
        foot.pack(side="bottom", fill="x", padx=23, pady=26)
        self._label(foot, "像素 → 路径", size=10, color=MUTED, bg="#EEF0F3").pack(anchor="w")
        self._label(foot, "本地创作 · 自由编辑", size=8, color=MUTED, bg="#EEF0F3").pack(anchor="w", pady=(5, 0))
        right = tk.Frame(self, bg=BG)
        right.pack(side="left", fill="both", expand=True)
        header = tk.Frame(right, bg=BG)
        header.pack(fill="x", padx=28, pady=(26, 20))
        titles = tk.Frame(header, bg=BG)
        titles.pack(side="left", fill="x", expand=True)
        self.page_title = self._label(titles, size=23, bold=True, bg=BG)
        self.page_title.pack(anchor="w")
        self.page_subtitle = self._label(titles, size=10, color=MUTED, bg=BG)
        self.page_subtitle.pack(anchor="w", pady=(6, 0))
        self.status_chip = self._label(header, "正在检查", size=9, bg=PALE_BLUE, color=BLUE, padx=12, pady=7)
        self.status_chip.pack(side="right", anchor="n", pady=6)
        self.page_container = tk.Frame(right, bg=BG)
        self.page_container.pack(fill="both", expand=True, padx=(28, 14), pady=(0, 16))
        self.pages = {name: _ScrollPage(self.page_container) for name in ("convert", "assets")}
        self.convert_tab = self.pages["convert"].content
        self.download_tab = self.pages["assets"].content
        self._build_convert_page(self.convert_tab)
        self._build_download_page(self.download_tab)

    def _build_preview(self, parent: tk.Misc, key: str, title: str, caption: tk.StringVar) -> None:
        card = tk.Frame(parent, bg=WHITE, highlightbackground=LINE, highlightthickness=1)
        card.grid(row=0, column=0 if key == "input" else 1, sticky="nsew", padx=(0, 7) if key == "input" else (7, 0))
        row = tk.Frame(card, bg=WHITE)
        row.pack(fill="x", padx=16, pady=(13, 9))
        self._label(row, title, size=11, bold=True).pack(side="left")
        self._label(row, "RASTER" if key == "input" else "VECTOR", size=8, color=MUTED).pack(side="right")
        canvas = tk.Canvas(card, height=187, bg="#F9FAFC", highlightthickness=0, bd=0)
        canvas.pack(fill="both", expand=True, padx=12)
        setattr(self, key + "_canvas", canvas)
        self.controls[key + "_preview"] = canvas
        canvas.bind("<Configure>", lambda _e, k=key: self._schedule_preview(k))
        if key == "input":
            canvas.configure(cursor="hand2")
            canvas.bind("<Button-1>", lambda _e: self._browse_input() if not self.busy else None)
        label = self._label(card, variable=caption, size=8, color=MUTED)
        label.pack(fill="x", padx=16, pady=(9, 12))
        label.bind("<Configure>", lambda e: label.configure(wraplength=max(160, e.width)))

    def _build_convert_page(self, parent: tk.Misc) -> None:
        previews = tk.Frame(parent, bg=BG)
        previews.pack(fill="x", pady=(0, 14))
        previews.columnconfigure((0, 1), weight=1, uniform="preview")
        self._build_preview(previews, "input", "原始图片", self.input_caption_var)
        self._build_preview(previews, "result", "矢量结果", self.result_caption_var)
        card = self._card(parent)
        first = tk.Frame(card, bg=WHITE)
        first.pack(fill="x", pady=(0, 13))
        self._button(first, "＋  选择图片", self._browse_input, name="select_input").pack(side="left")
        self._label(first, variable=self.input_var, color=MUTED, size=9, wraplength=560).pack(side="left", padx=13, fill="x", expand=True)
        form = tk.Frame(card, bg=WHITE)
        form.pack(fill="x")
        form.columnconfigure(1, weight=1)
        self._label(form, "输出路径", size=9).grid(row=0, column=0, sticky="w", padx=(0, 14))
        self.output_entry = ttk.Entry(form, textvariable=self.output_var)
        self._track("output_path", self.output_entry).grid(row=0, column=1, sticky="ew")
        self._button(form, "另存为…", self._browse_output, name="browse_output").grid(row=0, column=2, padx=(9, 0))
        options = tk.Frame(card, bg=WHITE)
        options.pack(fill="x", pady=(15, 0))
        self._label(options, "模式", size=9).pack(side="left", padx=(0, 10))
        mode = ttk.Combobox(options, textvariable=self.mode_var, values=("diagram", "illustration"), state="readonly", width=13)
        self._track("mode", mode, "readonly").pack(side="left")
        self._label(options, "色板", size=9).pack(side="left", padx=(23, 10))
        palette = ttk.Entry(options, textvariable=self.palette_var, width=12)
        self._track("palette", palette).pack(side="left")
        self._label(options, "留空保留原色 · 如 P01", size=8, color=MUTED).pack(side="left", padx=10)
        self._label(card, "diagram  精确图表 / 科研图      illustration  插画 / 自由形状", size=8, color=MUTED).pack(anchor="w", pady=(10, 0))
        advanced = self._fold(card, "advanced", "后端与高级设置")
        advanced.columnconfigure(1, weight=1)
        self._label(advanced, "推理后端", size=9).grid(row=0, column=0, sticky="w", padx=(0, 14), pady=5)
        backend = ttk.Combobox(advanced, textvariable=self.backend_var, values=("auto", "hf", "vllm", "remote", "vtracer"), state="readonly", width=16)
        self._track("backend", backend, "readonly").grid(row=0, column=1, sticky="w", pady=5)
        self._label(advanced, "auto 自动选择 · hf 本地模型 · vtracer 轻量描摹", size=8, color=MUTED).grid(row=1, column=1, sticky="w")
        for row, label, variable, name in ((2, "API 地址", self.api_base_var, "api_base"), (3, "API 密钥", self.api_key_var, "api_key")):
            self._label(advanced, label, size=9).grid(row=row, column=0, sticky="w", pady=5)
            entry = ttk.Entry(advanced, textvariable=variable, show="•" if name == "api_key" else "")
            self._track(name, entry).grid(row=row, column=1, sticky="ew", pady=5)
        self._label(advanced, "仅 remote / vllm 使用；密钥只保留在本次会话。", size=8, color=MUTED).grid(row=4, column=1, sticky="w")
        check = ttk.Checkbutton(advanced, text="同时生成并排对比 PNG", variable=self.compare_var)
        self._track("comparison", check).grid(row=5, column=1, sticky="w", pady=(8, 0))
        export = tk.Frame(advanced, bg=WHITE)
        export.grid(row=6, column=1, sticky="ew", pady=5)
        self._track("export", ttk.Checkbutton(export, text="导出为机制图素材", variable=self.export_var)).pack(side="left")
        self._track("export_name", ttk.Entry(export, textvariable=self.export_name_var, width=20)).pack(side="left", padx=12)
        action_card = self._card(self.pages["convert"].footer, pady=(0, 0))
        actions = tk.Frame(action_card, bg=WHITE)
        actions.pack(fill="x")
        self.convert_button = self._button(actions, "开始转换  →", self.start_convert, name="convert", primary=True)
        self.convert_button.pack(side="left")
        self.cancel_convert_button = ttk.Button(actions, text="取消", command=self.cancel_conversion, state="disabled")
        self.cancel_convert_button.pack(side="left", padx=8)
        self.open_compare_button = ttk.Button(actions, text="查看对比图", command=self._open_compare, state="disabled")
        self.open_compare_button.pack(side="right")
        self.open_output_button = ttk.Button(actions, text="打开 SVG", command=self._open_output, state="disabled")
        self.open_output_button.pack(side="right", padx=8)
        self.convert_progress = ttk.Progressbar(action_card, mode="determinate", maximum=100)
        self.convert_progress.pack(fill="x", pady=(15, 10))
        self._label(action_card, variable=self.convert_status_var, size=9, color=MUTED, wraplength=700).pack(anchor="w")
        log_frame = self._fold(card, "convert_log", "转换详情")
        self.convert_log = self._log(log_frame)

    def _build_download_page(self, parent: tk.Misc) -> None:
        health = self._card(parent)
        self._label(health, "本地运行环境", size=12, bold=True).pack(anchor="w")
        self._label(health, variable=self.asset_status_var, size=9, color=MUTED, wraplength=740).pack(anchor="w", pady=(7, 16))
        states = tk.Frame(health, bg=WHITE)
        states.pack(fill="x")
        for index, (title, variable) in enumerate((("01   模型文件", self.model_status_var), ("02   隔离运行时", self.runtime_status_var), ("03   GPU 加速", self.gpu_status_var))):
            states.columnconfigure(index, weight=1, uniform="health")
            box = tk.Frame(states, bg="#F7F8FA")
            box.grid(row=0, column=index, sticky="nsew", padx=(0, 9) if index < 2 else 0)
            self._label(box, title, size=8, color=MUTED, bg="#F7F8FA").pack(anchor="w", padx=12, pady=(11, 6))
            value = self._label(box, variable=variable, size=10, bold=True, bg="#F7F8FA", wraplength=215)
            value.pack(anchor="w", padx=12, pady=(0, 12))
            setattr(self, ("model", "runtime", "gpu")[index] + "_status_label", value)
        directory = self._card(parent)
        heading = tk.Frame(directory, bg=WHITE)
        heading.pack(fill="x")
        self._label(heading, "模型存储位置", size=12, bold=True).pack(side="left")
        self._label(heading, "已有模型？选择其上级资产目录", size=8, color=MUTED).pack(side="right")
        row = tk.Frame(directory, bg=WHITE)
        row.pack(fill="x", pady=(12, 10))
        self._track("asset_root", ttk.Entry(row, textvariable=self.asset_root_var)).pack(side="left", fill="x", expand=True)
        self._button(row, "浏览…", self._browse_asset_root, name="browse_assets").pack(side="left", padx=(8, 0))
        self._button(row, "保存目录", self.save_asset_root, name="save_assets").pack(side="left", padx=(8, 0))
        self._label(directory, variable=self.space_var, size=8, color=MUTED).pack(anchor="w")
        sources = tk.Frame(directory, bg=WHITE)
        sources.pack(fill="x", pady=(15, 0))
        sources.columnconfigure(1, weight=1)
        self._label(sources, "下载源", size=9).grid(row=0, column=0, sticky="w", padx=(0, 13))
        parser = setup_runtime.build_parser()
        choices = next((list(action.choices) for action in parser._actions if action.dest == "source" and action.choices), list(SOURCE_LABELS))
        self._source_choices = choices
        if self.source_var.get() not in choices:
            self.source_var.set(parser.get_default("source") or choices[0])
        self.source_box = ttk.Combobox(sources, textvariable=self.source_label_var,
                                      values=[SOURCE_LABELS.get(key, key) for key in choices], state="readonly", width=27)
        self._track("source", self.source_box, "readonly").grid(row=0, column=1, sticky="ew")
        self.source_box.bind("<<ComboboxSelected>>", self._select_source)
        self.source_var.trace_add("write", self._source_changed)
        self._source_changed()
        self._button(sources, "重新扫描", self.scan_assets, name="scan").grid(row=0, column=3)
        self._button(sources, "打开目录", self._open_asset_dir, name="open_assets").grid(row=0, column=2, padx=8)
        self._label(directory, variable=self.source_hint_var, size=8, color=MUTED, wraplength=710).pack(anchor="w", pady=(9, 0))
        progress = self._card(parent, pady=(0, 0))
        title = tk.Frame(progress, bg=WHITE)
        title.pack(fill="x")
        self._label(title, variable=self.setup_status_var, size=12, bold=True).pack(side="left")
        self._label(title, variable=self.percent_var, size=11, bold=True, color=BLUE).pack(side="right")
        self.setup_progress = ttk.Progressbar(progress, mode="determinate", maximum=100)
        self.setup_progress.pack(fill="x", pady=(17, 12))
        self._label(progress, variable=self.file_status_var, size=8, color=MUTED, wraplength=710).pack(anchor="w")
        metrics = tk.Frame(progress, bg=WHITE)
        metrics.pack(fill="x", pady=(14, 17))
        for index, (title_text, variable) in enumerate((("已下载", self.transfer_var), ("下载速度", self.speed_var), ("预计剩余", self.eta_var))):
            metrics.columnconfigure(index, weight=1, uniform="metrics")
            cell = tk.Frame(metrics, bg=WHITE)
            cell.grid(row=0, column=index, sticky="ew")
            self._label(cell, title_text, size=8, color=MUTED).pack(anchor="w")
            self._label(cell, variable=variable, size=10, bold=True).pack(anchor="w", pady=(5, 0))
        self.setup_error_label = self._label(progress, variable=self.setup_error_var, size=9, color=RED, wraplength=710)
        self.setup_error_label.pack(anchor="w")
        buttons = self._card(self.pages["assets"].footer, pady=(0, 0))
        self.setup_button = self._button(buttons, "下载并配置环境", self.start_setup, name="setup", primary=True)
        self.setup_button.pack(side="left")
        self.pause_button = ttk.Button(buttons, text="暂停下载", command=self.pause_setup, state="disabled")
        self.pause_button.pack(side="left", padx=9)
        self._label(buttons, "仅点击后下载 · 已有文件会复用", size=8, color=MUTED).pack(side="right")
        log_frame = self._fold(progress, "setup_log", "下载与安装详情")
        self.setup_log = self._log(log_frame)

    def _log(self, parent: tk.Misc) -> ScrolledText:
        widget = ScrolledText(parent, height=8, wrap="word", font=("Consolas", 9), bg="#F7F8FA", fg=MUTED,
                              relief="flat", bd=0, padx=11, pady=9, state="disabled")
        widget.pack(fill="x", expand=True)
        return widget

    def _fold(self, parent: tk.Misc, name: str, title: str) -> tk.Frame:
        wrapper = tk.Frame(parent, bg=WHITE)
        wrapper.pack(fill="x", pady=(11, 0))
        button = tk.Button(wrapper, text="＋  " + title, relief="flat", bd=0, bg=WHITE, fg=MUTED,
                           activebackground=WHITE, activeforeground=BLUE, font=(FONT, 9), cursor="hand2", anchor="w",
                           command=lambda: self.toggle_section(name), padx=0, pady=4)
        button.pack(fill="x")
        content = tk.Frame(wrapper, bg=WHITE)
        self._folds[name] = (button, content, title)
        self.controls[name + "_toggle"] = button
        return content

    def toggle_section(self, name: str) -> None:
        button, content, title = self._folds[name]
        if name in self._fold_open:
            self._fold_open.remove(name)
            content.pack_forget()
            button.configure(text="＋  " + title)
        else:
            self._fold_open.add(name)
            content.pack(fill="x", pady=(8, 0))
            button.configure(text="−  " + title)

    def show_page(self, page: str) -> None:
        if page not in self.pages:
            raise ValueError("page must be 'convert' or 'assets'")
        for other in self.pages.values():
            other.pack_forget()
        self.pages[page].pack(fill="both", expand=True)
        self.current_page = page
        self.page_title.configure(text="图片转 SVG" if page == "convert" else "模型与下载")
        self.page_subtitle.configure(text="让图片成为干净、分层、可编辑的矢量图。" if page == "convert" else "一次准备，持续创作。模型与运行环境保存在你选择的位置。")
        for key, button in self.nav_buttons.items():
            selected = key == page
            button.configure(bg=WHITE if selected else "#EEF0F3", fg=BLUE if selected else MUTED,
                             activebackground=WHITE, activeforeground=BLUE)

    def _mousewheel(self, event: tk.Event) -> None:
        if isinstance(event.widget, (tk.Text, ttk.Combobox)):
            return
        self.pages[self.current_page].wheel(event)

    def _set_chip(self, text: str, state: str = "neutral") -> None:
        foreground, background = {"ready": (GREEN, "#E7F2EB"), "warning": (AMBER, "#FBF0DE"),
                                  "error": (RED, "#FAEAEA")}.get(state, (BLUE, PALE_BLUE))
        self.status_chip.configure(text="●  " + text, fg=foreground, bg=background)

    def _source_changed(self, *_unused: Any) -> None:
        key = self.source_var.get()
        self.source_label_var.set(SOURCE_LABELS.get(key, key))
        self.source_hint_var.set(SOURCE_HINTS.get(key, key))

    def _select_source(self, _event: tk.Event | None = None) -> None:
        selected = self.source_label_var.get()
        for key in self._source_choices:
            if SOURCE_LABELS.get(key, key) == selected:
                self.source_var.set(key)
                break

    def _schedule_preview(self, key: str) -> None:
        if key in self._resize_jobs:
            self.after_cancel(self._resize_jobs[key])
        self._resize_jobs[key] = self.after(60, lambda: self._draw_preview(key))

    def _draw_preview(self, key: str) -> None:
        pending = self._resize_jobs.pop(key, None)
        if pending:
            self.after_cancel(pending)
        canvas = getattr(self, key + "_canvas")
        canvas.delete("all")
        width, height = max(100, canvas.winfo_width()), max(100, canvas.winfo_height())
        if key in self._images:
            picture = ImageOps.contain(self._images[key], (max(1, width - 24), max(1, height - 20)), Image.Resampling.LANCZOS)
            photo = ImageTk.PhotoImage(picture, master=self)
            self._photos[key] = photo
            canvas.create_image(width / 2, height / 2, image=photo)
        else:
            cx, cy = width / 2, height / 2 - 18
            if key == "input":
                canvas.create_rectangle(cx - 22, cy - 18, cx + 22, cy + 16, outline="#B4C2D6", width=2)
                canvas.create_oval(cx + 8, cy - 10, cx + 13, cy - 5, fill="#B4C2D6", outline="")
                canvas.create_line(cx - 21, cy + 13, cx - 7, cy - 1, cx + 3, cy + 8, cx + 10, cy + 2, cx + 21, cy + 15, fill="#B4C2D6", width=2)
            else:
                canvas.create_line(cx - 24, cy + 16, cx - 8, cy - 19, cx + 23, cy + 13, cx - 24, cy + 16, fill="#B4C2D6", width=2)
                for x, y in ((cx - 24, cy + 16), (cx - 8, cy - 19), (cx + 23, cy + 13)):
                    canvas.create_rectangle(x - 3, y - 3, x + 3, y + 3, fill="#F9FAFC", outline="#9BACBF")
            canvas.create_text(cx, cy + 49, text="点击选择一张图片" if key == "input" else "你的矢量作品将在这里出现", fill=MUTED, font=(FONT, 10))

    def select_input(self, path: str | Path) -> bool:
        """Public UI/test hook. Returns False without changing selection on error."""
        if self.busy:
            return False
        selected = Path(path).expanduser()
        try:
            with Image.open(selected) as image:
                image = ImageOps.exif_transpose(image)
                size = image.size
                preview = image.convert("RGBA")
                preview.thumbnail((1600, 1200), Image.Resampling.LANCZOS)
                background = Image.new("RGBA", preview.size, WHITE)
                background.alpha_composite(preview)
                self._images["input"] = background.convert("RGB")
        except (OSError, ValueError, Image.DecompressionBombError) as exc:
            self.convert_status_var.set("图片读取失败：" + str(exc))
            return False
        previous = self.input_var.get()
        old_output = self.output_var.get()
        self.input_var.set(str(selected.resolve()))
        if not old_output or (previous and old_output == str(Path(previous).with_suffix(".svg"))):
            self.output_var.set(str(selected.resolve().with_suffix(".svg")))
        self.input_caption_var.set(f"{selected.name}  ·  {size[0]} × {size[1]} px")
        self._images.pop("result", None)
        self._photos.pop("result", None)
        self.last_output = None
        self.last_compare = None
        self.result_caption_var.set("转换完成后显示预览")
        self.open_output_button.configure(state="disabled")
        self.open_compare_button.configure(state="disabled")
        self.convert_status_var.set("图片已选好，可以开始转换。")
        self.convert_progress.configure(value=0)
        self._draw_preview("input")
        self._draw_preview("result")
        return True

    def _browse_input(self) -> None:
        selected = filedialog.askopenfilename(parent=self, title="选择输入图片", filetypes=[("图片", "*.png *.jpg *.jpeg *.webp *.bmp"), ("所有文件", "*.*")])
        if selected:
            self.select_input(selected)

    def _browse_output(self) -> None:
        selected = filedialog.asksaveasfilename(parent=self, title="保存 SVG", defaultextension=".svg", filetypes=[("SVG 矢量图", "*.svg")])
        if selected:
            self.output_var.set(selected)

    def _browse_asset_root(self) -> None:
        selected = filedialog.askdirectory(parent=self, title="选择资产目录（包含 model 和隔离环境的文件夹）")
        if selected:
            self.asset_root_var.set(selected)
            self.asset_status_var.set("目录已选择，扫描中；点击“保存目录”记住此位置。")
            self.scan_assets(route=False)

    def _persist_preferences(self) -> bool:
        root = self.asset_root_var.get().strip()
        if not root:
            self.asset_status_var.set("先选择模型和运行环境的存储目录。")
            return False
        try:
            root = os.path.abspath(Path(root).expanduser())
            paths.save_config({"asset_root": root, "source": self.source_var.get()})
            self.asset_root_var.set(root)
            return True
        except (OSError, ValueError) as exc:
            self.asset_status_var.set("目录保存失败：" + str(exc))
            return False

    def save_asset_root(self) -> None:
        if not self.busy and self._persist_preferences():
            self.asset_status_var.set("目录已保存。正在检查本地文件…")
            self.scan_assets(route=False)

    def _open_path(self, path: Path | None) -> None:
        if not path or not path.exists():
            return
        try:
            if os.name == "nt":
                os.startfile(str(path.resolve()))  # type: ignore[attr-defined]
            else:
                import webbrowser
                webbrowser.open(path.resolve().as_uri())
        except OSError as exc:
            messagebox.showerror("打开文件", str(exc), parent=self)

    def _open_asset_dir(self) -> None:
        root = Path(self.asset_root_var.get()).expanduser()
        if root.is_dir():
            self._open_path(root)
        else:
            self.asset_status_var.set("目录尚未创建；开始配置时会自动创建。")

    def _open_output(self) -> None:
        self._open_path(self.last_output)

    def _open_compare(self) -> None:
        self._open_path(self.last_compare)

    def _set_busy(self, task: str | None) -> None:
        self.busy = task
        for widget, normal in self._interactive:
            widget.configure(state="disabled" if task else normal)
        self.pause_button.configure(state="normal" if task == "setup" else "disabled")
        self.cancel_convert_button.configure(state="normal" if task == "convert" else "disabled")
        if task:
            self._set_chip({"scan": "正在检查", "setup": "环境准备中", "convert": "正在转换"}[task])

    def _launch(self, task: str, target: Callable[[], Any]) -> bool:
        if self.busy:
            return False
        self._set_busy(task)
        self.cancel_event = threading.Event()

        def runner() -> None:
            try:
                result = target()
                self.output_queue.put(("done", task, {"result": result}))
            except BaseException as exc:
                # SetupPaused is shared by all setup paths; cancellation remains cooperative.
                paused = exc.__class__.__name__ == "SetupPaused"
                cancelled = paused or self.cancel_event.is_set()
                text = str(exc)
                if isinstance(exc, SystemExit):
                    if exc.code in (0, None):
                        self.output_queue.put(("done", task, {"result": 0}))
                        return
                    text = str(exc.code)
                self.output_queue.put(("done", task, {"error": _redact(text, self._secrets), "cancelled": cancelled,
                                                       "trace": _redact(traceback.format_exc(), self._secrets)}))

        self.worker = threading.Thread(target=runner, name="svg-" + task, daemon=True)
        self.worker.start()
        return True

    def scan_assets(self, *, route: bool = True) -> bool:
        if self.busy:
            return False
        selected = self.asset_root_var.get().strip()
        root = Path(os.path.abspath(Path(selected).expanduser())) if selected else paths.resolve_asset_root()
        self.asset_status_var.set("正在后台检查模型、隔离运行时与 GPU…")
        self._scan_route = route

        def scan() -> dict[str, Any]:
            report = doctor.run_doctor(asset_root=root, deep=True)
            candidate = root
            while not candidate.exists() and candidate.parent != candidate:
                candidate = candidate.parent
            try:
                report["free_bytes"] = shutil.disk_usage(candidate).free
            except OSError:
                pass
            return report

        return self._launch("scan", scan)

    def _apply_report(self, report: dict[str, Any]) -> None:
        self.report = report
        for key, label in (("model_detail", "模型检查"), ("runtime_detail", "运行时检查")):
            if report.get(key):
                self._append_log(self.setup_log, f"[{label}] {report[key]}\n")
        model = bool(report.get("model_ready", report.get("weights_ready", False)))
        runtime = bool(report.get("runtime_ready", report.get("venv_ready", False)))
        ready = bool(report.get("local_assets_ready", model and runtime))
        gpu = report.get("gpu") or {}
        self.model_status_var.set("已就绪" if model else "待下载 · 约 6.7 GB")
        self.runtime_status_var.set("已就绪" if runtime else "待配置")
        self.model_status_label.configure(fg=GREEN if model else AMBER)
        self.runtime_status_label.configure(fg=GREEN if runtime else AMBER)
        if gpu.get("available"):
            vram = float(gpu.get("vram_mb") or 0) / 1024
            self.gpu_status_var.set(f"{gpu.get('name') or 'NVIDIA GPU'}\n{vram:.1f} GB 显存")
            self.gpu_status_label.configure(fg=GREEN if vram >= 11 else AMBER)
        else:
            self.gpu_status_var.set("未检测到 NVIDIA GPU")
            self.gpu_status_label.configure(fg=MUTED)
        if ready:
            self.asset_status_var.set("本地模型与运行时已就绪。" + ("可开始转换。" if gpu.get("available") else "本地 AI 推理需要 NVIDIA GPU；也可选择远程后端。"))
            self._set_chip("环境已就绪", "ready")
        else:
            missing = "、".join(name for name, present in (("模型", model), ("运行时", runtime)) if not present)
            self.asset_status_var.set(f"还需准备{missing}。已有文件可选择目录复用；下载不会自动开始。")
            self._set_chip("环境待准备", "warning")
        free = report.get("free_bytes")
        self.space_var.set("模型约 6.7 GB · 建议至少预留 25 GB" + (f" · 当前可用 {_bytes(free)}" if free is not None else " 空余空间"))
        if self._scan_route:
            self.show_page("convert" if ready else "assets")

    def _progress_callback(self, task: str) -> Callable[[dict[str, Any]], None]:
        secrets = self._secrets

        def progress(data: dict[str, Any]) -> None:
            clean = {key: _redact(value, secrets) if isinstance(value, str) else value for key, value in dict(data).items()}
            self.output_queue.put(("progress", task, clean))

        return progress

    def start_setup(self) -> bool:
        if self.busy:
            return False
        if not self._persist_preferences():
            return False
        self.show_page("assets")
        self.update_idletasks()
        self.pages["assets"].canvas.yview_moveto(1.0)
        args = ["--source", self.source_var.get(), "--asset-root", self.asset_root_var.get().strip()]
        self._last_setup_args = args[:]
        self._setup_state = "running"
        self.setup_error_var.set("")
        self.setup_status_var.set("准备下载与隔离环境…")
        self.file_status_var.set("正在读取本地文件与下载信息")
        self.percent_var.set("准备中")
        self.speed_var.set("—")
        self.eta_var.set("估算中")
        self._clear_log(self.setup_log)
        self._secrets = ()
        self.setup_button.configure(text="下载进行中")
        self.setup_progress.configure(mode="indeterminate", value=0)
        self.setup_progress.start(15)

        def install() -> int:
            redirect = _TextRedirect(lambda text: self.output_queue.put(("log", "setup", text)), ())
            try:
                with contextlib.redirect_stdout(redirect), contextlib.redirect_stderr(redirect):
                    return setup_runtime.main(args, progress=self._progress_callback("setup"), cancel_event=self.cancel_event)
            finally:
                redirect.flush()

        return self._launch("setup", install)

    def pause_setup(self) -> None:
        if self.busy == "setup":
            self.cancel_event.set()
            self.pause_button.configure(state="disabled")
            self.setup_status_var.set("正在暂停，保留已下载文件…")

    def cancel_conversion(self) -> None:
        if self.busy == "convert":
            self.cancel_event.set()
            self.cancel_convert_button.configure(state="disabled")
            self.convert_status_var.set("正在取消，等待当前操作安全结束…")

    def start_convert(self) -> bool:
        if self.busy:
            return False
        source = self.input_var.get().strip()
        output = self.output_var.get().strip()
        if not source or not Path(source).is_file():
            self.convert_status_var.set("先选择一张有效图片。")
            return False
        if not output:
            self.convert_status_var.set("选择 SVG 的保存位置。")
            return False
        output_path = Path(output).expanduser().resolve()
        if output_path == Path(source).resolve():
            self.convert_status_var.set("输出路径应与原图不同。")
            return False
        if output_path.exists() and not messagebox.askyesno("覆盖 SVG？", f"已有同名文件：{output_path.name}\n是否替换它？", parent=self):
            return False
        backend = self.backend_var.get()
        args = [source, "-o", str(output_path), "--backend", backend, "--mode", self.mode_var.get(), "--asset-root", self.asset_root_var.get().strip(), "--json"]
        palette = self.palette_var.get().strip()
        if palette:
            args.extend(["--palette", palette])
        compare_path = output_path.with_name(output_path.stem + "_compare.png") if self.compare_var.get() else None
        if compare_path:
            args.extend(["--compare-png", str(compare_path)])
        if self.export_var.get():
            args.extend(["--export-mechanism-asset", self.export_name_var.get().strip() or "custom_vector"])
        key = self.api_key_var.get().strip()
        self._secrets = (key,) if key else ()
        if backend in ("remote", "vllm"):
            args.extend(["--api-base", self.api_base_var.get().strip(), "--api-key", key or "EMPTY"])
        self.last_output = None
        self.last_compare = None
        self.open_output_button.configure(state="disabled")
        self.open_compare_button.configure(state="disabled")
        self._images.pop("result", None)
        self._draw_preview("result")
        self.result_caption_var.set("正在生成可编辑 SVG…")
        self.convert_status_var.set("准备图片与推理后端…")
        self.convert_progress.configure(mode="indeterminate", value=0)
        self.convert_progress.start(15)
        self._clear_log(self.convert_log)
        self.show_page("convert")

        def convert() -> dict[str, Any]:
            redirect = _TextRedirect(lambda text: self.output_queue.put(("log", "convert", text)), self._secrets)
            try:
                with contextlib.redirect_stdout(redirect), contextlib.redirect_stderr(redirect):
                    code = cli.main(args, progress=self._progress_callback("convert"), cancel_event=self.cancel_event)
                    if code == 0 and output_path.is_file():
                        if not self.cancel_event.is_set():
                            self.output_queue.put(("progress", "convert", {"phase": "render", "message": "SVG 已保存，正在生成预览…"}))
                            try:
                                preview = self._load_result_preview(output_path, compare_path)
                                self.output_queue.put(("preview", "result", preview))
                            except Exception as exc:
                                self.output_queue.put(("log", "convert", "预览未生成，SVG 已保存：" + _redact(str(exc), self._secrets) + "\n"))
                        return {"code": code, "output": str(output_path), "comparison": str(compare_path) if compare_path and compare_path.is_file() else None}
                    return {"code": code}
            finally:
                redirect.flush()

        return self._launch("convert", convert)

    @staticmethod
    def _load_result_preview(output: Path, comparison: Path | None) -> Image.Image:
        # Reuse the right panel of the existing comparison, avoiding another renderer.
        if comparison and comparison.is_file():
            with Image.open(comparison) as image:
                panel_width = (image.width - 84) // 2
                return image.crop((panel_width + 56, 74, image.width - 28, image.height - 28)).convert("RGB")
        try:
            from . import svg_postprocess
        except ImportError:
            import svg_postprocess  # type: ignore
        with tempfile.TemporaryDirectory(prefix="svg-ui-preview-") as temporary:
            preview_path = Path(temporary) / "preview.png"
            svg_postprocess.rasterize_svg_to_png(output, preview_path, width=900)
            with Image.open(preview_path) as image:
                return image.convert("RGB")

    @staticmethod
    def _clear_log(widget: ScrolledText) -> None:
        widget.configure(state="normal")
        widget.delete("1.0", "end")
        widget.configure(state="disabled")

    @staticmethod
    def _append_log(widget: ScrolledText, text: str) -> None:
        widget.configure(state="normal")
        widget.insert("end", text)
        # Bound the visible log so long installs cannot grow the Tk widget forever.
        lines = int(widget.index("end-1c").split(".")[0])
        if lines > 1800:
            widget.delete("1.0", f"{lines - 1500}.0")
        widget.see("end")
        widget.configure(state="disabled")

    def _apply_progress(self, task: str, data: dict[str, Any]) -> None:
        phase = str(data.get("phase", ""))
        message = str(data.get("message") or PHASE_LABELS.get(phase, phase))
        if message:
            (self.setup_status_var if task == "setup" else self.convert_status_var).set(message)
        if task == "convert":
            if data.get("output"):
                self.last_output = Path(str(data["output"]))
            comparison = data.get("comparison") or data.get("comparison_png")
            if comparison:
                self.last_compare = Path(str(comparison))
            return
        filename = data.get("filename")
        if filename:
            part = f" · {data['part']}/{data['parts']}" if data.get("part") and data.get("parts") else ""
            self.file_status_var.set(f"文件 / 分卷  {Path(str(filename)).name}{part}")
        total = data.get("total")
        downloaded = data.get("downloaded")
        if total and downloaded is not None:
            try:
                percent = min(100.0, max(0.0, float(downloaded) / float(total) * 100))
                self.setup_progress.stop()
                self.setup_progress.configure(mode="determinate", value=percent)
                self.percent_var.set(f"{percent:.1f}%")
                self.transfer_var.set(f"{_bytes(downloaded)} / {_bytes(total)}")
            except (ValueError, TypeError, ZeroDivisionError):
                pass
        elif downloaded is not None:
            self.transfer_var.set(_bytes(downloaded))
            self.percent_var.set("下载中")
            if str(self.setup_progress["mode"]) != "indeterminate":
                self.setup_progress.configure(mode="indeterminate")
                self.setup_progress.start(15)
        elif phase not in ("download", "downloading"):
            self.percent_var.set(PHASE_LABELS.get(phase, "处理中"))
            if str(self.setup_progress["mode"]) != "indeterminate":
                self.setup_progress.configure(mode="indeterminate")
                self.setup_progress.start(15)
        if "speed" in data:
            self.speed_var.set(_bytes(data["speed"]) + "/s" if data["speed"] else "—")
        if "eta" in data:
            self.eta_var.set(_eta(data["eta"]))
        if data.get("retry"):
            self.setup_error_var.set(f"正在重试 {data['retry']} / {data.get('retries', '—')} · {message}")
        elif phase not in ("error", "retry"):
            self.setup_error_var.set("")

    def _finish_task(self, task: str, payload: dict[str, Any]) -> None:
        self.setup_progress.stop()
        self.convert_progress.stop()
        cancelled = bool(payload.get("cancelled"))
        result = payload.get("result")
        code = result.get("code", 0) if isinstance(result, dict) and task == "convert" else result
        if task != "scan" and not payload.get("error") and code not in (0, None):
            payload["error"] = f"任务退出码 {code}，可展开详情查看原因。"
            cancelled = cancelled or self.cancel_event.is_set()
        self._set_busy(None)
        if self._closing:
            self.destroy()
            return
        if task == "scan":
            if payload.get("error"):
                self.asset_status_var.set("环境检查失败：" + payload["error"])
                self._set_chip("检查未完成", "warning")
                self.show_page("assets")
            else:
                self._apply_report(result or {})
            return
        if cancelled:
            if task == "setup":
                self._setup_state = "paused"
                self.setup_status_var.set("已暂停 · 下载文件保留，依赖安装可利用缓存重试")
                self.setup_button.configure(text="继续下载")
                self.percent_var.set("已暂停")
                self.setup_error_var.set("")
            else:
                self.convert_status_var.set("转换已取消。")
                self.result_caption_var.set("本次转换已取消")
            self._set_chip("任务已暂停" if task == "setup" else "任务已取消", "warning")
            return
        if payload.get("error"):
            error = payload["error"]
            self._append_log(self.setup_log if task == "setup" else self.convert_log, payload.get("trace", error) + "\n")
            self._set_chip("任务未完成", "error")
            if task == "setup":
                self._setup_state = "failed"
                self.setup_status_var.set("下载 / 配置未完成")
                self.setup_error_var.set(error[-650:])
                self.setup_button.configure(text="重试下载")
                self.percent_var.set("待重试")
            else:
                self.convert_status_var.set(error[-350:])
                self.result_caption_var.set("转换未完成 · 见下方详情")
            return
        if task == "setup":
            self._setup_state = "complete"
            self.setup_progress.configure(mode="determinate", value=100)
            self.setup_status_var.set("下载与配置完成，正在检查环境…")
            self.percent_var.set("100%")
            self.setup_button.configure(text="检查 / 补全环境")
            self.scan_assets(route=True)
        else:
            output = result.get("output") if isinstance(result, dict) else None
            if output:
                self.last_output = Path(output)
                self.output_var.set(output)
            comparison = result.get("comparison") if isinstance(result, dict) else None
            if comparison:
                self.last_compare = Path(comparison)
            exists = bool(self.last_output and self.last_output.is_file())
            self.open_output_button.configure(state="normal" if exists else "disabled")
            self.open_compare_button.configure(state="normal" if self.last_compare and self.last_compare.is_file() else "disabled")
            self.convert_progress.configure(mode="determinate", value=100 if exists else 0)
            self.convert_status_var.set("转换完成 · SVG 已保存，可继续编辑或查看对比图。" if exists else "任务结束，尚未检测到输出文件；请查看详情。")
            self.result_caption_var.set(self.last_output.name if exists else "尚未生成预览")
            self._set_chip("转换完成" if exists else "检查输出", "ready" if exists else "warning")

    def _drain_queue(self) -> None:
        if self._destroyed:
            return
        try:
            for _ in range(160):
                kind, task, payload = self.output_queue.get_nowait()
                if kind == "log":
                    self._append_log(self.setup_log if task == "setup" else self.convert_log, payload)
                elif kind == "progress":
                    self._apply_progress(task, payload)
                elif kind == "preview":
                    self._images[task] = payload
                    self._draw_preview(task)
                elif kind == "done":
                    self._finish_task(task, payload)
                    if self._destroyed:
                        return
        except queue.Empty:
            pass
        self._queue_after = self.after(70, self._drain_queue)

    def _on_close(self) -> None:
        if not self.busy:
            self.destroy()
            return
        if self.busy == "scan":
            # The read-only scan owns no resources requiring cancellation.
            self.destroy()
            return
        if self.busy == "setup":
            answer = messagebox.askokcancel("暂停并退出？", "模型下载文件会保留；依赖安装下次利用缓存重试。\n暂停当前任务后关闭窗口。", parent=self)
            if answer:
                self._closing = True
                self.pause_setup()
                self._set_chip("正在暂停并退出", "warning")
        elif messagebox.askyesno("转换仍在进行", "要取消当前转换并退出吗？\n选择“否”将继续等待转换完成。", parent=self):
            self._closing = True
            self.cancel_conversion()
            self._set_chip("正在取消并退出", "warning")

    def destroy(self) -> None:
        if self._destroyed:
            return
        self._destroyed = True
        if self._queue_after:
            self.after_cancel(self._queue_after)
        if self._initial_after:
            self.after_cancel(self._initial_after)
        for job in self._resize_jobs.values():
            self.after_cancel(job)
        self._resize_jobs.clear()
        super().destroy()


def main() -> int:
    """Always launch the graphical application; CLI dispatch belongs to entrypoint."""
    app = UnlimitedSVGApp()
    app.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
