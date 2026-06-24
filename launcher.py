#!/usr/bin/env python3
"""
launcher.py — Desktop control panel for the GSTR-1 app (Trofeo Solution).

One window for the server-PC operator:
  * Import a Tally DayBook.xml into the local SQLite database
  * Start / stop the Flask API server
  * See the network URL other office laptops should open

Pure standard library (Tkinter) — nothing extra to install.
"""

import json
import os
import socket
import subprocess
import sys
import threading
import time
import tkinter as tk
import webbrowser
from tkinter import filedialog, messagebox, ttk

# Try to import drag-and-drop libraries if available
try:
    import tkinterdnd2
    HAS_DND2 = True
except ImportError:
    HAS_DND2 = False

try:
    import windnd
    HAS_WINDND = True
except ImportError:
    HAS_WINDND = False

# Pure ctypes fallback for Windows Drag & Drop if windnd/tkinterdnd2 not installed
try:
    import ctypes
    from ctypes import wintypes
    
    WM_DROPFILES = 0x0233
    
    shell32 = ctypes.windll.shell32
    user32 = ctypes.windll.user32
    
    DragAcceptFiles = shell32.DragAcceptFiles
    DragAcceptFiles.argtypes = [wintypes.HWND, wintypes.BOOL]
    
    DragQueryFileW = shell32.DragQueryFileW
    DragQueryFileW.argtypes = [wintypes.HANDLE, wintypes.UINT, wintypes.LPWSTR, wintypes.UINT]
    DragQueryFileW.restype = wintypes.UINT
    
    DragFinish = shell32.DragFinish
    DragFinish.argtypes = [wintypes.HANDLE]
    
    if ctypes.sizeof(ctypes.c_void_p) == 8:
        SetWindowLongPtr = user32.SetWindowLongPtrW
        SetWindowLongPtr.argtypes = [wintypes.HWND, wintypes.INT, ctypes.c_void_p]
        SetWindowLongPtr.restype = ctypes.c_void_p
        
        GetWindowLongPtr = user32.GetWindowLongPtrW
        GetWindowLongPtr.argtypes = [wintypes.HWND, wintypes.INT]
        GetWindowLongPtr.restype = ctypes.c_void_p
    else:
        SetWindowLongPtr = user32.SetWindowLongW
        SetWindowLongPtr.argtypes = [wintypes.HWND, wintypes.INT, ctypes.c_void_p]
        SetWindowLongPtr.restype = ctypes.c_void_p
        
        GetWindowLongPtr = user32.GetWindowLongW
        GetWindowLongPtr.argtypes = [wintypes.HWND, wintypes.INT]
        GetWindowLongPtr.restype = ctypes.c_void_p

    CallWindowProc = user32.CallWindowProcW
    CallWindowProc.argtypes = [ctypes.c_void_p, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    CallWindowProc.restype = wintypes.LPARAM

    WNDPROC = ctypes.WINFUNCTYPE(wintypes.LPARAM, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
    
    GWLP_WNDPROC = -4
    
    _old_wndproc = None
    _wndproc_handle = None

    def setup_ctypes_dnd(widget, on_drop_callback):
        global _old_wndproc, _wndproc_handle
        hwnd = widget.winfo_id()
        DragAcceptFiles(hwnd, True)
        
        def py_wndproc(hWnd, msg, wParam, lParam):
            if msg == WM_DROPFILES:
                hDrop = wParam
                count = DragQueryFileW(hDrop, 0xFFFFFFFF, None, 0)
                files = []
                for i in range(count):
                    buf = ctypes.create_unicode_buffer(260)
                    DragQueryFileW(hDrop, i, buf, 260)
                    files.append(buf.value)
                DragFinish(hDrop)
                widget.after(0, lambda: on_drop_callback(files))
                return 0
            return CallWindowProc(_old_wndproc, hWnd, msg, wParam, lParam)
            
        _wndproc_handle = WNDPROC(py_wndproc)
        _old_wndproc = SetWindowLongPtr(hwnd, GWLP_WNDPROC, ctypes.cast(_wndproc_handle, ctypes.c_void_p))

    HAS_CTYPES_DND = True
except Exception:
    HAS_CTYPES_DND = False


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PARSER = os.path.join(BASE_DIR, "tally_xml_to_db.py")
APP = os.path.join(BASE_DIR, "app.py")
CONFIG = os.path.join(BASE_DIR, "launcher_config.json")
ENV_FILE = os.path.join(BASE_DIR, ".env")

NAVY = "#1B3A6B"
GOLD = "#D4A017"
BG = "#F0F4F8"


def read_env(key, default=""):
    if os.path.exists(ENV_FILE):
        with open(ENV_FILE, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line.startswith(key + "="):
                    return line.split("=", 1)[1].strip()
    return default


def db_file_path():
    db = read_env("DB_FILE", "gstr1.db")
    return db if os.path.isabs(db) else os.path.join(BASE_DIR, db)


def local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        try:
            return socket.gethostbyname(socket.gethostname())
        except OSError:
            return "127.0.0.1"
    finally:
        s.close()


class Launcher:
    def __init__(self, root):
        self.root = root
        self.server_proc = None
        self.import_proc = None
        self.cfg = self.load_config()
        self.file_queue = [self.cfg.get("xml", "")] if self.cfg.get("xml", "") else []

        root.title("GSTR-1 Launcher — Trofeo Solution")
        root.configure(bg=BG)
        root.geometry("860x640")
        root.minsize(760, 560)

        self._build_header()
        self._build_status_bar()
        self._build_body()
        self._build_log()

        self.refresh_db_dot()
        self.update_network_label()
        self.refresh_queue_ui()
        root.protocol("WM_DELETE_WINDOW", self.on_close)

    # ---------- config ----------
    def load_config(self):
        if os.path.exists(CONFIG):
            try:
                with open(CONFIG, encoding="utf-8") as fh:
                    return json.load(fh)
            except (OSError, ValueError):
                pass
        return {}

    def save_config(self):
        self.cfg["xml"] = self.xml_var.get()
        self.cfg["month"] = self.month_var.get()
        self.cfg["port"] = self.port_var.get()
        try:
            with open(CONFIG, "w", encoding="utf-8") as fh:
                json.dump(self.cfg, fh, indent=2)
        except OSError:
            pass

    # ---------- UI ----------
    def _build_header(self):
        bar = tk.Frame(self.root, bg=NAVY, height=46)
        bar.pack(fill="x")
        tk.Label(bar, text="  GSTR-1 Launcher", bg=NAVY, fg="white",
                 font=("Segoe UI", 14, "bold")).pack(side="left", pady=8)
        tk.Label(bar, text="Trofeo Solution  ", bg=NAVY, fg=GOLD,
                 font=("Segoe UI", 11)).pack(side="right", pady=8)

    def _build_status_bar(self):
        sb = tk.Frame(self.root, bg="#E8EEF6")
        sb.pack(fill="x", padx=10, pady=(8, 4))

        self.db_dot = tk.Label(sb, text="●", fg="#C0392B", bg="#E8EEF6",
                               font=("Segoe UI", 12))
        self.db_dot.pack(side="left", padx=(8, 2), pady=6)
        tk.Label(sb, text="Database", bg="#E8EEF6").pack(side="left")

        self.api_dot = tk.Label(sb, text="●", fg="#C0392B", bg="#E8EEF6",
                                font=("Segoe UI", 12))
        self.api_dot.pack(side="left", padx=(18, 2))
        self.api_lbl = tk.Label(sb, text="API stopped", bg="#E8EEF6")
        self.api_lbl.pack(side="left")

        tk.Button(sb, text="Copy URL", command=self.copy_url,
                  bg=GOLD, fg=NAVY, relief="flat", padx=8).pack(side="right", padx=8, pady=4)
        self.net_lbl = tk.Label(sb, text="Network: —", bg="#E8EEF6", fg=NAVY,
                                font=("Segoe UI", 9, "bold"))
        self.net_lbl.pack(side="right", padx=6)

    def _build_body(self):
        body = tk.Frame(self.root, bg=BG)
        body.pack(fill="x", padx=10, pady=4)

        # ----- Import panel -----
        imp = tk.LabelFrame(body, text=" ① Import ", bg="white", fg=NAVY,
                            font=("Segoe UI", 10, "bold"), padx=10, pady=8)
        imp.pack(side="left", fill="both", expand=True, padx=(0, 5))
        self.imp_frame = imp

        self.xml_var = tk.StringVar(value=self.cfg.get("xml", ""))
        tk.Button(imp, text="Browse XML…", command=self.browse,
                  bg=NAVY, fg="white", relief="flat").grid(row=0, column=0, sticky="w")
        tk.Entry(imp, textvariable=self.xml_var, width=34).grid(
            row=1, column=0, columnspan=2, sticky="we", pady=(4, 8))

        # Queue frame
        self.queue_frame = tk.Frame(imp, bg="white")
        self.queue_frame.grid(row=2, column=0, columnspan=2, sticky="we", pady=(0, 8))
        self.queue_frame.grid_remove()

        tk.Label(imp, text="Month (YYYY-MM):", bg="white").grid(row=3, column=0, sticky="w")
        self.month_var = tk.StringVar(value=self.cfg.get("month", ""))
        tk.Entry(imp, textvariable=self.month_var, width=12).grid(row=3, column=1, sticky="w")

        self.recreate_var = tk.BooleanVar(value=False)
        tk.Checkbutton(imp, text="Recreate schema (wipe & reload)", variable=self.recreate_var,
                       bg="white").grid(row=4, column=0, columnspan=2, sticky="w", pady=4)

        self.import_btn = tk.Button(imp, text="▶ Import XML", command=self.do_import,
                                    bg=GOLD, fg=NAVY, relief="flat", font=("Segoe UI", 10, "bold"))
        self.import_btn.grid(row=5, column=0, sticky="we", pady=2)
        tk.Button(imp, text="✔ Validate Only", command=self.do_validate,
                  bg="#E8EEF6", fg=NAVY, relief="flat").grid(row=5, column=1, sticky="we", pady=2)

        self.progress_frame = tk.Frame(imp, bg="white")
        self.progress_frame.grid(row=6, column=0, columnspan=2, sticky="we", pady=(8, 0))
        self.prog_canvas = tk.Canvas(self.progress_frame, height=14, bg="#E8EEF6", highlightthickness=0)
        self.prog_canvas.pack(fill="x", pady=(0, 4))
        self.prog_bar = self.prog_canvas.create_rectangle(0, 0, 0, 14, fill="#27AE60", width=0)
        self.prog_lbl = tk.Label(self.progress_frame, text="", font=("Consolas", 9, "bold"), bg="white", fg="#27AE60", anchor="w")
        self.prog_lbl.pack(fill="x")
        self.progress_frame.grid_remove()

        # Drop overlay label
        self.drop_lbl = tk.Label(imp, text="Drop XML file(s) here", bg=GOLD, fg=NAVY, font=("Segoe UI", 11, "bold"))

        imp.columnconfigure(0, weight=1)
        imp.columnconfigure(1, weight=1)

        # Setup drag and drop on imp frame
        if HAS_DND2:
            try:
                imp.drop_target_register(tkinterdnd2.DND_FILES)
                imp.bind("<DND_DragEnter>", self.on_drag_enter)
                imp.bind("<DND_DragLeave>", self.on_drag_leave)
                imp.bind("<DND_FilesDrop>", self.on_dnd2_drop)
            except Exception:
                pass
        elif HAS_WINDND:
            try:
                windnd.hook(imp, self.on_windnd_drop, on_drag_enter=self.on_drag_enter, on_drag_leave=self.on_drag_leave)
            except Exception:
                pass
        elif HAS_CTYPES_DND:
            self.root.after(100, lambda: setup_ctypes_dnd(self.root, self.process_dropped_files)) # bind to root to ensure hwnd is ready and captures drops
            imp.bind("<DragEnter>", self.on_drag_enter)
            imp.bind("<DragLeave>", self.on_drag_leave)
        else:
            imp.bind("<DragEnter>", self.on_drag_enter)
            imp.bind("<DragLeave>", self.on_drag_leave)
            imp.bind("<Drop>", self.on_tk_drop)

        # ----- Server panel -----
        srv = tk.LabelFrame(body, text=" ② Server ", bg="white", fg=NAVY,
                            font=("Segoe UI", 10, "bold"), padx=10, pady=8)
        srv.pack(side="left", fill="both", expand=True, padx=(5, 0))

        tk.Label(srv, text="Port:", bg="white").grid(row=0, column=0, sticky="w")
        self.port_var = tk.StringVar(value=str(self.cfg.get("port", read_env("PORT", "5000"))))
        tk.Entry(srv, textvariable=self.port_var, width=8).grid(row=0, column=1, sticky="w")

        self.start_btn = tk.Button(srv, text="▶ Start Server", command=self.start_server,
                                   bg=GOLD, fg=NAVY, relief="flat", font=("Segoe UI", 10, "bold"))
        self.start_btn.grid(row=1, column=0, columnspan=2, sticky="we", pady=(8, 2))
        self.stop_btn = tk.Button(srv, text="■ Stop Server", command=self.stop_server,
                                  bg="#E8EEF6", fg=NAVY, relief="flat", state="disabled")
        self.stop_btn.grid(row=2, column=0, columnspan=2, sticky="we", pady=2)

        tk.Button(srv, text="🌐 Open Dashboard", command=self.open_dashboard,
                  bg=NAVY, fg="white", relief="flat").grid(row=3, column=0, columnspan=2,
                                                           sticky="we", pady=(8, 2))
        tk.Button(srv, text="♥ Health Check", command=self.health_check,
                  bg="#E8EEF6", fg=NAVY, relief="flat").grid(row=4, column=0, columnspan=2,
                                                            sticky="we", pady=2)
        tk.Button(srv, text="⚙ Edit .env", command=self.edit_env,
                  bg="#E8EEF6", fg=NAVY, relief="flat").grid(row=5, column=0, columnspan=2,
                                                           sticky="we", pady=2)
        srv.columnconfigure(0, weight=1)
        srv.columnconfigure(1, weight=1)

    def _build_log(self):
        frame = tk.Frame(self.root, bg=BG)
        frame.pack(fill="both", expand=True, padx=10, pady=(4, 10))
        head = tk.Frame(frame, bg=BG)
        head.pack(fill="x")
        tk.Label(head, text="Activity Log", bg=BG, fg=NAVY,
                 font=("Segoe UI", 9, "bold")).pack(side="left")
        tk.Button(head, text="Clear", command=lambda: self.log_widget.delete("1.0", "end"),
                  bg="#E8EEF6", fg=NAVY, relief="flat", padx=8).pack(side="right")

        self.log_widget = tk.Text(frame, height=12, bg="#0E1B2E", fg="#D6E0EE",
                                  font=("Consolas", 9), wrap="word", state="disabled")
        self.log_widget.pack(fill="both", expand=True, pady=(4, 0))
        self.log_widget.tag_config("ok", foreground="#5DE08A")
        self.log_widget.tag_config("err", foreground="#FF7B6B")
        self.log_widget.tag_config("warn", foreground="#F2C14E")
        self.log_widget.tag_config("info", foreground="#9DB4D6")

    # ---------- drag & drop handlers ----------
    def on_drag_enter(self, event=None):
        self.imp_frame.config(highlightbackground=GOLD, highlightcolor=GOLD, highlightthickness=3)
        self.drop_lbl.grid(row=0, column=0, columnspan=2, sticky="we", pady=4)

    def on_drag_leave(self, event=None):
        self.imp_frame.config(highlightthickness=0)
        self.drop_lbl.grid_remove()

    def on_dnd2_drop(self, event):
        self.on_drag_leave()
        files = self.root.tk.splitlist(event.data)
        self.process_dropped_files(files)

    def on_windnd_drop(self, files):
        self.on_drag_leave()
        clean_files = [f.decode("utf-8", errors="replace") if isinstance(f, bytes) else f for f in files]
        self.process_dropped_files(clean_files)

    def on_tk_drop(self, event):
        self.on_drag_leave()
        if hasattr(event, 'data') and event.data:
            files = self.root.tk.splitlist(event.data)
            self.process_dropped_files(files)

    def process_dropped_files(self, files):
        self.on_drag_leave()
        xml_files = []
        for f in files:
            if not f.lower().endswith(".xml"):
                messagebox.showerror("Import", "Only XML files are supported")
                return
            xml_files.append(f)
        
        if xml_files:
            self.xml_var.set(xml_files[0])
            self.file_queue = list(xml_files)
            self.refresh_queue_ui()

    # ---------- queue management ----------
    def refresh_queue_ui(self):
        for w in self.queue_frame.winfo_children():
            w.destroy()
        
        if len(self.file_queue) > 1:
            self.queue_frame.grid(row=2, column=0, columnspan=2, sticky="we", pady=(0, 8))
            tk.Label(self.queue_frame, text="Files to import:", bg="white", fg=NAVY, font=("Segoe UI", 9, "bold")).pack(anchor="w")
            
            for idx, path in enumerate(self.file_queue):
                item_frame = tk.Frame(self.queue_frame, bg="#F8FAFC", bd=1, relief="solid")
                item_frame.pack(fill="x", pady=2)
                
                fname = os.path.basename(path)
                status = "[First — Recreate schema]" if idx == 0 else "[Append]"
                lbl_text = f"{idx + 1}. {fname:<20} {status}"
                
                lbl = tk.Label(item_frame, text=lbl_text, bg="#F8FAFC", fg="#1E293B", font=("Consolas", 9), anchor="w")
                lbl.pack(side="left", padx=6, pady=2, fill="x", expand=True)
                
                rem_btn = tk.Button(item_frame, text="✕", bg="#F8FAFC", fg="#C0392B", relief="flat", font=("Segoe UI", 9, "bold"),
                                    command=lambda i=idx: self.remove_queue_item(i))
                rem_btn.pack(side="right", padx=6)
                
                lbl.bind("<Button-1>", lambda e, i=idx: self.on_qdrag_start(e, i))
                lbl.bind("<B1-Motion>", self.on_qdrag_motion)
                lbl.bind("<ButtonRelease-1>", self.on_qdrag_release)
                item_frame.bind("<Button-1>", lambda e, i=idx: self.on_qdrag_start(e, i))
                item_frame.bind("<B1-Motion>", self.on_qdrag_motion)
                item_frame.bind("<ButtonRelease-1>", self.on_qdrag_release)
        else:
            self.queue_frame.grid_remove()
            if self.file_queue:
                self.xml_var.set(self.file_queue[0])
            else:
                self.xml_var.set("")

    def remove_queue_item(self, idx):
        if 0 <= idx < len(self.file_queue):
            self.file_queue.pop(idx)
            self.refresh_queue_ui()

    def on_qdrag_start(self, event, idx):
        self._drag_start_idx = idx
        self._drag_target_idx = idx

    def on_qdrag_motion(self, event):
        y = event.y_root
        children = self.queue_frame.winfo_children()[1:]
        for idx, child in enumerate(children):
            cy = child.winfo_rooty()
            ch = child.winfo_height()
            if cy <= y <= cy + ch:
                if idx != self._drag_target_idx:
                    if 0 <= self._drag_target_idx < len(children):
                        children[self._drag_target_idx].config(bg="#F8FAFC")
                        for w in children[self._drag_target_idx].winfo_children():
                            w.config(bg="#F8FAFC")
                    self._drag_target_idx = idx
                    child.config(bg="#E2E8F0")
                    for w in child.winfo_children():
                        w.config(bg="#E2E8F0")
                break

    def on_qdrag_release(self, event):
        if hasattr(self, '_drag_start_idx') and hasattr(self, '_drag_target_idx'):
            if self._drag_start_idx != self._drag_target_idx:
                item = self.file_queue.pop(self._drag_start_idx)
                self.file_queue.insert(self._drag_target_idx, item)
                if self.file_queue:
                    self.xml_var.set(self.file_queue[0])
            self.refresh_queue_ui()

    # ---------- logging ----------
    def log(self, msg, tag="info"):
        def _append():
            self.log_widget.config(state="normal")
            stamp = time.strftime("%H:%M:%S")
            self.log_widget.insert("end", f"[{stamp}] {msg}\n", tag)
            self.log_widget.see("end")
            self.log_widget.config(state="disabled")
        self.root.after(0, _append)

    def log_line(self, line):
        low = line.lower()
        if any(w in low for w in ("error", "traceback", "exception", "not found")):
            tag = "err"
        elif "warning" in low or "duplicate" in low:
            tag = "warn"
        elif any(w in low for w in ("complete", "ready", "inserted", "summary", "✓")):
            tag = "ok"
        else:
            tag = "info"
        self.log(line.rstrip(), tag)

    # ---------- status dots ----------
    def refresh_db_dot(self):
        if os.path.exists(db_file_path()):
            self.db_dot.config(fg="#27AE60")
        else:
            self.db_dot.config(fg="#C0392B")

    def set_api_running(self, running):
        if running:
            self.api_dot.config(fg="#27AE60")
            self.api_lbl.config(text=f"API running :{self.port_var.get()}")
            self.start_btn.config(state="disabled")
            self.stop_btn.config(state="normal")
        else:
            self.api_dot.config(fg="#C0392B")
            self.api_lbl.config(text="API stopped")
            self.start_btn.config(state="normal")
            self.stop_btn.config(state="disabled")

    def server_url(self):
        return f"http://{local_ip()}:{self.port_var.get()}"

    def update_network_label(self):
        self.net_lbl.config(text="Network: " + self.server_url())

    def copy_url(self):
        url = self.server_url()
        self.root.clipboard_clear()
        self.root.clipboard_append(url)
        self.log(f"Copied to clipboard: {url}", "ok")

    # ---------- progress display ----------
    def set_progress(self, pct, text, color):
        self.prog_lbl.config(text=text, fg=color)
        w = self.prog_canvas.winfo_width()
        if w < 10:
            w = 340
        self.prog_canvas.coords(self.prog_bar, 0, 0, int(w * pct / 100), 14)
        self.prog_canvas.itemconfig(self.prog_bar, fill=color)

    def hide_progress(self):
        self.progress_frame.grid_remove()

    # ---------- import ----------
    def browse(self):
        paths = filedialog.askopenfilenames(
            title="Select Tally DayBook.xml",
            filetypes=[("XML files", "*.xml"), ("All files", "*.*")])
        if paths:
            self.xml_var.set(paths[0])
            self.file_queue = list(paths)
            self.refresh_queue_ui()

    def do_import(self):
        if not hasattr(self, 'file_queue') or not self.file_queue:
            xml = self.xml_var.get().strip()
            if xml and os.path.exists(xml):
                self.file_queue = [xml]
            else:
                messagebox.showerror("Import", "Please choose a valid DayBook.xml file.")
                return
        
        for path in self.file_queue:
            if not os.path.exists(path):
                messagebox.showerror("Import", f"File not found: {path}")
                return
        
        self._run_import_queue()

    def do_validate(self):
        args = [sys.executable, PARSER, "--validate"]
        if self.month_var.get().strip():
            args += ["--month", self.month_var.get().strip()]
        self._run_validate(args)

    def _run_import_queue(self):
        if self.import_proc and self.import_proc.poll() is None:
            messagebox.showinfo("Import", "An import/validation is already running.")
            return
        self.save_config()
        self.import_btn.config(state="disabled")
        self.progress_frame.grid(row=6, column=0, columnspan=2, sticky="we", pady=(8, 0))
        self.set_progress(0, "[░░░░░░░░░░░░░░░░░░░░] 0%   Importing... starting", "#27AE60")
        
        files_to_import = list(self.file_queue)
        total_files = len(files_to_import)
        self.log(f"Import started → {total_files} file(s) queued", "ok")

        def worker():
            has_error = False
            for idx, path in enumerate(files_to_import):
                fname = os.path.basename(path)
                if total_files > 1:
                    msg = f"Importing file {idx + 1} of {total_files}: {fname}..."
                    self.log(msg, "info")
                
                args = [sys.executable, PARSER, "--xml", path]
                if self.month_var.get().strip():
                    args += ["--month", self.month_var.get().strip()]
                
                if idx == 0 and self.recreate_var.get():
                    args.append("--recreate")
                
                try:
                    self.import_proc = subprocess.Popen(
                        args, cwd=BASE_DIR, stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT, text=True, bufsize=1,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                    
                    for line in self.import_proc.stdout:
                        line_str = line.strip()
                        if line_str.startswith("PROGRESS:"):
                            parts = line_str.split(":")
                            if len(parts) >= 3:
                                counts = parts[1].split("/")
                                pct_str = parts[2].replace("%", "")
                                try:
                                    pct = int(pct_str)
                                    cur_v = int(counts[0])
                                    tot_v = int(counts[1])
                                    bar_len = 20
                                    filled = int(bar_len * pct / 100)
                                    bar_text = "█" * filled + "░" * (bar_len - filled)
                                    prog_text = f"[{bar_text}] {pct}%   Importing... {cur_v:,} / {tot_v:,} vouchers"
                                    self.root.after(0, lambda p=pct, t=prog_text: self.set_progress(p, t, "#27AE60"))
                                except ValueError:
                                    pass
                            continue
                        elif "import complete" in line_str.lower():
                            pass
                        self.log_line(line)
                    
                    self.import_proc.wait()
                    code = self.import_proc.returncode
                    if code != 0:
                        self.log(f"Import failed on {fname} (exit {code})", "err")
                        self.root.after(0, lambda: self.set_progress(100, f"Error importing {fname}", "#C0392B"))
                        has_error = True
                        break
                except Exception as e:
                    self.log(f"Import error on {fname}: {e}", "err")
                    self.root.after(0, lambda err=str(e): self.set_progress(100, f"Error: {err}", "#C0392B"))
                    has_error = True
                    break

            if not has_error:
                try:
                    import sqlite3
                    conn = sqlite3.connect(db_file_path())
                    cur = conn.cursor()
                    tot = cur.execute("SELECT COUNT(*) FROM vouchers").fetchone()[0]
                    sales = cur.execute("SELECT COUNT(*) FROM vouchers WHERE txn_type='SALES'").fetchone()[0]
                    cdn = cur.execute("SELECT COUNT(*) FROM vouchers WHERE txn_type='CREDIT_NOTE'").fetchone()[0]
                    conn.close()
                    
                    summary_text = (
                        f"Import complete ✓\n"
                        f"Files imported: {total_files}\n"
                        f"Total vouchers in database: {tot:,}\n"
                        f"    SALES       : {sales:,}\n"
                        f"    CREDIT_NOTE : {cdn:,}"
                    )
                    self.log(summary_text, "ok")
                except Exception as e:
                    self.log(f"Import complete ✓ (Summary error: {e})", "ok")

                bar_text = "█" * 20
                comp_text = f"[{bar_text}] 100%   Import complete ✓"
                self.root.after(0, lambda: self.set_progress(100, comp_text, "#D4A017"))
                self.root.after(2000, self.hide_progress)

            self.root.after(0, lambda: self.import_btn.config(state="normal"))
            self.root.after(0, self.refresh_db_dot)

        threading.Thread(target=worker, daemon=True).start()

    def _run_validate(self, args):
        if self.import_proc and self.import_proc.poll() is None:
            messagebox.showinfo("Validation", "An import/validation is already running.")
            return
        self.save_config()
        self.import_btn.config(state="disabled")
        self.progress_frame.grid(row=6, column=0, columnspan=2, sticky="we", pady=(8, 0))
        self.set_progress(50, "[██████████░░░░░░░░░░] 50%   Validating existing database...", "#27AE60")
        self.log("Validation started → existing DB", "ok")

        def worker():
            try:
                self.import_proc = subprocess.Popen(
                    args, cwd=BASE_DIR, stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT, text=True, bufsize=1,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                for line in self.import_proc.stdout:
                    if "validation complete" in line.lower():
                        self.log("Validation complete ✓", "ok")
                        continue
                    self.log_line(line)
                self.import_proc.wait()
                code = self.import_proc.returncode
                if code == 0:
                    self.log("Validation complete ✓", "ok")
                else:
                    self.log(f"Validation failed (exit {code})", "err")
                    self.root.after(0, lambda: self.set_progress(100, "Validation failed", "#C0392B"))
            except Exception as e:
                self.log(f"Validation error: {e}", "err")
                self.root.after(0, lambda err=str(e): self.set_progress(100, f"Error: {err}", "#C0392B"))
            finally:
                self.root.after(0, self.hide_progress)
                self.root.after(0, lambda: self.import_btn.config(state="normal"))
                self.root.after(0, self.refresh_db_dot)

        threading.Thread(target=worker, daemon=True).start()

    # ---------- server ----------
    def start_server(self):
        if self.server_proc and self.server_proc.poll() is None:
            return
        env = dict(os.environ)
        env["PORT"] = self.port_var.get().strip() or "5000"
        self.save_config()
        self.update_network_label()
        self.log(f"Starting server on port {env['PORT']} …", "ok")

        def worker():
            try:
                self.server_proc = subprocess.Popen(
                    [sys.executable, APP], cwd=BASE_DIR, env=env,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, bufsize=1,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                self.root.after(0, lambda: self.set_api_running(True))
                for line in self.server_proc.stdout:
                    self.log_line(line)
                self.server_proc.wait()
            except Exception as e:                              # noqa: BLE001
                self.log(f"Server error: {e}", "err")
            finally:
                self.root.after(0, lambda: self.set_api_running(False))
                self.log("Server stopped.", "warn")

        threading.Thread(target=worker, daemon=True).start()

    def stop_server(self):
        if self.server_proc and self.server_proc.poll() is None:
            self.log("Stopping server …", "warn")
            try:
                self.server_proc.terminate()
            except Exception:                                   # noqa: BLE001
                pass
        self.set_api_running(False)

    def open_dashboard(self):
        if not (self.server_proc and self.server_proc.poll() is None):
            if not messagebox.askyesno("Dashboard",
                                       "Server is not running. Start it now?"):
                return
            self.start_server()
            time.sleep(1.5)
        webbrowser.open(self.server_url())

    def health_check(self):
        import urllib.request
        url = f"http://127.0.0.1:{self.port_var.get()}/api/health"
        try:
            with urllib.request.urlopen(url, timeout=4) as r:
                self.log("Health: " + r.read().decode("utf-8"), "ok")
        except Exception as e:                                  # noqa: BLE001
            self.log(f"Health check failed: {e}", "err")

    def edit_env(self):
        if not os.path.exists(ENV_FILE):
            with open(ENV_FILE, "w", encoding="utf-8") as fh:
                fh.write("DB_FILE=gstr1.db\nPORT=5000\nFLASK_DEBUG=false\n")
        try:
            os.startfile(ENV_FILE)                              # noqa: P204 (Windows)
        except AttributeError:
            webbrowser.open("file://" + ENV_FILE)

    # ---------- close ----------
    def on_close(self):
        if self.server_proc and self.server_proc.poll() is None:
            if not messagebox.askyesno("Quit", "Server is running. Stop it and quit?"):
                return
            self.stop_server()
        self.save_config()
        self.root.destroy()


def main():
    if HAS_DND2:
        root = tkinterdnd2.Tk()
    else:
        root = tk.Tk()
    Launcher(root)
    root.mainloop()


if __name__ == "__main__":
    main()
