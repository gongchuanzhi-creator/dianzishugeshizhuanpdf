# -*- coding: utf-8 -*-
"""
AZW3 → PDF 转换器（Windows 图形界面）

功能：
  * 支持把 .azw3（以及 .mobi / .azw / .prc）文件直接拖进窗口，可批量
  * 选择输出目录，或与源文件放在一起
  * 纸张（A4/A5/B5/16开/Letter）、页边距、字号、封面页、目录页、每章分页
  * 转换流程：内置解析器还原 XHTML + 图片 → Edge/Chrome 无头模式打印为 PDF
  * 完全不联网、不需要 Calibre；除 Edge（Windows 自带）外无第三方依赖

命令行模式（便于批处理或自测）：
  python AZW3转PDF.py --cli 输入.azw3 [-o 输出.pdf] [--size A4] [--margin normal]
"""

import ctypes
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import azw3_reader as reader

APP_TITLE = "AZW3 转 PDF 转换器"
SUPPORTED_EXT = (".azw3", ".azw", ".mobi", ".prc")
PAGE_SIZES = ("A4", "A5", "B5", "16开", "Letter")
MARGINS = {
    "窄（12mm）": (12, 10, 12, 10),
    "常规（18mm）": (18, 16, 18, 16),
    "宽（25mm）": (25, 22, 25, 22),
}
ACCENT = "#2563eb"
ACCENT_DARK = "#1d4ed8"
BG = "#f5f6f8"


# --------------------------------------------------------------------------
# 确认打印引擎（Edge / Chrome）
# --------------------------------------------------------------------------
def find_browser():
    candidates = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ]
    env_dirs = [
        os.path.join(os.environ.get("PROGRAMFILES(X86)", ""), r"Microsoft\Edge\Application\msedge.exe"),
        os.path.join(os.environ.get("PROGRAMFILES", ""), r"Microsoft\Edge\Application\msedge.exe"),
    ]
    for path in candidates + env_dirs:
        if path and os.path.isfile(path):
            return path
    for exe in ("msedge.exe", "chrome.exe"):
        found = shutil.which(exe)
        if found:
            return found
    return None


