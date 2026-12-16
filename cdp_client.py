"""Pure-stdlib Chrome DevTools Protocol (CDP) & local HTML text extractor.

Supports BOTH:
  1. Existing normal Chrome / Edge / Brave (Chrome 144+ `chrome://inspect/#remote-debugging`)
     via `DevToolsActivePort` + a single persistent browser WebSocket (`Target.getTargets` &
     `Target.attachToTarget` with `flatten: true`) — prompts "Allow" only once!
  2. Classic `--remote-debugging-port=9222` HTTP `/json/list` fallback.

Zero third-party dependencies and zero LLM tokens used during discovery,
attachment, HTML stripping, or DOM text extraction.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import re
import socket
import struct
import threading
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any


@dataclass(frozen=True)
class BrowserTab:
    """Represents an attachable browser target (tab/page)."""

    id: str
    title: str
    url: str
    tab_type: str
    ws_url: str
    port: int
    browser_ws_url: str = ""
    browser_name: str = "Chrome"

    @property
    def domain(self) -> str:
        parsed = urllib.parse.urlparse(self.url)
        return parsed.netloc or parsed.scheme or "local"


class _HTMLTextExtractor(HTMLParser):
    """Lightweight HTML-to-readable-text parser using Python stdlib only."""

    _SKIP_TAGS = {"script", "style", "noscript", "svg", "template", "head"}
    _BLOCK_TAGS = {
        "p", "div", "section", "article", "header", "footer", "main", "aside",
        "h1", "h2", "h3", "h4", "h5", "h6", "li", "tr", "blockquote", "pre",
        "br", "hr", "table", "ul", "ol",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        if tag_l in self._SKIP_TAGS:
            self._skip_depth += 1
        elif self._skip_depth == 0 and tag_l in self._BLOCK_TAGS:
            self._chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l in self._SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
        elif self._skip_depth == 0 and tag_l in self._BLOCK_TAGS:
            self._chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data:
            self._chunks.append(data)

    def get_text(self) -> str:
        raw = "".join(self._chunks)
        lines = [re.sub(r"[ \t]+", " ", line).strip() for line in raw.splitlines()]
        cleaned: list[str] = []
        blank_run = 0
        for line in lines:
            if not line:
                blank_run += 1
                if blank_run <= 1 and cleaned:
                    cleaned.append("")
            else:
                blank_run = 0
                cleaned.append(line)
        return "\n".join(cleaned).strip()


def extract_text_from_html_string(raw_html: str) -> str:
    """Convert raw HTML markup into clean readable text with zero browser/LLM cost."""
    parser = _HTMLTextExtractor()
    parser.feed(raw_html)
    parser.close()
    return parser.get_text()


def extract_text_from_html_file(file_path: str) -> str:
    """Read a local .html/.htm file and return clean visible text."""
    with open(file_path, "r", encoding="utf-8", errors="replace") as f:
        return extract_text_from_html_string(f.read())


def discover_devtools_active_ports() -> list[dict[str, Any]]:
    """Find DevToolsActivePort files written by existing Chrome 144+/Edge/Brave browsers."""
    candidates: list[tuple[str, str]] = []
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "")
        if local_app:
            candidates = [
                ("Chrome", os.path.join(local_app, "Google", "Chrome", "User Data", "DevToolsActivePort")),
                ("Chrome Beta", os.path.join(local_app, "Google", "Chrome Beta", "User Data", "DevToolsActivePort")),
                ("Chrome Canary", os.path.join(local_app, "Google", "Chrome SxS", "User Data", "DevToolsActivePort")),
                ("Edge", os.path.join(local_app, "Microsoft", "Edge", "User Data", "DevToolsActivePort")),
                ("Brave", os.path.join(local_app, "BraveSoftware", "Brave-Browser", "User Data", "DevToolsActivePort")),
            ]
    else:
        home = os.path.expanduser("~")
        candidates = [
            ("Chrome", os.path.join(home, ".config", "google-chrome", "DevToolsActivePort")),
            ("Chrome", os.path.join(home, "Library", "Application Support", "Google", "Chrome", "DevToolsActivePort")),
            ("Chromium", os.path.join(home, ".config", "chromium", "DevToolsActivePort")),
        ]

    found: list[dict[str, Any]] = []
    seen_ws: set[str] = set()
    for name, path in candidates:
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                lines = [ln.strip() for ln in f.read().splitlines() if ln.strip()]
            if len(lines) >= 2 and lines[0].isdigit():
                port = int(lines[0])
                ws_path = lines[1]
                ws_url = f"ws://127.0.0.1:{port}{ws_path}"
                if ws_url not in seen_ws:
                    seen_ws.add(ws_url)
                    found.append({"browser": name, "port": port, "ws_url": ws_url, "file": path})
        except OSError:
            continue
    return found


class SimpleCDPClient:
    """Minimal RFC 6455 WebSocket client for local CDP endpoints (ws://127.0.0.1)."""

    def __init__(self, ws_url: str, timeout: float = 15.0) -> None:
        self.ws_url = ws_url
        self.timeout = timeout
        self._sock: socket.socket | None = None
        self._extra: bytes = b""
        self._cmd_id = 0

    @property
    def is_connected(self) -> bool:
        return self._sock is not None

    def connect(self) -> None:
        parsed = urllib.parse.urlparse(self.ws_url)
        if parsed.scheme != "ws":
            raise ValueError(f"Only ws:// CDP endpoints are supported, got: {self.ws_url}")
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        sock = socket.create_connection((host, port), timeout=self.timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        handshake = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        sock.sendall(handshake.encode("ascii"))

        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                sock.close()
                raise ConnectionError("CDP WebSocket handshake closed (or remote debugging prompt was dismissed).")
            buf += chunk

        header_end = buf.index(b"\r\n\r\n")
        header_text = buf[:header_end].decode("latin-1")
        status_line = header_text.splitlines()[0] if header_text else ""
        if "101" not in status_line:
            sock.close()
            raise ConnectionError(f"CDP WebSocket upgrade failed: {status_line}")

        expected_accept = base64.b64encode(
            hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
        ).decode("ascii")
        if expected_accept not in header_text:
            sock.close()
            raise ConnectionError("Invalid Sec-WebSocket-Accept in CDP handshake.")

        self._sock = sock
        self._extra = buf[header_end + 4 :]

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._send_frame(0x8, b"")
            except OSError:
                pass
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
            self._extra = b""

    def __enter__(self) -> SimpleCDPClient:
        self.connect()
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def _recv_exact(self, n: int) -> bytes:
        assert self._sock is not None
        out = bytearray()
        if self._extra:
            take = min(n, len(self._extra))
            out.extend(self._extra[:take])
            self._extra = self._extra[take:]
        while len(out) < n:
            chunk = self._sock.recv(n - len(out))
            if not chunk:
                raise ConnectionError("CDP WebSocket connection closed while reading.")
            out.extend(chunk)
        return bytes(out)

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        assert self._sock is not None
        mask = os.urandom(4)
        length = len(payload)
        header = bytearray([0x80 | (opcode & 0x0F)])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def _recv_message(self) -> str:
        fragments: list[bytes] = []
        while True:
            b1, b2 = self._recv_exact(2)
            fin = (b1 & 0x80) != 0
            opcode = b1 & 0x0F
            masked = (b2 & 0x80) != 0
            length = b2 & 0x7F
            if length == 126:
                (length,) = struct.unpack("!H", self._recv_exact(2))
            elif length == 127:
                (length,) = struct.unpack("!Q", self._recv_exact(8))
            mask = self._recv_exact(4) if masked else b""
            payload = self._recv_exact(length)
            if masked:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))

            if opcode == 0x8:  # Close
                raise ConnectionError("CDP target closed the WebSocket session.")
            if opcode == 0x9:  # Ping
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:  # Pong
                continue

            fragments.append(payload)
            if fin:
                return b"".join(fragments).decode("utf-8", errors="replace")

    def call(self, method: str, params: dict[str, Any] | None = None, session_id: str | None = None) -> dict[str, Any]:
        if self._sock is None:
            self.connect()
        self._cmd_id += 1
        cid = self._cmd_id
        req: dict[str, Any] = {"id": cid, "method": method, "params": params or {}}
        if session_id:
            req["sessionId"] = session_id
        self._send_frame(0x1, json.dumps(req).encode("utf-8"))

        while True:
            raw = self._recv_message()
            data = json.loads(raw)
            if data.get("id") == cid:
                if "error" in data:
                    raise RuntimeError(f"CDP error ({method}): {data['error']}")
                return data.get("result", {})

    def evaluate(self, expression: str, session_id: str | None = None) -> Any:
        result = self.call(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": True,
            },
            session_id=session_id,
        )
        if "exceptionDetails" in result:
            details = result["exceptionDetails"]
            raise RuntimeError(f"Page JS error: {details.get('text', details)}")
        return result.get("result", {}).get("value")


