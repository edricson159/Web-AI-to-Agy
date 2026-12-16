"""Browser Reader — OBS / Cheat Engine-style standby browser tab attacher & zero-token extractor.

Connects to live Chromium tabs (Chrome/Edge/Brave) via Chrome DevTools Protocol (CDP),
lets you visually pick & attach to a tab (no F12 or manual IDs needed), displays a live
`Connected to '...'` status, supports Light / Dark mode, and extracts all visible text
(or main content, links, or raw HTML) locally with zero LLM tokens spent during extraction.
Also supports reading local .html files directly without a browser or AI tokens.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from cdp_client import (
    BrowserTab,
    SimpleCDPClient,
    extract_from_client,
    extract_from_tab,
    extract_text_from_html_file,
    list_tabs,
)


THEMES: dict[str, dict[str, str]] = {
    "dark": {
        "bg": "#12151c",
        "panel": "#1a1f29",
        "panel_alt": "#222836",
        "input_bg": "#0d1117",
        "fg": "#e6edf3",
        "muted": "#8b949e",
        "accent": "#3b82f6",
        "attach_bg": "#1d6f42",
        "copy_bg": "#2563eb",
        "green": "#22c55e",
        "amber": "#f59e0b",
        "red": "#ef4444",
        "border": "#2d3545",
        "sel_bg": "#264f78",
        "sel_fg": "#ffffff",
    },
    "light": {
        "bg": "#f3f4f6",
        "panel": "#ffffff",
        "panel_alt": "#e5e7eb",
        "input_bg": "#f9fafb",
        "fg": "#111827",
        "muted": "#4b5563",
        "accent": "#2563eb",
        "attach_bg": "#15803d",
        "copy_bg": "#1d4ed8",
        "green": "#15803d",
        "amber": "#b45309",
        "red": "#dc2626",
        "border": "#d1d5db",
        "sel_bg": "#bfdbfe",
        "sel_fg": "#111827",
    },
}


def estimate_tokens(text: str) -> int:
    """Rough ~4 chars/token estimate for user visibility before pasting to an LLM."""
    return (len(text) + 3) // 4 if text else 0


def find_chromium_executable() -> tuple[str, str] | None:
    """Locate Chrome, Edge, or Brave on standard Windows paths."""
    local_app = os.environ.get("LOCALAPPDATA", "")
    prog_files = os.environ.get("PROGRAMFILES", r"C:\Program Files")
    prog_x86 = os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")

    candidates = [
        ("Google Chrome", os.path.join(prog_files, "Google", "Chrome", "Application", "chrome.exe")),
        ("Google Chrome", os.path.join(prog_x86, "Google", "Chrome", "Application", "chrome.exe")),
        ("Google Chrome", os.path.join(local_app, "Google", "Chrome", "Application", "chrome.exe")),
        ("Microsoft Edge", os.path.join(prog_x86, "Microsoft", "Edge", "Application", "msedge.exe")),
        ("Microsoft Edge", os.path.join(prog_files, "Microsoft", "Edge", "Application", "msedge.exe")),
        ("Brave", os.path.join(prog_files, "BraveSoftware", "Brave-Browser", "Application", "brave.exe")),
    ]
    for name, path in candidates:
        if path and os.path.isfile(path):
            return name, path
    for exe in ("chrome", "msedge", "brave"):
        found = shutil.which(exe)
        if found:
            return exe, found
    return None


def launch_debug_browser(port: int = 9222) -> tuple[bool, str]:
    """Launch Chrome/Edge with --remote-debugging-port in an isolated debug profile."""
    found = find_chromium_executable()
    if not found:
        return False, "Could not find Chrome, Edge, or Brave executable."
    name, exe_path = found
    local_app = os.environ.get("LOCALAPPDATA", os.path.expanduser("~"))
    profile_dir = os.path.join(local_app, "BrowserReaderDebugProfile")
    os.makedirs(profile_dir, exist_ok=True)

    args = [
        exe_path,
        f"--remote-debugging-port={port}",
        "--remote-allow-origins=*",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
    ]
    flags = 0
    if os.name == "nt":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    subprocess.Popen(args, creationflags=flags, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return True, f"Launched {name} on debug port {port}."


def pipe_text_to_agy(text: str, prompt_prefix: str = "Analyze the text provided on stdin:") -> tuple[bool, str]:
    """Pipe extracted text into `agy` via stdin (RAM only, avoids Windows 32 KB CLI limit)."""
    agy_exe = shutil.which("agy")
    if not agy_exe:
        return False, "`agy` CLI was not found on PATH. Use Copy All Text instead."
    try:
        proc = subprocess.run(
            [agy_exe, "-p", prompt_prefix],
            input=text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip()
            return False, f"`agy` failed: {err}"
        return True, proc.stdout.strip() or "(agy returned empty output)"
    except Exception as exc:
        return False, f"Failed running `agy`: {exc}"


class BrowserReaderApp:
    """OBS / Cheat Engine-style standby GUI with Connected-to status and Light/Dark mode."""

    def __init__(self, root: tk.Tk, default_ports: list[int] | None = None, theme: str = "dark") -> None:
        self.root = root
        self.root.title("Browser Reader — Standby Tab Attacher (0 AI Tokens)")
        self.root.geometry("1100x780")
        self.root.minsize(880, 620)

        self.theme_name = theme if theme in THEMES else "dark"
        self.all_tabs: list[BrowserTab] = []
        self.filtered_tabs: list[BrowserTab] = []
        self.attached_tab: BrowserTab | None = None
        self.local_html_name: str | None = None
        self.current_text: str = ""
        self.last_hash: str = ""
        self._watch_stop = threading.Event()
        self._watch_thread: threading.Thread | None = None
        self._ui_queue: queue.Queue[tuple[str, object]] = queue.Queue()
        self._notice_after_id: str | None = None

        self.ports_var = tk.StringVar(value=",".join(str(p) for p in (default_ports or [9222, 9223])))
        self.filter_var = tk.StringVar()
        self.mode_var = tk.StringVar(value="text")
        self.watch_var = tk.BooleanVar(value=False)
        self.autocopy_var = tk.BooleanVar(value=False)
        self.connected_var = tk.StringVar(value="Status: Connected to ''  (Standby — pick a tab below)")
        self.notice_var = tk.StringVar(value="Ready — no F12 needed; click a tab to attach")
        self.stats_var = tk.StringVar(
            value="Chars: 0  |  Lines: 0  |  ~Est. LLM Tokens if pasted: 0  |  Tokens spent extracting: 0"
        )

        # Widget registries for clean Light / Dark theme switching
        self._panels: list[tk.Frame] = []
        self._inner_frames: list[tk.Frame] = []
        self._fg_labels: list[tk.Label] = []
        self._muted_labels: list[tk.Label] = []
        self._entries: list[tk.Entry] = []
        self._checks: list[tk.Checkbutton] = []
        self._std_buttons: list[tk.Button] = []
        self._accent_buttons: list[tk.Button] = []
        self._attach_buttons: list[tk.Button] = []
        self._copy_buttons: list[tk.Button] = []

        self.style = ttk.Style()
        self.style.theme_use("clam")
        self._build_ui()
        self.apply_theme(self.theme_name)

        self.filter_var.trace_add("write", lambda *_: self._apply_filter())
        self.root.after(100, self._poll_queue)
        self.root.after(150, self.refresh_tabs)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _make_btn(self, parent: tk.Widget, text: str, command: object, role: str = "std") -> tk.Button:
        btn = tk.Button(
            parent,
            text=text,
            command=command,
            relief="flat",
            padx=10,
            pady=5,
            cursor="hand2",
            font=("Segoe UI", 9, "bold"),
            bd=0,
        )
        if role == "accent":
            self._accent_buttons.append(btn)
        elif role == "attach":
            self._attach_buttons.append(btn)
        elif role == "copy":
            self._copy_buttons.append(btn)
        else:
            self._std_buttons.append(btn)
        return btn

    def _build_ui(self) -> None:
        # 1. Top Header & Controls
        top = tk.Frame(self.root, padx=12, pady=10, highlightthickness=1)
        top.pack(fill="x", padx=10, pady=(10, 5))
        self._panels.append(top)

        title_lbl = tk.Label(top, text="BROWSER READER", font=("Segoe UI", 12, "bold"))
        title_lbl.pack(side="left")
        self._fg_labels.append(title_lbl)

        port_lbl = tk.Label(top, text="Ports:", font=("Segoe UI", 9))
        port_lbl.pack(side="left", padx=(16, 4))
        self._muted_labels.append(port_lbl)

        port_entry = tk.Entry(top, textvariable=self.ports_var, width=11, relief="flat", font=("Consolas", 9))
        port_entry.pack(side="left", ipady=4, padx=(0, 8))
        self._entries.append(port_entry)

        self._make_btn(top, "Refresh Tabs", self.refresh_tabs, role="accent").pack(side="left", padx=3)
        self._make_btn(top, "Launch Chrome (Debug)", self.on_launch_chrome).pack(side="left", padx=3)
        self._make_btn(top, "Read Local .html", self.on_open_html_file).pack(side="left", padx=3)

        self.theme_btn = self._make_btn(top, "Light Mode", self.toggle_theme)
        self.theme_btn.pack(side="right", padx=(6, 0))

        # 2. Prominent Connected-To Status Banner
        status_bar = tk.Frame(self.root, padx=12, pady=8, highlightthickness=1)
        status_bar.pack(fill="x", padx=10, pady=(0, 5))
        self._panels.append(status_bar)

        self.connected_lbl = tk.Label(status_bar, textvariable=self.connected_var, font=("Segoe UI", 10, "bold"))
        self.connected_lbl.pack(side="left")

        self.notice_lbl = tk.Label(status_bar, textvariable=self.notice_var, font=("Segoe UI", 9))
        self.notice_lbl.pack(side="right")
        self._muted_labels.append(self.notice_lbl)

        # 3. OBS / Cheat Engine Style Tab Picker Panel
        picker = tk.Frame(self.root, padx=10, pady=8, highlightthickness=1)
        picker.pack(fill="x", padx=10, pady=4)
        self._panels.append(picker)

        picker_bar = tk.Frame(picker)
        picker_bar.pack(fill="x", pady=(0, 6))
        self._inner_frames.append(picker_bar)

        pick_lbl = tk.Label(
            picker_bar,
            text="1. Choose Browser Tab to Attach (Double-click or press Attach):",
            font=("Segoe UI", 9, "bold"),
        )
        pick_lbl.pack(side="left")
        self._fg_labels.append(pick_lbl)

        self._make_btn(picker_bar, "Detach", self.on_detach).pack(side="right", padx=(6, 0))
        self._make_btn(picker_bar, "Attach Selected", self.on_attach_selected, role="attach").pack(side="right", padx=(6, 0))

        filter_entry = tk.Entry(picker_bar, textvariable=self.filter_var, width=28, relief="flat", font=("Segoe UI", 9))
        filter_entry.pack(side="right", ipady=4, padx=(6, 0))
        self._entries.append(filter_entry)

        filt_lbl = tk.Label(picker_bar, text="Filter:", font=("Segoe UI", 9))
        filt_lbl.pack(side="right")
        self._muted_labels.append(filt_lbl)

        tree_frame = tk.Frame(picker)
        tree_frame.pack(fill="x")
        self._inner_frames.append(tree_frame)

        cols = ("port", "title", "domain", "url")
        self.tree = ttk.Treeview(tree_frame, columns=cols, show="headings", height=7, selectmode="browse")
        self.tree.heading("port", text="Port")
        self.tree.heading("title", text="Window / Tab Title")
        self.tree.heading("domain", text="Site")
        self.tree.heading("url", text="Full URL")
        self.tree.column("port", width=55, anchor="center", stretch=False)
        self.tree.column("title", width=340, anchor="w")
        self.tree.column("domain", width=180, anchor="w")
        self.tree.column("url", width=420, anchor="w")

        vsb = ttk.Scrollbar(tree_frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.pack(side="left", fill="x", expand=True)
        vsb.pack(side="right", fill="y")
        self.tree.bind("<Double-1>", lambda _e: self.on_attach_selected())

        # 4. Extraction Controls Bar
        ctrl = tk.Frame(self.root, padx=10, pady=8, highlightthickness=1)
        ctrl.pack(fill="x", padx=10, pady=4)
        self._panels.append(ctrl)

        ext_lbl = tk.Label(ctrl, text="2. Extract (0 AI Tokens):", font=("Segoe UI", 9, "bold"))
        ext_lbl.pack(side="left", padx=(0, 8))
        self._fg_labels.append(ext_lbl)

        self.mode_menu = ttk.Combobox(
            ctrl, textvariable=self.mode_var, values=["text", "main", "links", "html"], state="readonly", width=10
        )
        self.mode_menu.pack(side="left", padx=(0, 8))
        self.mode_menu.bind("<<ComboboxSelected>>", lambda _e: self.read_attached_tab() if self.attached_tab else None)

        self._make_btn(ctrl, "Read Tab Now", self.read_attached_tab, role="accent").pack(side="left", padx=3)

        watch_chk = tk.Checkbutton(
            ctrl,
            text="Auto-Watch (1.5s)",
            variable=self.watch_var,
            command=self.on_toggle_watch,
            font=("Segoe UI", 9),
        )
        watch_chk.pack(side="left", padx=(10, 4))
        self._checks.append(watch_chk)

        copy_chk = tk.Checkbutton(
            ctrl,
            text="Auto-Copy",
            variable=self.autocopy_var,
            font=("Segoe UI", 9),
        )
        copy_chk.pack(side="left", padx=4)
        self._checks.append(copy_chk)

        self._make_btn(ctrl, "Clear", self.clear_output).pack(side="right", padx=3)
        self._make_btn(ctrl, "Save Snapshot...", self.on_save_snapshot).pack(side="right", padx=3)
        self._make_btn(ctrl, "Pipe to agy (RAM)", self.on_pipe_agy).pack(side="right", padx=3)
        self._make_btn(ctrl, "Copy All Text", self.copy_to_clipboard, role="copy").pack(side="right", padx=3)

        # 5. Output Preview Box
        out_frame = tk.Frame(self.root, padx=8, pady=8, highlightthickness=1)
        out_frame.pack(fill="both", expand=True, padx=10, pady=(4, 6))
        self._panels.append(out_frame)

        self.text_box = tk.Text(
            out_frame,
            wrap="word",
            relief="flat",
            font=("Consolas", 10),
            padx=10,
            pady=8,
        )
        out_vsb = ttk.Scrollbar(out_frame, orient="vertical", command=self.text_box.yview)
        self.text_box.configure(yscrollcommand=out_vsb.set)
        self.text_box.pack(side="left", fill="both", expand=True)
        out_vsb.pack(side="right", fill="y")

        # 6. Bottom Footer
        self.footer = tk.Frame(self.root, padx=12, pady=4)
        self.footer.pack(fill="x", padx=10, pady=(0, 6))

        self.stats_lbl = tk.Label(self.footer, textvariable=self.stats_var, font=("Segoe UI", 9))
        self.stats_lbl.pack(side="left")
        self.tip_lbl = tk.Label(
            self.footer,
            text="No F12 needed — click 'Launch Chrome (Debug)' or start Chrome with --remote-debugging-port=9222",
            font=("Segoe UI", 8),
        )
        self.tip_lbl.pack(side="right")

    def apply_theme(self, name: str) -> None:
        self.theme_name = name if name in THEMES else "dark"
        t = THEMES[self.theme_name]
        self.root.configure(bg=t["bg"])
        self.footer.configure(bg=t["bg"])
        self.stats_lbl.configure(bg=t["bg"], fg=t["muted"])
        self.tip_lbl.configure(bg=t["bg"], fg=t["muted"])

        for p in self._panels:
            p.configure(bg=t["panel"], highlightbackground=t["border"])
        for f in self._inner_frames:
            f.configure(bg=t["panel"])
        for lbl in self._fg_labels:
            lbl.configure(bg=t["panel"], fg=t["fg"])
        for lbl in self._muted_labels:
            lbl.configure(bg=t["panel"], fg=t["muted"])
        for ent in self._entries:
            ent.configure(bg=t["input_bg"], fg=t["fg"], insertbackground=t["fg"])
        for chk in self._checks:
            chk.configure(
                bg=t["panel"],
                fg=t["fg"],
                selectcolor=t["input_bg"],
                activebackground=t["panel"],
                activeforeground=t["fg"],
            )
        for btn in self._std_buttons:
            btn.configure(bg=t["panel_alt"], fg=t["fg"], activebackground=t["accent"], activeforeground="#ffffff")
        for btn in self._accent_buttons:
            btn.configure(bg=t["accent"], fg="#ffffff", activebackground=t["copy_bg"], activeforeground="#ffffff")
        for btn in self._attach_buttons:
            btn.configure(bg=t["attach_bg"], fg="#ffffff", activebackground=t["green"], activeforeground="#ffffff")
        for btn in self._copy_buttons:
            btn.configure(bg=t["copy_bg"], fg="#ffffff", activebackground=t["accent"], activeforeground="#ffffff")

        self.text_box.configure(bg=t["input_bg"], fg=t["fg"], insertbackground=t["fg"])
        self.theme_btn.configure(text="Light Mode" if self.theme_name == "dark" else "Dark Mode")

        self.style.configure(
            "Treeview",
            background=t["input_bg"],
            foreground=t["fg"],
            fieldbackground=t["input_bg"],
            rowheight=26,
            borderwidth=0,
        )
        self.style.configure(
            "Treeview.Heading",
            background=t["panel_alt"],
            foreground=t["fg"],
            relief="flat",
            font=("Segoe UI", 9, "bold"),
        )
        self.style.map("Treeview", background=[("selected", t["sel_bg"])], foreground=[("selected", t["sel_fg"])])
        self.style.configure(
            "TCombobox",
            fieldbackground=t["input_bg"],
            background=t["panel_alt"],
            foreground=t["fg"],
        )
        self._update_connection_banner()

    def toggle_theme(self) -> None:
        self.apply_theme("light" if self.theme_name == "dark" else "dark")

    def _update_connection_banner(self) -> None:
        t = THEMES[self.theme_name]
        if self.attached_tab:
            title = self.attached_tab.title[:58]
            self.connected_var.set(f"Status: Connected to '{title}'  [{self.attached_tab.domain}]")
            self.connected_lbl.configure(bg=t["panel"], fg=t["green"])
        elif self.local_html_name:
            self.connected_var.set(f"Status: Connected to '{self.local_html_name}'  [Local HTML]")
            self.connected_lbl.configure(bg=t["panel"], fg=t["green"])
        else:
            self.connected_var.set("Status: Connected to ''  (Standby — pick a tab below)")
            self.connected_lbl.configure(bg=t["panel"], fg=t["amber"])

    def _set_notice(self, msg: str, clear_after_ms: int | None = None) -> None:
        if self._notice_after_id is not None:
            try:
                self.root.after_cancel(self._notice_after_id)
            except tk.TclError:
                pass
            self._notice_after_id = None
        self.notice_var.set(msg)
        if clear_after_ms:
            self._notice_after_id = self.root.after(clear_after_ms, lambda: self.notice_var.set("Standby"))

    def _parse_ports(self) -> list[int]:
        ports: list[int] = []
        for part in self.ports_var.get().split(","):
            part = part.strip()
            if part.isdigit():
                ports.append(int(part))
        return ports or [9222]

    def refresh_tabs(self) -> None:
        ports = self._parse_ports()
        self.all_tabs = list_tabs(ports=ports)
        self._apply_filter()
        if not self.all_tabs:
            self._set_notice(f"No debug tabs found on port(s) {ports} — click 'Launch Chrome (Debug)'")
        else:
            self._set_notice(f"Found {len(self.all_tabs)} tab(s) ready to attach")

    def _apply_filter(self) -> None:
        query = self.filter_var.get().strip().lower()
        for item in self.tree.get_children():
            self.tree.delete(item)
        self.filtered_tabs = [
            t for t in self.all_tabs
            if not query or query in t.title.lower() or query in t.url.lower()
        ]
        for idx, tab in enumerate(self.filtered_tabs):
            self.tree.insert("", "end", iid=str(idx), values=(tab.port, tab.title, tab.domain, tab.url))

    def on_launch_chrome(self) -> None:
        port = self._parse_ports()[0]
        ok, msg = launch_debug_browser(port)
        if not ok:
            messagebox.showerror("Browser Launch Failed", msg)
            return
        self._set_notice(msg + " Refreshing in 2s...")
        self.root.after(2000, self.refresh_tabs)

    def on_open_html_file(self) -> None:
        path = filedialog.askopenfilename(
            title="Select Local HTML File (0 Tokens)",
            filetypes=[("HTML Files", "*.html;*.htm"), ("All Files", "*.*")],
        )
        if not path:
            return
        try:
            text = extract_text_from_html_file(path)
        except Exception as exc:
            messagebox.showerror("HTML Read Error", str(exc))
            return
        self.attached_tab = None
        self.local_html_name = os.path.basename(path)
        self.watch_var.set(False)
        self._stop_watch()
        self._update_connection_banner()
        self._set_notice("Loaded local HTML (0 AI tokens)")
        self._set_output(text)

    def on_attach_selected(self) -> None:
        sel = self.tree.selection()
        if not sel:
            messagebox.showinfo("Select a Tab", "Click a browser tab in the list first.")
            return
        idx = int(sel[0])
        if idx < 0 or idx >= len(self.filtered_tabs):
            return
        self.attached_tab = self.filtered_tabs[idx]
        self.local_html_name = None
        self.last_hash = ""
        self._update_connection_banner()
        self._set_notice("Attached — reading live DOM...")
        self.read_attached_tab()
        if self.watch_var.get():
            self._start_watch()

    def on_detach(self) -> None:
        self._stop_watch()
        self.watch_var.set(False)
        self.attached_tab = None
        self.local_html_name = None
        self._update_connection_banner()
        self._set_notice("Detached")

    def read_attached_tab(self) -> None:
        if not self.attached_tab:
            messagebox.showinfo("Not Attached", "Choose a browser tab in the list and click Attach first.")
            return
        tab = self.attached_tab
        mode = self.mode_var.get()

        def worker() -> None:
            try:
                res = extract_from_tab(tab, mode=mode)
                self._ui_queue.put(("extracted", res))
            except Exception as exc:
                self._ui_queue.put(("error", str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def on_toggle_watch(self) -> None:
        if self.watch_var.get():
            if not self.attached_tab:
                self.watch_var.set(False)
                messagebox.showinfo("Not Attached", "Attach to a tab before enabling Auto-Watch.")
                return
            self._start_watch()
        else:
            self._stop_watch()
            self._set_notice("Auto-Watch paused")

    def _start_watch(self) -> None:
        self._stop_watch()
        self._watch_stop.clear()
        self._set_notice("Auto-Watch active (1.5s, 0 AI tokens)")

        def loop() -> None:
            client: SimpleCDPClient | None = None
            current_tab = self.attached_tab
            try:
                while not self._watch_stop.is_set() and current_tab is not None:
                    try:
                        if client is None:
                            client = SimpleCDPClient(current_tab.ws_url, timeout=10.0)
                            client.connect()
                        res = extract_from_client(client, current_tab, mode=self.mode_var.get())
                        self._ui_queue.put(("watch_tick", res))
                    except Exception:
                        if client is not None:
                            client.close()
                            client = None
                        # Attempt one re-resolve in case navigation refreshed the target ws_url
                        refreshed = [t for t in list_tabs(ports=[current_tab.port]) if t.id == current_tab.id]
                        if refreshed:
                            current_tab = refreshed[0]
                            self.attached_tab = current_tab
                            try:
                                client = SimpleCDPClient(current_tab.ws_url, timeout=10.0)
                                client.connect()
                                res = extract_from_client(client, current_tab, mode=self.mode_var.get())
                                self._ui_queue.put(("watch_tick", res))
                            except Exception as exc2:
                                self._ui_queue.put(("watch_err", str(exc2)))
                                break
                        else:
                            self._ui_queue.put(("watch_err", "Attached tab closed or unreachable."))
                            break
                    self._watch_stop.wait(1.5)
            finally:
                if client is not None:
                    client.close()

        self._watch_thread = threading.Thread(target=loop, daemon=True)
        self._watch_thread.start()

    def _stop_watch(self) -> None:
        self._watch_stop.set()

    def _poll_queue(self) -> None:
        try:
            while True:
                kind, payload = self._ui_queue.get_nowait()
                if kind == "extracted" and isinstance(payload, dict):
                    self._set_output(payload.get("content", ""))
                    self._set_notice(f"Read updated at {time.strftime('%H:%M:%S')}")
                elif kind == "watch_tick" and isinstance(payload, dict):
                    text = payload.get("content", "")
                    digest = hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()
                    if digest != self.last_hash:
                        self.last_hash = digest
                        self._set_output(text)
                        self._set_notice(f"Live update at {time.strftime('%H:%M:%S')}")
                elif kind == "error":
                    self._set_notice(f"Read error: {payload}")
                elif kind == "watch_err":
                    self._set_notice(f"Watch stopped: {payload}")
                    self.watch_var.set(False)
                    self._stop_watch()
        except queue.Empty:
            pass
        self.root.after(100, self._poll_queue)

    def _set_output(self, text: str) -> None:
        self.current_text = text
        self.last_hash = hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()
        self.text_box.delete("1.0", "end")
        self.text_box.insert("1.0", text)
        lines = text.count("\n") + 1 if text else 0
        self.stats_var.set(
            f"Chars: {len(text):,}  |  Lines: {lines:,}  |  ~Est. LLM Tokens if pasted: {estimate_tokens(text):,}  |  Tokens spent extracting: 0"
        )
        if self.autocopy_var.get() and text:
            self.copy_to_clipboard(silent=True)

    def copy_to_clipboard(self, silent: bool = False) -> None:
        if not self.current_text:
            if not silent:
                messagebox.showinfo("Empty", "Nothing extracted yet to copy.")
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(self.current_text)
        self.root.update()
        if not silent:
            self._set_notice("Copied to clipboard (0 disk writes)", clear_after_ms=2500)

    def on_pipe_agy(self) -> None:
        if not self.current_text:
            messagebox.showinfo("Empty", "Extract text from a tab or HTML file first.")
            return
        self._set_notice("Piping text to `agy` via stdin (RAM)...")

        def worker() -> None:
            ok, msg = pipe_text_to_agy(self.current_text)
            self.root.after(0, lambda: self._show_agy_result(ok, msg))

        threading.Thread(target=worker, daemon=True).start()

    def _show_agy_result(self, ok: bool, msg: str) -> None:
        if ok:
            self._set_notice("`agy` finished", clear_after_ms=3000)
            messagebox.showinfo("agy Response", msg[:3000])
        else:
            self._set_notice("`agy` unavailable / failed")
            messagebox.showwarning("Pipe to agy", msg)

    def on_save_snapshot(self) -> None:
        if not self.current_text:
            messagebox.showinfo("Empty", "Nothing extracted yet to save.")
            return
        default_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "Staging"))
        if not os.path.isdir(default_dir):
            default_dir = os.path.dirname(__file__)
        path = filedialog.asksaveasfilename(
            initialdir=default_dir,
            defaultextension=".txt",
            filetypes=[("Text File", "*.txt"), ("Markdown File", "*.md"), ("All Files", "*.*")],
        )
        if not path:
            return
        with open(path, "w", encoding="utf-8") as f:
            f.write(self.current_text)
        self._set_notice(f"Saved snapshot: {os.path.basename(path)}", clear_after_ms=3000)

    def clear_output(self) -> None:
        self._set_output("")
        self._set_notice("Cleared preview", clear_after_ms=2000)

    def _on_close(self) -> None:
        self._stop_watch()
        self.root.destroy()


def run_cli(args: argparse.Namespace) -> int:
    """Headless/terminal mode for listing, attaching, watching, or reading local HTML."""
    if args.html:
        text = extract_text_from_html_file(args.html)
        if args.pipe_agy:
            ok, msg = pipe_text_to_agy(text)
            print(msg)
            return 0 if ok else 1
        print(text)
        return 0

    ports = [int(p.strip()) for p in args.ports.split(",") if p.strip().isdigit()] or [9222]
    tabs = list_tabs(ports=ports)

    if args.list or args.attach is None:
        if not tabs:
            print(f"No attachable Chrome/Edge tabs found on ports {ports}.")
            print("Start Chrome with --remote-debugging-port=9222 or click 'Launch Chrome (Debug)' in the GUI.")
            return 1
        for i, t in enumerate(tabs):
            print(f"[{i}] ({t.port}) {t.title} — {t.url}")
        if args.list:
            return 0
        choice = input("\nSelect tab index to attach (or 'q' to quit): ").strip()
        if choice.lower() in {"q", "quit", ""}:
            return 0
        args.attach = choice

    target: BrowserTab | None = None
    if str(args.attach).isdigit():
        idx = int(args.attach)
        if 0 <= idx < len(tabs):
            target = tabs[idx]
    else:
        needle = str(args.attach).lower()
        for t in tabs:
            if needle in t.title.lower() or needle in t.url.lower():
                target = t
                break

    if not target:
        print(f"No tab matched '{args.attach}'.", file=sys.stderr)
        return 1

    if args.watch:
        last = ""
        print(f"Connected to '{target.title}' ({target.url}) — Ctrl+C to stop", file=sys.stderr)
        try:
            with SimpleCDPClient(target.ws_url, timeout=10.0) as client:
                while True:
                    res = extract_from_client(client, target, mode=args.mode)
                    digest = hashlib.sha256(res["content"].encode("utf-8")).hexdigest()
                    if digest != last:
                        last = digest
                        print(f"\n--- UPDATE ({time.strftime('%H:%M:%S')}) ---\n{res['content']}")
                        if args.pipe_agy and res["content"]:
                            _, msg = pipe_text_to_agy(res["content"])
                            print(f"\n[agy] {msg}")
                    time.sleep(1.5)
        except KeyboardInterrupt:
            return 0

    res = extract_from_tab(target, mode=args.mode)
    if args.pipe_agy:
        ok, msg = pipe_text_to_agy(res["content"])
        print(msg)
        return 0 if ok else 1
    print(res["content"])
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Browser Reader: OBS/Cheat-Engine standby Chrome tab attacher & zero-token text extractor."
    )
    parser.add_argument("--cli", action="store_true", help="Run in terminal/CLI mode instead of GUI")
    parser.add_argument("--list", action="store_true", help="List open Chrome/Edge tabs on debug ports")
    parser.add_argument("--attach", help="Tab index or title/URL substring to attach to")
    parser.add_argument("--mode", choices=["text", "main", "links", "html"], default="text", help="Extraction mode")
    parser.add_argument("--watch", action="store_true", help="Poll attached tab every 1.5s and print changes")
    parser.add_argument("--html", help="Extract clean text directly from a local .html file (0 tokens)")
    parser.add_argument("--ports", default="9222,9223", help="Comma-separated CDP ports to scan")
    parser.add_argument("--theme", choices=["dark", "light"], default="dark", help="Initial GUI theme")
    parser.add_argument("--pipe-agy", action="store_true", help="Pipe extracted text to `agy` via stdin (RAM)")
    args = parser.parse_args()

    if args.cli or args.list or args.attach is not None or args.html:
        return run_cli(args)

    ports = [int(p.strip()) for p in args.ports.split(",") if p.strip().isdigit()] or [9222, 9223]
    root = tk.Tk()
    BrowserReaderApp(root, default_ports=ports, theme=args.theme)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