def render_pdf(html_path, pdf_path, browser, timeout=180):
    """用无头浏览器把 HTML 打印成 PDF。"""
    profile = tempfile.mkdtemp(prefix="azw3pdf_profile_")
    url = "file:///" + os.path.abspath(html_path).replace("\\", "/")
    cmd = [
        browser,
        "--headless=new",
        "--disable-gpu",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-extensions",
        "--disable-background-networking",
        "--no-pdf-header-footer",
        "--run-all-compositor-stages-before-draw",
        "--virtual-time-budget=30000",
        "--user-data-dir=" + profile,
        "--print-to-pdf=" + os.path.abspath(pdf_path),
        url,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if not os.path.isfile(pdf_path) or os.path.getsize(pdf_path) < 1024:
            detail = (proc.stderr or b"").decode("utf-8", "replace")[-500:]
            raise RuntimeError("浏览器没有生成 PDF。%s" % detail)
    finally:
        shutil.rmtree(profile, ignore_errors=True)


# --------------------------------------------------------------------------
# 单个文件转换
# --------------------------------------------------------------------------
def convert_file(src, pdf_path, options, browser=None, progress=None):
    """把 src 转成 pdf_path，返回 (书名, 章节数, 耗时秒)。"""
    browser = browser or find_browser()
    if not browser:
        raise RuntimeError("没有找到 Edge 或 Chrome 浏览器，无法打印 PDF")

    started = time.time()
    tmpdir = tempfile.mkdtemp(prefix="azw3pdf_work_")
    try:
        if progress:
            progress(0.15, "解析电子书（正文 / 图片 / 样式）")
        info = reader.convert_azw3_to_html(
            src, tmpdir,
            toc=options.get("toc", False),
            cover=options.get("cover", True),
            chapter_breaks=options.get("breaks", True),
            page_size=options.get("size", "A4"),
            page_margin=options.get("margin", (18, 16, 18, 16)),
            font_size=options.get("font_size", 11),
            line_height=options.get("line_height", 1.75),
        )
        if progress:
            progress(0.6, "排版并打印 PDF（%d 个章节）" % info["chapters"])
        render_pdf(info["html"], pdf_path, browser)
        if progress:
            progress(1.0, "完成")
        return info["title"], info["chapters"], time.time() - started, info.get("warnings", [])
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def safe_filename(name):
    name = re.sub(r'[\\/:*?"<>|]', "_", name).strip().strip(".")
    return (name or "output")[:120]


def unique_path(folder, stem, ext=".pdf"):
    path = os.path.join(folder, safe_filename(stem) + ext)
    i = 2
    while os.path.exists(path):
        path = os.path.join(folder, safe_filename(stem) + " (%d)%s" % (i, ext))
        i += 1
    return path


def looks_like_ebook(path):
    try:
        with open(path, "rb") as f:
            head = f.read(68)
    except OSError:
        return False
    return head[0x3C:0x40] == b"BOOK" and head[0x40:0x44] == b"MOBI"


def is_encrypted(path):
    """DRM 判断：PDB 头部 0x4E 处是第 0 条记录偏移，记录内 0x0C 处是加密类型。"""
    try:
        with open(path, "rb") as f:
            head = f.read(0x52)
            if len(head) < 0x52 or head[0x3C:0x40] != b"BOOK":
                return False
            rec0 = int.from_bytes(head[0x4E:0x52], "big")
            f.seek(rec0 + 0x0C)
            return int.from_bytes(f.read(2), "big") != 0
    except (OSError, ValueError):
        return False


# --------------------------------------------------------------------------
# Windows 原生拖拽（WM_DROPFILES，不依赖第三方库）
# --------------------------------------------------------------------------
class WindowsDropTarget(object):
    WM_DROPFILES = 0x0233
    GWL_WNDPROC = -4

    def __init__(self, root, on_drop):
        self.ok = False
        self._on_drop = on_drop
        self._wndproc_ref = None
        try:
            self.user32 = ctypes.WinDLL("user32", use_last_error=True)
            self.shell32 = ctypes.WinDLL("shell32", use_last_error=True)
            hwnd = self.user32.GetAncestor(root.winfo_id(), 2)  # GA_ROOT
            if not hwnd:
                hwnd = root.winfo_id()
            self.hwnd = hwnd

            LRESULT = ctypes.c_ssize_t
            WNDPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_void_p, ctypes.c_uint,
                                         ctypes.c_size_t, ctypes.c_ssize_t)

            self.user32.SetWindowLongPtrW.restype = ctypes.c_void_p
            self.user32.SetWindowLongPtrW.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p)
            self.user32.CallWindowProcW.restype = LRESULT
            self.user32.CallWindowProcW.argtypes = (ctypes.c_void_p, ctypes.c_void_p,
                                                    ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t)
            self.shell32.DragQueryFileW.argtypes = (ctypes.c_void_p, ctypes.c_uint,
                                                    ctypes.c_wchar_p, ctypes.c_uint)
            self.shell32.DragFinish.argtypes = (ctypes.c_void_p,)

            self._old_proc = self.user32.SetWindowLongPtrW(
                ctypes.c_void_p(hwnd), self.GWL_WNDPROC, None)

            def _proc(h, msg, wparam, lparam):
                if msg == self.WM_DROPFILES:
                    try:
                        self._handle_drop(wparam)
                    except Exception:
                        traceback.print_exc()
                    return 0
                return self.user32.CallWindowProcW(self._old_proc, h, msg, wparam, lparam)

            self._wndproc_ref = WNDPROC(_proc)
            self.user32.SetWindowLongPtrW(ctypes.c_void_p(hwnd), self.GWL_WNDPROC,
                                          ctypes.cast(self._wndproc_ref, ctypes.c_void_p))
            self.shell32.DragAcceptFiles(ctypes.c_void_p(hwnd), True)
            self.ok = True
        except Exception:
            self.ok = False

    def _handle_drop(self, hdrop):
        count = self.shell32.DragQueryFileW(ctypes.c_void_p(hdrop), 0xFFFFFFFF, None, 0)
        paths = []
        for i in range(count):
            buf = ctypes.create_unicode_buffer(1024)
            self.shell32.DragQueryFileW(ctypes.c_void_p(hdrop), i, buf, 1024)
            if buf.value:
                paths.append(buf.value)
        self.shell32.DragFinish(ctypes.c_void_p(hdrop))
        if paths:
            self._on_drop(paths)