class BrowserSessionManager:
    """Maintains persistent browser WebSocket connections for Chrome 144+ DevToolsActivePort.

    Keeping one persistent browser WebSocket per endpoint means Chrome only shows the
    "Allow remote debugging?" confirmation once, then all tab listing & reading is instant.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._clients: dict[str, SimpleCDPClient] = {}
        self._sessions: dict[tuple[str, str], str] = {}  # (browser_ws_url, target_id) -> sessionId

    def _get_client(self, browser_ws_url: str, timeout: float = 30.0) -> SimpleCDPClient:
        client = self._clients.get(browser_ws_url)
        if client is not None and client.is_connected:
            return client
        client = SimpleCDPClient(browser_ws_url, timeout=timeout)
        client.connect()
        self._clients[browser_ws_url] = client
        return client

    def _drop_client(self, browser_ws_url: str) -> None:
        old = self._clients.pop(browser_ws_url, None)
        if old is not None:
            old.close()
        stale_keys = [k for k in self._sessions if k[0] == browser_ws_url]
        for k in stale_keys:
            self._sessions.pop(k, None)

    def list_active_port_tabs(self, include_internal: bool = False) -> tuple[list[BrowserTab], list[dict[str, Any]]]:
        endpoints = discover_devtools_active_ports()
        tabs: list[BrowserTab] = []
        seen_ids: set[str] = set()

        for ep in endpoints:
            ws_url = ep["ws_url"]
            with self._lock:
                try:
                    client = self._get_client(ws_url, timeout=25.0)
                    res = client.call("Target.getTargets")
                except Exception:
                    self._drop_client(ws_url)
                    continue

            for info in res.get("targetInfos", []):
                tid = str(info.get("targetId") or "")
                ttype = str(info.get("type") or "unknown")
                turl = str(info.get("url") or "")
                title = str(info.get("title") or "(untitled)").strip() or "(untitled)"
                if not tid or tid in seen_ids:
                    continue
                if not include_internal:
                    if ttype != "page":
                        continue
                    if turl.startswith(("devtools://", "chrome-extension://", "http://127.0.0.1:9299", "http://localhost:9299")):
                        continue
                seen_ids.add(tid)
                tabs.append(
                    BrowserTab(
                        id=tid,
                        title=title,
                        url=turl,
                        tab_type=ttype,
                        ws_url="",
                        port=int(ep["port"]),
                        browser_ws_url=ws_url,
                        browser_name=str(ep["browser"]),
                    )
                )
        return tabs, endpoints

    def evaluate_on_tab(self, tab: BrowserTab, expression: str, timeout: float = 15.0) -> Any:
        if tab.browser_ws_url:
            ws_url = tab.browser_ws_url
            with self._lock:
                for attempt in range(2):
                    try:
                        client = self._get_client(ws_url, timeout=timeout)
                        sid = self._sessions.get((ws_url, tab.id))
                        if not sid:
                            attached = client.call(
                                "Target.attachToTarget",
                                {"targetId": tab.id, "flatten": True},
                            )
                            sid = str(attached.get("sessionId") or "")
                            if not sid:
                                raise RuntimeError("Target.attachToTarget returned no sessionId")
                            self._sessions[(ws_url, tab.id)] = sid
                        return client.evaluate(expression, session_id=sid)
                    except Exception:
                        self._sessions.pop((ws_url, tab.id), None)
                        if attempt == 0:
                            self._drop_client(ws_url)
                            continue
                        raise
        with SimpleCDPClient(tab.ws_url, timeout=timeout) as cdp:
            return cdp.evaluate(expression)

    def detach_tab(self, tab: BrowserTab | None) -> None:
        """Detach a tab's CDP session so Chrome releases inspector memory immediately."""
        if tab is None or not tab.browser_ws_url:
            return
        key = (tab.browser_ws_url, tab.id)
        with self._lock:
            sid = self._sessions.pop(key, None)
            client = self._clients.get(tab.browser_ws_url)
            if sid and client is not None and client.is_connected:
                try:
                    client.call("Target.detachFromTarget", {"sessionId": sid})
                except Exception:
                    pass

    def close_all(self) -> None:
        with self._lock:
            for (ws_url, _tid), sid in list(self._sessions.items()):
                client = self._clients.get(ws_url)
                if client is not None and client.is_connected:
                    try:
                        client.call("Target.detachFromTarget", {"sessionId": sid})
                    except Exception:
                        pass
            for ws_url in list(self._clients.keys()):
                self._drop_client(ws_url)


