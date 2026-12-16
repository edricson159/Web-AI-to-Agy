"""Browser Reader — Local Standby Bridge Server (127.0.0.1:9299).

Serves the modern HTML/CSS standby UI and exposes a localhost-only RAM bridge
so Antigravity (`/browseread`) can pull ONLY the latest AI reply or selected div
from the attached Chrome tab with zero disk writes and strict token caps.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import threading
import time
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from cdp_client import (
    BrowserSessionManager,
    BrowserTab,
    discover_devtools_active_ports,
    list_replies_from_tab,
    list_tabs,
    read_scoped_from_tab,
)

BRIDGE_HOST = "127.0.0.1"
BRIDGE_PORT = 9299
UI_HTML_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui", "index.html")


def find_chromium_executable() -> tuple[str, str] | None:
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
    flags = (subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP) if os.name == "nt" else 0
    subprocess.Popen(args, creationflags=flags, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return True, f"Launched {name} on debug port {port}."


def open_modern_app_window(url: str) -> None:
    """Open the standby UI in Chromium --app mode reusing the warm browser engine (instant load)."""
    found = find_chromium_executable()
    if found:
        _, exe_path = found
        flags = (subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP) if os.name == "nt" else 0
        subprocess.Popen(
            [exe_path, f"--app={url}", "--window-size=1180,780"],
            creationflags=flags,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return
    webbrowser.open(url)


class BridgeState:
    """Thread-safe in-memory bridge state (zero disk writes)."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.sessions = BrowserSessionManager()
        self.ports: list[int] = [9222, 9223]
        self.tabs_by_id: dict[str, BrowserTab] = {}
        self.attached_tab: BrowserTab | None = None
        self.scope: str = "latest"
        self.div_index: int | None = None
        self.custom_selector: str = ""
        self.max_chars: int = 12000
        self.started_at: float = time.monotonic()
        self.last_heartbeat: float = self.started_at
        self.ui_seen: bool = False
        self.close_requested_at: float | None = None

    def mark_heartbeat(self) -> None:
        with self.lock:
            self.ui_seen = True
            self.last_heartbeat = time.monotonic()
            self.close_requested_at = None

    def mark_ui_closed(self) -> None:
        with self.lock:
            self.close_requested_at = time.monotonic()

    def tab_dict(self, tab: BrowserTab | None) -> dict[str, Any] | None:
        if tab is None:
            return None
        return {
            "id": tab.id,
            "title": tab.title,
            "url": tab.url,
            "domain": tab.domain,
            "port": tab.port,
            "browser": tab.browser_name,
            "via_existing_chrome": bool(tab.browser_ws_url),
        }

    def refresh_tabs(self, ports: list[int] | None = None) -> list[dict[str, Any]]:
        with self.lock:
            if ports:
                self.ports = ports
            target_ports = list(self.ports)
        tabs = list_tabs(ports=target_ports, session_manager=self.sessions)
        with self.lock:
            self.tabs_by_id = {t.id: t for t in tabs}
            if self.attached_tab and self.attached_tab.id in self.tabs_by_id:
                self.attached_tab = self.tabs_by_id[self.attached_tab.id]
            return [self.tab_dict(t) for t in tabs if t is not None]  # type: ignore[misc]

    def resolve_attached(self) -> BrowserTab | None:
        with self.lock:
            tab = self.attached_tab
        if tab is None:
            return None
        if tab.browser_ws_url:
            return tab  # persistent session resolves targetId directly
        fresh = [t for t in list_tabs(ports=[tab.port], session_manager=self.sessions) if t.id == tab.id]
        if fresh:
            with self.lock:
                self.attached_tab = fresh[0]
            return fresh[0]
        return tab


