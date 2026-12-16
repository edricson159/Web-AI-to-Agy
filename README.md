# Web AI to Agy

A lightweight, zero-dependency, Cheat Engine-style standby bridge that attaches to your **existing Chrome / Edge / Brave tab** and feeds **only the latest AI reply or selected div** straight to Antigravity (`agy`) via `/browseread` — with **0 pip installs**, **0 disk writes**, and **0 browsing tokens**.

> **Designed for free-tier users:** Let your browser AI webchat (Gemini, ChatGPT, Claude, etc.) do the heavy thinking and brainstorming, while `agy` simply pulls the final reply/notes/Markdown straight into your workspace without burning extra tokens.

## Features

- **Attach to Existing Chrome Tabs (No Separate Browser Needed):** Auto-discovers Chrome 144+ `DevToolsActivePort` (`chrome://inspect/#remote-debugging`) and maintains one persistent CDP WebSocket session so Chrome only asks **Allow** once.
- **Cheat Engine-Style Tab Picker:** Click **Select Tab** to search, filter, and double-click any open tab in real time (polling stops automatically when the modal closes).
- **Per-Reply Detection (Gemini, ChatGPT, Claude, & Generic Sites):** Defaults to **Latest Reply Only**, or pick a specific reply/div, or enter a custom CSS selector.
- **7TV / Twitch / BTTV / FFZ Emote Support:** Reads emote `alt` text inline instead of dropping `<img>` emotes.
- **Strict Token-Safety Caps:** Hard character limits (`Short ~1k`, `Normal ~3k`, `Long ~5k` tokens) with an explicit `"I didn't read all, to avoid excessive token usage."` notice whenever truncated.
- **Modern Standby UI:** Light & Dark mode, IDE-style draggable pane resizer, **Auto-Scroll ↓**, configurable **Auto-Refresh** (`Never`, `Realtime 1s`, `5s`, `10s`, `15s`, `30s`, `60s`), and **auto-exit** when you close the window.
- **Low Chrome RAM:** Never enables heavy DevTools domains (Network/Console/Performance/Screencast) and automatically calls `Target.detachFromTarget` when switching tabs or detaching.

## Quick Start (Windows, Python 3.10+)

1. Clone or download this repo.
2. *(Optional, for Antigravity `/browseread`)* Run `install-skill.bat` once to install the global `/browseread` skill.
3. In your **existing Chrome** (v144+), open `chrome://inspect/#remote-debugging` and turn ON **Allow remote debugging for this browser instance**.
4. Double-click `Launch-BrowseRead.bat`.
5. Click **Select Tab** → click **Allow** once in Chrome → double-click your tab.
6. Leave BrowseRead on standby and run `/browseread <your instruction>` in Antigravity.

## License

MIT — see [LICENSE](LICENSE).