_DEFAULT_SESSION_MANAGER = BrowserSessionManager()


def _fetch_port_tabs(port: int, timeout: float) -> tuple[int, list[dict[str, Any]]]:
    """Direct localhost HTTP fetch (bypasses Windows proxy lookup & slow urllib backoff)."""
    conn: http.client.HTTPConnection | None = None
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        conn.request("GET", "/json/list", headers={"Accept": "application/json", "Connection": "close"})
        resp = conn.getresponse()
        if resp.status != 200:
            return port, []
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
        return port, data if isinstance(data, list) else []
    except (OSError, TimeoutError, http.client.HTTPException, json.JSONDecodeError):
        return port, []
    finally:
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass


def list_tabs(
    ports: list[int] | None = None,
    include_internal: bool = False,
    timeout: float = 0.25,
    session_manager: BrowserSessionManager | None = None,
) -> list[BrowserTab]:
    """Discover tabs from existing Chrome 144+ DevToolsActivePort AND classic debug ports."""
    mgr = session_manager or _DEFAULT_SESSION_MANAGER
    tabs, _ = mgr.list_active_port_tabs(include_internal=include_internal)
    seen_ids: set[str] = {t.id for t in tabs}

    target_ports = ports or [9222, 9223]
    if len(target_ports) == 1:
        results = [_fetch_port_tabs(target_ports[0], timeout)]
    else:
        with ThreadPoolExecutor(max_workers=min(len(target_ports), 6)) as pool:
            results = list(pool.map(lambda p: _fetch_port_tabs(p, timeout), target_ports))

    for port, data in results:
        for item in data:
            ws_url = item.get("webSocketDebuggerUrl") or ""
            tab_id = str(item.get("id") or "")
            tab_type = str(item.get("type") or "unknown")
            tab_url = str(item.get("url") or "")
            title = str(item.get("title") or "(untitled)").strip() or "(untitled)"

            if not ws_url or not tab_id or tab_id in seen_ids:
                continue
            if not include_internal:
                if tab_type != "page":
                    continue
                if tab_url.startswith(("devtools://", "chrome-extension://", "http://127.0.0.1:9299", "http://localhost:9299")):
                    continue

            seen_ids.add(tab_id)
            tabs.append(
                BrowserTab(
                    id=tab_id,
                    title=title,
                    url=tab_url,
                    tab_type=tab_type,
                    ws_url=ws_url,
                    port=port,
                    browser_ws_url="",
                    browser_name=f"Port {port}",
                )
            )
    return tabs