# --------------------------------------------------------------------------
# 界面
# --------------------------------------------------------------------------
class ConverterApp(object):
    def __init__(self, root):
        self.root = root
        self.files = []          # [(path, 状态)]
        self.msg_queue = queue.Queue()
        self.working = False
        self.cancel_flag = False

        root.title(APP_TITLE)
        root.geometry("880x820+%d+%d" % self._center_pos(880, 820))
        root.minsize(800, 740)
        root.configure(bg=BG)
        try:
            root.iconbitmap(default="")
        except Exception:
            pass

        self._init_style()
        self._build_ui()
        self.dnd = WindowsDropTarget(root, self.add_paths)
        root.bind("<Control-o>", lambda e: self.browse_files())
        root.bind("<Control-O>", lambda e: self.browse_files())
        root.bind("<Control-Return>", lambda e: self.start())
        self.root.after(120, self._pump)

    # ---------- 样式 ----------
    def _center_pos(self, w, h):
        try:
            sw = self.root.winfo_screenwidth()
            sh = self.root.winfo_screenheight()
            x = max(0, (sw - w) // 2)
            y = max(0, (sh - h) // 2 - 20)
            return x, y
        except Exception:
            return 120, 80

    def _init_style(self):
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure(".", font=("Microsoft YaHei UI", 10), background=BG)
        style.configure("TFrame", background=BG)
        style.configure("Card.TFrame", background="#ffffff", relief="flat")
        style.configure("TLabel", background=BG, foreground="#1f2937")
        style.configure("Card.TLabel", background="#ffffff", foreground="#1f2937")
        style.configure("Hint.TLabel", background="#ffffff", foreground="#94a3b8")
        style.configure("Title.TLabel", background=BG, foreground="#0f172a",
                        font=("Microsoft YaHei UI", 16, "bold"))
        style.configure("Sub.TLabel", background=BG, foreground="#64748b",
                        font=("Microsoft YaHei UI", 9))
        style.configure("TButton", padding=(12, 6), font=("Microsoft YaHei UI", 10))
        style.configure("Accent.TButton", padding=(16, 9), font=("Microsoft YaHei UI", 11, "bold"),
                        background=ACCENT, foreground="#ffffff", borderwidth=0)
        style.map("Accent.TButton",
                  background=[("active", ACCENT_DARK), ("disabled", "#a5b4fc")],
                  foreground=[("disabled", "#f8fafc")])
        style.configure("TCheckbutton", background="#ffffff", foreground="#1f2937")
        style.configure("TCombobox", padding=4)
        style.configure("Treeview", rowheight=26, fieldbackground="#ffffff",
                        background="#ffffff", font=("Microsoft YaHei UI", 9))
        style.configure("Treeview.Heading", font=("Microsoft YaHei UI", 9, "bold"))
        style.configure("TSeparator", background="#e2e8f0")
        style.configure("TProgressbar", background=ACCENT, troughcolor="#e2e8f0",
                        bordercolor="#e2e8f0", lightcolor=ACCENT, darkcolor=ACCENT,
                        thickness=8)

    # ---------- 布局 ----------
    def _build_ui(self):
        pad = {"padx": 18}
        head = ttk.Frame(self.root)
        head.pack(fill="x", pady=(16, 4), **pad)
        ttk.Label(head, text=APP_TITLE, style="Title.TLabel").pack(anchor="w")
        ttk.Label(head, text="拖入 Kindle 电子书 → 一键转成可打印的 PDF（全部本地处理，不上传）",
                  style="Sub.TLabel").pack(anchor="w", pady=(2, 0))

        # 拖拽区
        self.drop = tk.Canvas(self.root, height=104, bg="#ffffff", highlightthickness=0,
                              bd=0, cursor="hand2")
        self.drop.pack(fill="x", pady=(10, 8), **pad)
        self.drop.bind("<Configure>", self._draw_drop)
        self.drop.bind("<Button-1>", lambda e: self.browse_files())
        self._drop_shapes = []

        # 文件列表
        card = ttk.Frame(self.root, style="Card.TFrame")
        card.pack(fill="both", expand=True, **pad)
        toolbar = ttk.Frame(card, style="Card.TFrame")
        toolbar.pack(fill="x", padx=12, pady=(10, 6))
        ttk.Label(toolbar, text="待转换文件", style="Card.TLabel",
                  font=("Microsoft YaHei UI", 10, "bold")).pack(side="left")
        self.count_var = tk.StringVar(value="0 个")
        ttk.Label(toolbar, textvariable=self.count_var, style="Hint.TLabel").pack(side="left", padx=8)
        self.btn_clear = ttk.Button(toolbar, text="清空", width=7, command=self.clear_files)
        self.btn_clear.pack(side="right")
        self.btn_remove = ttk.Button(toolbar, text="移除所选", width=9, command=self.remove_selected)
        self.btn_remove.pack(side="right", padx=6)

        wrap = ttk.Frame(card, style="Card.TFrame")
        wrap.pack(fill="both", expand=True, padx=12, pady=(0, 12))
        cols = ("name", "size", "state")
        self.tree = ttk.Treeview(wrap, columns=cols, show="headings", height=6,
                                 selectmode="extended")
        self.tree.heading("name", text="文件")
        self.tree.heading("size", text="大小")
        self.tree.heading("state", text="状态")
        self.tree.column("name", width=430, anchor="w")
        self.tree.column("size", width=90, anchor="e")
        self.tree.column("state", width=150, anchor="w")
        vsb = ttk.Scrollbar(wrap, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")
        self.tree.bind("<Delete>", lambda e: self.remove_selected())
        self.tree.bind("<Double-1>", self._open_item_folder)

        # 输出与选项
        opt = ttk.Frame(self.root, style="Card.TFrame")
        opt.pack(fill="x", pady=(10, 0), **pad)

        row1 = ttk.Frame(opt, style="Card.TFrame")
        row1.pack(fill="x", padx=12, pady=(12, 6))
        ttk.Label(row1, text="保存到", style="Card.TLabel").pack(side="left")
        self.same_dir = tk.BooleanVar(value=True)
        ttk.Checkbutton(row1, text="与源文件同目录", variable=self.same_dir,
                        command=self._toggle_out).pack(side="left", padx=(10, 12))
        self.out_var = tk.StringVar(value="")
        self.out_entry = ttk.Entry(row1, textvariable=self.out_var, width=44)
        self.out_entry.pack(side="left", padx=(0, 8))
        self.btn_out = ttk.Button(row1, text="选择目录…", width=11, command=self.choose_out)
        self.btn_out.pack(side="left")
        self._toggle_out()

        row2 = ttk.Frame(opt, style="Card.TFrame")
        row2.pack(fill="x", padx=12, pady=(0, 6))
        ttk.Label(row2, text="纸张", style="Card.TLabel").pack(side="left")
        self.size_var = tk.StringVar(value="A4")
        ttk.Combobox(row2, textvariable=self.size_var, values=PAGE_SIZES, width=7,
                     state="readonly").pack(side="left", padx=(8, 16))
        ttk.Label(row2, text="页边距", style="Card.TLabel").pack(side="left")
        self.margin_var = tk.StringVar(value="常规（18mm）")
        ttk.Combobox(row2, textvariable=self.margin_var, values=list(MARGINS), width=12,
                     state="readonly").pack(side="left", padx=(8, 16))
        ttk.Label(row2, text="字号", style="Card.TLabel").pack(side="left")
        self.font_var = tk.StringVar(value="11")
        tk.Spinbox(row2, from_=8, to=16, width=4, textvariable=self.font_var,
                   relief="flat", bg="#ffffff", font=("Microsoft YaHei UI", 10)).pack(
            side="left", padx=(8, 0))

        row3 = ttk.Frame(opt, style="Card.TFrame")
        row3.pack(fill="x", padx=12, pady=(0, 12))
        self.cover_var = tk.BooleanVar(value=True)
        self.toc_var = tk.BooleanVar(value=False)
        self.breaks_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(row3, text="包含封面页", variable=self.cover_var).pack(side="left")
        ttk.Checkbutton(row3, text="生成目录页（书中已有目录时自动跳过）",
                        variable=self.toc_var).pack(side="left", padx=18)
        ttk.Checkbutton(row3, text="每章另起一页", variable=self.breaks_var).pack(side="left")

        # 底部操作
        bottom = ttk.Frame(self.root)
        bottom.pack(fill="x", pady=(14, 0), **pad)
        self.progress = ttk.Progressbar(bottom, mode="determinate", maximum=100)
        self.progress.pack(fill="x")
        status_row = ttk.Frame(bottom)
        status_row.pack(fill="x", pady=(8, 0))
        self.status_var = tk.StringVar(
            value="就绪：把 .azw3 文件拖到上方虚线框里（Ctrl+O 选择文件，Ctrl+回车 开始）")
        ttk.Label(status_row, textvariable=self.status_var, style="Sub.TLabel").pack(side="left")
        self.btn_open = ttk.Button(status_row, text="打开输出文件夹", width=15, command=self.open_output)
        self.btn_open.pack(side="right")
        self.btn_start = ttk.Button(status_row, text="开始转换", style="Accent.TButton",
                                    command=self.start)
        self.btn_start.pack(side="right", padx=(0, 10))

        self.log = tk.Text(self.root, height=5, relief="flat", bg="#0f172a", fg="#cbd5e1",
                           insertbackground="#cbd5e1", font=("Consolas", 9), wrap="word")
        self.log.pack(fill="x", expand=False, pady=(10, 14), **pad)
        self.log.configure(state="disabled")

    def _draw_drop(self, _event=None):
        self.drop.delete("all")
        w = self.drop.winfo_width()
        h = self.drop.winfo_height()
        if w < 20:
            return
        self.drop.create_rectangle(4, 4, w - 4, h - 4, outline="#cbd5e1", width=2, dash=(6, 4))
        self.drop.create_text(w // 2, h // 2 - 14, text="＋  把 .azw3 / .mobi 文件拖到这里",
                              fill="#334155", font=("Microsoft YaHei UI", 12, "bold"))
        self.drop.create_text(w // 2, h // 2 + 14,
                              text="支持一次拖入多个文件或整个文件夹，也可以点击此处选择文件",
                              fill="#94a3b8", font=("Microsoft YaHei UI", 9))

    def _toggle_out(self):
        state = "disabled" if self.same_dir.get() else "normal"
        self.out_entry.configure(state=state)
        self.btn_out.configure(state=state)

    # ---------- 文件列表操作 ----------
    def browse_files(self):
        paths = filedialog.askopenfilenames(
            title="选择电子书文件",
            filetypes=[("Kindle 电子书", "*.azw3 *.azw *.mobi *.prc"), ("所有文件", "*.*")])
        if paths:
            self.add_paths(list(paths))

    def add_paths(self, paths):
        added = 0
        for path in paths:
            for file in self._expand(path):
                if any(os.path.normcase(f[0]) == os.path.normcase(file) for f in self.files):
                    continue
                if not looks_like_ebook(file):
                    self.log_line("跳过（不是 AZW3/MOBI 文件）：%s" % os.path.basename(file))
                    continue
                state = "加密，无法转换" if is_encrypted(file) else "等待转换"
                self.files.append((file, state))
                self.tree.insert("", "end", iid=file, values=(
                    os.path.basename(file), self._fmt_size(os.path.getsize(file)), state))
                added += 1
        if added:
            self.status_var.set("已添加 %d 个文件" % added)
        self._refresh_count()

    def _expand(self, path):
        if os.path.isdir(path):
            result = []
            for root, _dirs, names in os.walk(path):
                for name in names:
                    if name.lower().endswith(SUPPORTED_EXT):
                        result.append(os.path.join(root, name))
            return result
        return [path]

    def remove_selected(self):
        if self.working:
            return
        for iid in self.tree.selection():
            self.tree.delete(iid)
            self.files = [f for f in self.files if f[0] != iid]
        self._refresh_count()

    def clear_files(self):
        if self.working:
            return
        self.tree.delete(*self.tree.get_children())
        self.files = []
        self._refresh_count()

    def _refresh_count(self):
        self.count_var.set("%d 个" % len(self.files))

    def _open_item_folder(self, _event=None):
        sel = self.tree.selection()
        if sel:
            subprocess.Popen('explorer /select,"%s"' % os.path.normpath(sel[0]))

    def choose_out(self):
        folder = filedialog.askdirectory(title="选择 PDF 保存位置")
        if folder:
            self.out_var.set(folder)

    def open_output(self):
        folder = self._output_dir(None)
        if folder and os.path.isdir(folder):
            os.startfile(folder)  # noqa: S606
        else:
            messagebox.showinfo(APP_TITLE, "还没有可打开的输出目录")

    def _output_dir(self, src):
        if self.same_dir.get():
            return os.path.dirname(src) if src else self.out_var.get()
        return self.out_var.get()

    # ---------- 转换 ----------
    def start(self):
        if self.working:
            return
        todo = [(p, s) for p, s in self.files if s != "加密，无法转换"]
        if not todo:
            messagebox.showwarning(APP_TITLE, "请先添加要转换的 AZW3 文件")
            return
        if not self.same_dir.get():
            folder = self.out_var.get().strip()
            if not folder:
                messagebox.showwarning(APP_TITLE, "请选择 PDF 的保存目录")
                return
            if not os.path.isdir(folder):
                try:
                    os.makedirs(folder, exist_ok=True)
                except OSError as exc:
                    messagebox.showerror(APP_TITLE, "无法创建输出目录：%s" % exc)
                    return
        browser = find_browser()
        if not browser:
            messagebox.showerror(APP_TITLE, "没有找到 Microsoft Edge 或 Google Chrome。\n"
                                             "转换后需要用浏览器把排版结果打印成 PDF。")
            return
        options = {
            "size": self.size_var.get(),
            "margin": MARGINS.get(self.margin_var.get(), (18, 16, 18, 16)),
            "font_size": self._font_size(),
            "cover": self.cover_var.get(),
            "toc": self.toc_var.get(),
            "breaks": self.breaks_var.get(),
        }
        self.working = True
        self.cancel_flag = False
        self.btn_start.configure(state="disabled", text="转换中…")
        self.progress.configure(value=0)
        # Tk 变量只能在主线程读取，输出目录先算好再交给工作线程
        out_dirs = {src: self._output_dir(src) for src, _state in todo}
        threading.Thread(target=self._worker, args=(todo, options, browser, out_dirs),
                         daemon=True).start()

    def _font_size(self):
        try:
            value = int(float(self.font_var.get()))
            return min(max(value, 8), 16)
        except (TypeError, ValueError):
            return 11

    def _worker(self, todo, options, browser, out_dirs):
        total = len(todo)
        ok = 0
        try:
            for index, (src, _state) in enumerate(todo, 1):
                name = os.path.basename(src)
                self._post("状态", "（%d/%d）%s" % (index, total, name))
                self._post("进度", (index - 1) / total * 100)
                out_dir = out_dirs.get(src) or os.path.dirname(src)
                stem = os.path.splitext(name)[0]
                pdf_path = unique_path(out_dir, stem)
                self._set_state(src, "转换中…")
                try:
                    title, chapters, cost, warnings = convert_file(
                        src, pdf_path, options, browser,
                        progress=lambda p, text: self._post("阶段", text))
                    self._set_state(src, "完成 %.1fs" % cost)
                    self._post("日志", "✓ %s → %s（%d 章节，%.1f 秒）"
                               % (name, os.path.basename(pdf_path), chapters, cost))
                    for warn in warnings:
                        self._post("日志", "  提示：%s" % warn)
                    ok += 1
                except reader.Azw3Error as exc:
                    self._set_state(src, "失败")
                    self._post("日志", "✗ %s：%s" % (name, exc))
                except Exception as exc:  # noqa: BLE001
                    self._set_state(src, "失败")
                    self._post("日志", "✗ %s：%s" % (name, exc))
                finally:
                    self._post("进度", index / total * 100)
        except Exception:  # noqa: BLE001
            self._post("日志", "✗ 转换线程异常：%s"
                       % traceback.format_exc(limit=3).replace("\n", " "))
        finally:
            self._post("完成", ok)

    def _set_state(self, path, state):
        self._post("状态列", (path, state))

    def _post(self, kind, payload):
        self.msg_queue.put((kind, payload))

    def _pump(self):
        try:
            while True:
                kind, payload = self.msg_queue.get_nowait()
                if kind == "进度":
                    self.progress.configure(value=payload)
                elif kind == "阶段":
                    self.status_var.set(payload)
                elif kind == "状态":
                    self.status_var.set(payload)
                elif kind == "日志":
                    self.log_line(payload)
                elif kind == "状态列":
                    path, state = payload
                    if self.tree.exists(path):
                        values = list(self.tree.item(path, "values"))
                        values[2] = state
                        self.tree.item(path, values=values)
                        self.tree.see(path)
                elif kind == "完成":
                    self.working = False
                    self.btn_start.configure(state="normal", text="开始转换")
                    self.progress.configure(value=100)
                    self.status_var.set("全部完成：成功 %d 个" % payload)
                    self.log_line("—— 全部结束，成功 %d 个 ——" % payload)
                    self.files = [(p, ("完成" if s.startswith("完成") else s))
                                  for p, s in self.files]
        except queue.Empty:
            pass
        self.root.after(120, self._pump)

    def log_line(self, text):
        self.log.configure(state="normal")
        self.log.insert("end", time.strftime("[%H:%M:%S] ") + text + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def _fmt_size(self, size):
        if size > 1024 * 1024:
            return "%.1f MB" % (size / 1048576.0)
        return "%d KB" % max(1, size // 1024)


# --------------------------------------------------------------------------
# 入口
# --------------------------------------------------------------------------
def run_cli(argv):
    import argparse
    parser = argparse.ArgumentParser(description="AZW3 转 PDF（命令行模式）")
    parser.add_argument("input")
    parser.add_argument("-o", "--output")
    parser.add_argument("--size", default="A4", choices=list(PAGE_SIZES))
    parser.add_argument("--margin", default="常规（18mm）", choices=list(MARGINS))
    parser.add_argument("--toc", action="store_true")
    parser.add_argument("--no-cover", action="store_true")
    args = parser.parse_args(argv)

    src = args.input
    out = args.output or os.path.splitext(src)[0] + ".pdf"
    options = {
        "size": args.size,
        "margin": MARGINS[args.margin],
        "toc": args.toc,
        "cover": not args.no_cover,
        "breaks": True,
    }
    title, chapters, cost, warnings = convert_file(
        src, out, options, progress=lambda p, t: print("[%3d%%] %s" % (p * 100, t)))
    print("书名：%s" % title)
    print("章节：%d" % chapters)
    print("输出：%s（%.1f MB，%.1f 秒）" % (out, os.path.getsize(out) / 1048576.0, cost))
    for warn in warnings:
        print("提示：%s" % warn)
    return 0


def main():
    # 打包成无控制台 exe 后 stdout/stderr 为 None，--cli 模式会因此报错
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w")
    if "--cli" in sys.argv:
        idx = sys.argv.index("--cli")
        sys.argv.pop(idx)
        return run_cli(sys.argv[1:])
    root = tk.Tk()
    app = ConverterApp(root)
    if not app.dnd.ok:
        app.log_line("提示：原生拖拽初始化失败，可用「点击虚线框选择文件」或 Ctrl+O")
    if sys.argv[1:]:
        app.add_paths([p for p in sys.argv[1:] if os.path.exists(p)])
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
