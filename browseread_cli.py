"""Fast CLI client for Antigravity `/browseread` to pull strictly scoped text from Browser Reader.

Zero disk writes, zero browsing tokens: reads ONLY the latest AI reply (or user-selected div)
from the running standby Browser Reader bridge (`http://127.0.0.1:9299`) with a hard token cap.
"""

from __future__ import annotations

import argparse
import http.client
import json
import sys
import urllib.parse


def _http_get_json(base_url: str, path: str, timeout: float) -> tuple[int, dict]:
    parsed = urllib.parse.urlparse(base_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 9299
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request("GET", path, headers={"Accept": "application/json", "Connection": "close"})
        resp = conn.getresponse()
        body = resp.read().decode("utf-8", errors="replace")
        try:
            data = json.loads(body)
        except json.JSONDecodeError:
            data = {"ok": False, "error": body}
        return resp.status, data if isinstance(data, dict) else {"ok": False, "error": body}
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Query the Browser Reader standby bridge for /browseread.")
    parser.add_argument("--bridge", default="http://127.0.0.1:9299", help="Bridge base URL")
    parser.add_argument("--scope", choices=["latest", "div", "all"], default="", help="Override scope (default: bridge setting / latest)")
    parser.add_argument("--div", type=int, default=None, help="Specific reply/div index (0-based, or -1 for latest)")
    parser.add_argument("--selector", default="", help="Optional custom CSS selector")
    parser.add_argument("--max-chars", type=int, default=12000, help="Hard character cap (default 12000, max 20000)")
    parser.add_argument("--status", action="store_true", help="Only print current connected tab status")
    args = parser.parse_args()

    base = args.bridge.rstrip("/")
    try:
        if args.status:
            status, data = _http_get_json(base, "/api/status", timeout=2.0)
            if status >= 400 or not data.get("ok"):
                print(f"BRIDGE_ERROR: {data.get('error', f'HTTP {status}')}", file=sys.stderr)
                return 1
            attached = data.get("attached")
            if not attached:
                print("CONNECTED_TO='' (Standby — no tab attached)")
                return 1
            print(f"CONNECTED_TO='{attached.get('title')}' ({attached.get('url')})")
            print(f"SCOPE={data.get('scope')} MAX_CHARS={data.get('max_chars')}")
            return 0

        params: dict[str, str] = {"max_chars": str(max(500, min(args.max_chars, 20000)))}
        if args.scope:
            params["scope"] = args.scope
        if args.div is not None:
            params["scope"] = "div"
            params["div"] = str(args.div)
        if args.selector:
            params["selector"] = args.selector

        status, data = _http_get_json(base, f"/api/read?{urllib.parse.urlencode(params)}", timeout=12.0)
        if status >= 400:
            print(f"BRIDGE_ERROR: {data.get('error', f'HTTP {status}')}", file=sys.stderr)
            return 1
    except Exception as exc:
        print(
            f"BRIDGE_UNREACHABLE: Could not connect to Browser Reader standby bridge at {base} ({exc}). "
            "Open Launch-Browser-Reader.bat and attach to a Chrome tab first.",
            file=sys.stderr,
        )
        return 1

    if not data.get("ok"):
        print(f"BRIDGE_ERROR: {data.get('error', 'Unknown error')}", file=sys.stderr)
        return 1

    truncated = bool(data.get("truncated"))
    print(f"CONNECTED_TO: {data.get('title', '')}")
    print(f"PROVIDER: {data.get('provider', 'generic')} | SCOPE: {data.get('scope')} | SELECTED: {data.get('selected_label', 'N/A')}")
    print(f"CHARS: {data.get('returned_chars', 0)}/{data.get('original_chars', 0)} | TRUNCATED: {str(truncated).lower()}")
    if truncated:
        print("NOTICE: I didn't read all, to avoid excessive token usage.")
    print("--- CONTENT ---")
    print(data.get("content", ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