_TEXT_WITH_EMOTES_HELPER = """
function extractTextWithEmotes(root) {
    if (!root) return '';
    const hasEmoteImg = root.querySelector && root.querySelector('img[alt]');
    if (!hasEmoteImg) return (root.innerText || '').trim();

    const SKIP = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE', 'HEAD']);
    const BLOCK = new Set(['P','DIV','SECTION','ARTICLE','LI','TR','BR','HR','H1','H2','H3','H4','H5','H6','PRE','BLOCKQUOTE']);
    const out = [];

    function walk(node) {
        if (!node) return;
        if (node.nodeType === 3) {
            const v = node.nodeValue;
            if (v) out.push(v);
            return;
        }
        if (node.nodeType !== 1) return;
        const tag = node.tagName;
        if (SKIP.has(tag)) return;
        if (tag === 'IMG') {
            const alt = (node.getAttribute('alt') || '').trim();
            if (alt) {
                const cls = (typeof node.className === 'string' ? node.className : '').toLowerCase();
                const src = (node.getAttribute('src') || '').toLowerCase();
                const isEmote = cls.includes('emote') || cls.includes('7tv') || cls.includes('seventv') ||
                    src.includes('7tv') || src.includes('betterttv') || src.includes('frankerfacez') ||
                    src.includes('jtvnw.net/emoticons') || (node.width > 0 && node.width <= 96);
                if (isEmote) out.push(' ' + alt + ' ');
            }
            return;
        }
        const isBlock = BLOCK.has(tag);
        if (isBlock && out.length && !String(out[out.length - 1]).endsWith('\\n')) out.push('\\n');
        for (let c = node.firstChild; c; c = c.nextSibling) walk(c);
        if (isBlock && out.length && !String(out[out.length - 1]).endsWith('\\n')) out.push('\\n');
    }
    walk(root);
    return out.join('').replace(/[ \\t]+\\n/g, '\\n').replace(/\\n{3,}/g, '\\n\\n').trim();
}
"""

