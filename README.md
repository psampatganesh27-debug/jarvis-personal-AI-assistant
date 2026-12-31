# Jarvis Personal Assistant (v1.0)

Local-first Windows system-tray voice assistant built with Python. Handles fast local commands (time, timers, app/PWA launches) with zero API calls, falls back to Gemini (`gemini-3.5-flash-lite`) for open-ended queries, and enforces a visual Tier 3 confirmation gate before mutating files.

## Core Architecture

- `tray.py` — System-tray controller (`pystray` + `Pillow`), global hotkey listener (`Ctrl+Alt+J`), state management (`Idle`, `Listening`, `Speaking`, `Sleeping`), background timer watcher, and interruptible speech playback.
- `router.py` — Intent routing between zero-API local commands (`time`, `timer_add`, `launch_app`, Tier 3 `notes/` appends) and cloud Gemini fallback.
- `ui_confirm.py` — Always-on-top Tkinter confirmation popup with a 25-second auto-cancel timer for Tier 3 actions.
- `logger.py` — Rotating structured JSON logs written to `logs/jarvis.log`.
- `apps.json` — Local executable and PWA path allowlist.
- `voice.py` / `listen.py` — Speech-to-text (`faster-whisper` on CPU, lazy-loaded on first voice turn) and text-to-speech (`edge-tts`).

## Setup (Windows)

1. **Virtual environment**
   cd C:\JarvisWorkspace\project
   C:\JarvisWorkspace\.venv\Scripts\Activate.ps1

2. **Install dependencies**
   pip install -r requirements.txt
   pip install pystray Pillow keyboard
   Install pycaw and comtypes for exact Windows volume percentage control in router.py

3. **Environment variables (never commit)**
   GEMINI_API_KEY=your_api_key_here
   GEMINI_MODEL=gemini-3.5-flash-lite
   WHISPER_MODEL=base

4. **Verify app paths**
   Check that every executable path in apps.json exists on disk.

## Usage & Controls

1. **Start the assistant from inside the project directory:**
   python tray.py

- Push-to-Talk: Press Ctrl+Alt+J or right-click the tray icon -> Push-to-Talk / Voice Turn.
- Ascending two-tone chime = listening started.
- Descending two-tone chime = recording stopped.
- Stop Speaking: Right-click the tray icon -> Stop Speaking to cut off active playback immediately.
- Sleep / Wake: Toggle via the tray menu.
- Logs: Right-click -> Open Logs (or tail in PowerShell: Get-Content .\logs\jarvis.log -Wait -Tail 15).
- Exit: Right-click -> Exit for clean teardown of hotkey listeners, timer watcher, and tray icon.

## Known v1.0 Quirks & v2 Backlog

- First voice turn delay: Whisper base lazy-loads on the first voice turn (~1–2s once cached; slower on first download) to keep tray startup instant.
- Spoken "exit": Saying "exit" currently falls through to Gemini; use the tray menu Exit for clean shutdown until it is added as a local intent.
- Planned v2 polish: Faster edge-tts pacing and chunk prefetching, shorter spoken timer confirmations (omitting random IDs), and phonetic aliases for tricky app names.

## Version History

v1.0 — Locked baseline with tray controller, local/cloud routing, Tier 3 Tkinter confirmation, rotating JSON logs, lazy-loaded STT, and immediate speech interruption.
