---
name: browseread
description: Read the latest AI reply or selected div from the live browser tab attached in Web AI to Agy standby bridge (`/browseread`) with strict token-saving caps and zero disk writes. Activate whenever the user starts a message with `/browseread` or asks to read the latest reply / div from their attached Chrome tab.
---

# `/browseread` — Zero-Browsing-Token Browser Bridge Skill

Use this skill when the user invokes `/browseread <instruction>` (for example: `/browseread summarize the latest reply` or `/browseread apply the concept...`).

## Mandatory Token-Safety Rules

1. **NEVER read the entire browser tab by default.**
   - Always default to reading **only the latest AI reply** (or the specific reply/div the user selected in the BrowseRead standby window).
2. **Only use `--scope all` if the user explicitly asks to read all text.**
   - Even then, keep a hard cap (`--max-chars 16000`) from the bottom/latest downward.
3. **Mandatory Truncation Notice:**
   - Whenever `TRUNCATED: true` appears in the CLI output, you **MUST** tell the user:
     > I didn't read all, to avoid excessive token usage.
4. **Zero disk writes:** Do not save extracted browser text to temporary `.txt` files unless explicitly requested.

## Execution Protocol

Run **one** command against the running BrowseRead standby bridge (`http://127.0.0.1:9299`):

- **Default (latest reply or user-selected div):**
  ```powershell
  python "%USERPROFILE%\.gemini\config\skills\browseread\browseread_cli.py" --max-chars 12000
  ```
- **Specific reply/div index (e.g., 2nd from last = `-2`):**
  ```powershell
  python "%USERPROFILE%\.gemini\config\skills\browseread\browseread_cli.py" --div -2 --max-chars 12000
  ```
- **Explicit full-page request (still strictly capped from the end):**
  ```powershell
  python "%USERPROFILE%\.gemini\config\skills\browseread\browseread_cli.py" --scope all --max-chars 16000
  ```

If the bridge is unreachable (`BRIDGE_UNREACHABLE` / `BRIDGE_ERROR`), tell the user to open `Launch-BrowseRead.bat` and click **Select Tab** to attach, then stop.