_EXTRACTION_EXPRESSIONS: dict[str, str] = {
    "text": f"""(() => {{
        {_TEXT_WITH_EMOTES_HELPER}
        const title = document.title || '';
        const url = location.href || '';
        const body = extractTextWithEmotes(document.body || document.documentElement);
        return JSON.stringify({{ title, url, content: body }});
    }})()""",
    "main": """(() => {
        const title = document.title || '';
        const url = location.href || '';
        const root = document.querySelector('main, article, [role="main"], #content, .content') || document.body;
        const text = root ? root.innerText : '';
        return JSON.stringify({ title, url, content: text.trim() });
    })()""",
    "html": """(() => {
        const title = document.title || '';
        const url = location.href || '';
        const html = document.documentElement ? document.documentElement.outerHTML : '';
        return JSON.stringify({ title, url, content: html });
    })()""",
    "links": """(() => {
        const title = document.title || '';
        const url = location.href || '';
        const links = Array.from(document.querySelectorAll('a[href]'))
            .map(a => ({ text: (a.innerText || '').trim().replace(/\\s+/g, ' '), href: a.href }))
            .filter(x => x.href && !x.href.startsWith('javascript:'));
        const seen = new Set();
        const unique = [];
        for (const item of links) {
            const key = item.text + '|' + item.href;
            if (!seen.has(key)) { seen.add(key); unique.push(item); }
        }
        const body = unique.map(x => (x.text ? x.text + ' -> ' : '') + x.href).join('\\n');
        return JSON.stringify({ title, url, content: body });
    })()""",
}