def make_handler(state: BridgeState) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: object) -> None:
            return  # keep background server silent

        def _send_json(self, payload: dict[str, Any], status: int = 200) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _read_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(length).decode("utf-8", errors="replace")
            try:
                data = json.loads(raw)
                return data if isinstance(data, dict) else {}
            except json.JSONDecodeError:
                return {}

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            if parsed.path != "/favicon.ico":
                state.mark_heartbeat()

            if parsed.path == "/favicon.ico":
                self.send_response(204)
                self.end_headers()
                return

            if parsed.path in ("/", "/index.html"):
                state.mark_heartbeat()
                try:
                    with open(UI_HTML_PATH, "rb") as f:
                        html_bytes = f.read()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(html_bytes)))
                    self.end_headers()
                    self.wfile.write(html_bytes)
                except OSError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=500)
                return

            if parsed.path == "/api/status":
                with state.lock:
                    self._send_json({
                        "ok": True,
                        "attached": state.tab_dict(state.attached_tab),
                        "scope": state.scope,
                        "div_index": state.div_index,
                        "custom_selector": state.custom_selector,
                        "max_chars": state.max_chars,
                    })
                return

            if parsed.path == "/api/tabs":
                ports_str = (qs.get("ports") or [""])[0]
                ports = [int(p.strip()) for p in ports_str.split(",") if p.strip().isdigit()]
                active_ports = discover_devtools_active_ports()
                tabs = state.refresh_tabs(ports or None)
                with state.lock:
                    attached = state.tab_dict(state.attached_tab)
                self._send_json({
                    "ok": True,
                    "tabs": tabs,
                    "attached": attached,
                    "existing_chrome_detected": len(active_ports) > 0,
                    "detected_browsers": [a["browser"] for a in active_ports],
                })
                return

            if parsed.path == "/api/replies":
                tab = state.resolve_attached()
                if not tab:
                    self._send_json({"ok": False, "error": "No browser tab attached.", "items": []}, status=400)
                    return
                with state.lock:
                    selector = state.custom_selector
                try:
                    data = list_replies_from_tab(tab, custom_selector=selector, session_manager=state.sessions)
                    data["ok"] = True
                    self._send_json(data)
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc), "items": []}, status=500)
                return

            if parsed.path == "/api/read":
                tab = state.resolve_attached()
                if not tab:
                    self._send_json(
                        {"ok": False, "error": "No browser tab attached in Browser Reader standby window."},
                        status=400,
                    )
                    return
                with state.lock:
                    scope = (qs.get("scope") or [state.scope])[0]
                    div_raw = (qs.get("div") or [None])[0]
                    div_index = int(div_raw) if (div_raw is not None and str(div_raw).lstrip("-").isdigit()) else state.div_index
                    selector = (qs.get("selector") or [state.custom_selector])[0]
                    max_raw = (qs.get("max_chars") or [str(state.max_chars)])[0]
                    max_chars = int(max_raw) if str(max_raw).isdigit() else state.max_chars

                # Hard safety cap so no caller can accidentally dump an unbounded thread
                max_chars = max(500, min(max_chars, 20000))
                try:
                    res = read_scoped_from_tab(
                        tab,
                        scope=scope,
                        div_index=div_index,
                        custom_selector=selector,
                        max_chars=max_chars,
                        session_manager=state.sessions,
                    )
                    res["ok"] = True
                    self._send_json(res)
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=500)
                return

            self._send_json({"ok": False, "error": "Not found"}, status=404)

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            body = self._read_body()
            if parsed.path != "/api/ui-closed":
                state.mark_heartbeat()

            if parsed.path == "/api/heartbeat":
                state.mark_heartbeat()
                self._send_json({"ok": True})
                return

            if parsed.path == "/api/ui-closed":
                state.mark_ui_closed()
                self._send_json({"ok": True})
                return

            if parsed.path == "/api/attach":
                tab_id = str(body.get("id") or "")
                with state.lock:
                    tab = state.tabs_by_id.get(tab_id)
                if not tab:
                    state.refresh_tabs()
                    with state.lock:
                        tab = state.tabs_by_id.get(tab_id)
                if not tab:
                    self._send_json({"ok": False, "error": "Tab not found. Click Refresh Tabs."}, status=404)
                    return
                with state.lock:
                    prev_tab = state.attached_tab
                    state.attached_tab = tab
                    state.div_index = None
                if prev_tab is not None and prev_tab.id != tab.id:
                    state.sessions.detach_tab(prev_tab)
                self._send_json({"ok": True, "attached": state.tab_dict(tab)})
                return

            if parsed.path == "/api/detach":
                with state.lock:
                    prev_tab = state.attached_tab
                    state.attached_tab = None
                    state.div_index = None
                state.sessions.detach_tab(prev_tab)
                self._send_json({"ok": True, "attached": None})
                return

            if parsed.path == "/api/config":
                with state.lock:
                    if body.get("scope") in ("latest", "div", "all"):
                        state.scope = str(body["scope"])
                    if "div_index" in body:
                        val = body["div_index"]
                        state.div_index = int(val) if val is not None else None
                    if "custom_selector" in body:
                        state.custom_selector = str(body["custom_selector"] or "")
                    if "max_chars" in body and str(body["max_chars"]).isdigit():
                        state.max_chars = max(500, min(int(body["max_chars"]), 20000))
                self._send_json({"ok": True})
                return

            if parsed.path == "/api/launch-chrome":
                port = int(body.get("port") or 9222)
                ok, msg = launch_debug_browser(port)
                self._send_json({"ok": ok, "message": msg})
                return

            self._send_json({"ok": False, "error": "Not found"}, status=404)

    return Handler


def is_port_open(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.4)
        return s.connect_ex((host, port)) == 0


class FastThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def _start_auto_exit_watchdog(server: ThreadingHTTPServer, state: BridgeState) -> None:
    """Exit the background server cleanly when the Browser Reader UI window closes."""
    def watch() -> None:
        while True:
            time.sleep(1.0)
            now = time.monotonic()
            should_exit = False
            with state.lock:
                # 1. Explicit window close (3s grace so F5 reload cancels it)
                if state.close_requested_at is not None and (now - state.close_requested_at) >= 3.0:
                    should_exit = True
                # 2. UI was open but stopped sending heartbeats (90s tolerates Chrome background timer throttling)
                elif state.ui_seen and (now - state.last_heartbeat) >= 90.0:
                    should_exit = True
                # 3. UI never connected within 45s of launch
                elif not state.ui_seen and (now - state.started_at) >= 45.0:
                    should_exit = True
            if should_exit:
                state.sessions.close_all()
                server.shutdown()
                return

    threading.Thread(target=watch, daemon=True).start()


def main() -> int:
    parser = argparse.ArgumentParser(description="Web AI to Agy standby UI & local RAM bridge server.")
    parser.add_argument("--port", type=int, default=BRIDGE_PORT, help="Bridge HTTP port (default 9299)")
    parser.add_argument("--no-browser", action="store_true", help="Start server without opening UI window")
    parser.add_argument("--no-auto-exit", action="store_true", help="Keep server running even if UI window closes")
    args = parser.parse_args()

    url = f"http://{BRIDGE_HOST}:{args.port}/"
    if is_port_open(BRIDGE_HOST, args.port):
        if not args.no_browser:
            open_modern_app_window(url)
        return 0

    state = BridgeState()
    server = FastThreadingHTTPServer((BRIDGE_HOST, args.port), make_handler(state))
    if not args.no_browser:
        threading.Thread(target=open_modern_app_window, args=(url,), daemon=True).start()
        if not args.no_auto_exit:
            _start_auto_exit_watchdog(server, state)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        state.sessions.close_all()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