def extract_from_client(cdp: SimpleCDPClient, tab: BrowserTab, mode: str = "text") -> dict[str, str]:
    """Extract text/HTML using an already-open SimpleCDPClient connection."""
    expr = _EXTRACTION_EXPRESSIONS.get(mode)
    if not expr:
        raise ValueError(f"Unsupported extraction mode '{mode}'. Choose from: {', '.join(_EXTRACTION_EXPRESSIONS)}")
    raw = cdp.evaluate(expr)
    parsed = json.loads(raw) if isinstance(raw, str) else {}
    return {
        "title": str(parsed.get("title") or tab.title),
        "url": str(parsed.get("url") or tab.url),
        "content": str(parsed.get("content") or ""),
    }


def extract_from_tab(
    tab: BrowserTab,
    mode: str = "text",
    timeout: float = 10.0,
    session_manager: BrowserSessionManager | None = None,
) -> dict[str, str]:
    """Attach to a live BrowserTab over CDP and extract text/HTML with 0 AI tokens."""
    expr = _EXTRACTION_EXPRESSIONS.get(mode)
    if not expr:
        raise ValueError(f"Unsupported extraction mode '{mode}'. Choose from: {', '.join(_EXTRACTION_EXPRESSIONS)}")
    mgr = session_manager or _DEFAULT_SESSION_MANAGER
    raw = mgr.evaluate_on_tab(tab, expr, timeout=timeout)
    parsed = json.loads(raw) if isinstance(raw, str) else {}
    return {
        "title": str(parsed.get("title") or tab.title),
        "url": str(parsed.get("url") or tab.url),
        "content": str(parsed.get("content") or ""),
    }


_REPLIES_JS = ("""((customSelector) => {
    __HELPER__
    const host = (location.hostname || '').toLowerCase();""").replace("__HELPER__", _TEXT_WITH_EMOTES_HELPER) + """
    let provider = 'generic';
    let selectors = [];

    if (customSelector && customSelector.trim()) {
        provider = 'custom';
        selectors = [customSelector.trim()];
    } else if (host.includes('gemini.google.com')) {
        provider = 'gemini';
        selectors = ['model-response message-content', 'model-response', '.response-content', '[data-response-id]'];
    } else if (host.includes('chatgpt.com') || host.includes('chat.openai.com')) {
        provider = 'chatgpt';
        selectors = [
            '[data-message-author-role="assistant"]',
            '[data-turn="assistant"]',
            'article[data-testid^="conversation-turn-"] .markdown',
            'article[data-testid^="conversation-turn-"]',
            '.markdown.prose'
        ];
    } else if (host.includes('claude.ai')) {
        provider = 'claude';
        selectors = ['.font-claude-response', '.font-claude-message', '[data-testid="chat-message-text"]'];
    } else {
        selectors = ['article', 'main > div', 'section', '[role="article"]', 'main'];
    }

    let nodes = [];
    let usedSelector = '';
    for (const sel of selectors) {
        try {
            const found = Array.from(document.querySelectorAll(sel))
                .filter(el => (el.innerText || '').trim().length > 0);
            if (found.length > 0) {
                nodes = found;
                usedSelector = sel;
                break;
            }
        } catch (e) {}
    }

    const filtered = nodes.filter(el => !nodes.some(other => other !== el && other.contains(el)));
    const items = filtered.map((el, i) => {
        const text = extractTextWithEmotes(el);
        const tag = el.tagName ? el.tagName.toLowerCase() : 'div';
        const cls = typeof el.className === 'string' ? el.className.trim().split(/\\s+/).slice(0, 2).join('.') : '';
        return {
            index: i,
            label: (provider === 'custom' ? 'Div' : 'Reply') + ' #' + (i + 1),
            tag: cls ? (tag + '.' + cls) : tag,
            chars: text.length,
            preview: text.slice(0, 140).replace(/\\s+/g, ' '),
            text: text,
        };
    });

    return JSON.stringify({
        title: document.title || '',
        url: location.href || '',
        provider,
        selector: usedSelector,
        total_items: items.length,
        items,
    });
})"""


def cap_text_safely(text: str, max_chars: int = 12000, from_end: bool = True) -> tuple[str, bool, int]:
    """Enforce a strict character cap so we never dump excessive tokens."""
    original_len = len(text)
    if max_chars <= 0 or original_len <= max_chars:
        return text, False, original_len
    if from_end:
        return text[-max_chars:].lstrip(), True, original_len
    return text[:max_chars].rstrip(), True, original_len


def list_replies_from_tab(
    tab: BrowserTab,
    custom_selector: str = "",
    timeout: float = 10.0,
    session_manager: BrowserSessionManager | None = None,
) -> dict[str, Any]:
    """Detect AI reply blocks (Gemini/ChatGPT/Claude) or custom CSS selector divs."""
    expr = f"({_REPLIES_JS})({json.dumps(custom_selector or '')})"
    mgr = session_manager or _DEFAULT_SESSION_MANAGER
    raw = mgr.evaluate_on_tab(tab, expr, timeout=timeout)
    parsed = json.loads(raw) if isinstance(raw, str) else {}
    return {
        "title": str(parsed.get("title") or tab.title),
        "url": str(parsed.get("url") or tab.url),
        "provider": str(parsed.get("provider") or "generic"),
        "selector": str(parsed.get("selector") or ""),
        "total_items": int(parsed.get("total_items") or 0),
        "items": list(parsed.get("items") or []),
    }


def read_scoped_from_tab(
    tab: BrowserTab,
    scope: str = "latest",
    div_index: int | None = None,
    custom_selector: str = "",
    max_chars: int = 12000,
    timeout: float = 10.0,
    session_manager: BrowserSessionManager | None = None,
) -> dict[str, Any]:
    """Read strictly scoped content from a live tab with hard token-saving caps."""
    mgr = session_manager or _DEFAULT_SESSION_MANAGER
    if scope == "all":
        res = extract_from_tab(tab, mode="text", timeout=timeout, session_manager=mgr)
        capped, truncated, orig_len = cap_text_safely(res["content"], max_chars=max_chars, from_end=True)
        return {
            "title": res["title"],
            "url": res["url"],
            "provider": "page",
            "scope": "all",
            "selector": "document.body",
            "total_items": 1,
            "selected_index": 0,
            "content": capped,
            "original_chars": orig_len,
            "returned_chars": len(capped),
            "truncated": truncated,
            "notice": "I didn't read all, to avoid excessive token usage." if truncated else "",
        }

    detected = list_replies_from_tab(tab, custom_selector=custom_selector, timeout=timeout, session_manager=mgr)
    items = detected["items"]
    if not items:
        res = extract_from_tab(tab, mode="text", timeout=timeout, session_manager=mgr)
        capped, truncated, orig_len = cap_text_safely(res["content"], max_chars=max_chars, from_end=True)
        return {
            "title": res["title"],
            "url": res["url"],
            "provider": detected["provider"],
            "scope": "fallback_tail",
            "selector": detected["selector"] or "document.body",
            "total_items": 0,
            "selected_index": -1,
            "content": capped,
            "original_chars": orig_len,
            "returned_chars": len(capped),
            "truncated": truncated,
            "notice": "I didn't read all, to avoid excessive token usage." if truncated else "",
        }

    if scope == "div" and div_index is not None:
        idx = div_index if div_index >= 0 else len(items) + div_index
        idx = max(0, min(idx, len(items) - 1))
    else:
        idx = len(items) - 1

    chosen = items[idx]
    raw_text = str(chosen.get("text") or "")
    capped, truncated, orig_len = cap_text_safely(raw_text, max_chars=max_chars, from_end=True)
    return {
        "title": detected["title"],
        "url": detected["url"],
        "provider": detected["provider"],
        "scope": scope,
        "selector": detected["selector"],
        "total_items": len(items),
        "selected_index": idx,
        "selected_label": str(chosen.get("label") or f"Reply #{idx + 1}"),
        "content": capped,
        "original_chars": orig_len,
        "returned_chars": len(capped),
        "truncated": truncated,
        "skipped_earlier_items": len(items) > 1,
        "notice": "I didn't read all, to avoid excessive token usage." if truncated else "",
    }
