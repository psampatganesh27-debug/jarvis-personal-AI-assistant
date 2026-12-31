# Jarvis

Local-first Windows system-tray voice assistant written in Python. Handles common desktop commands locally with zero API calls, enforces an allowlist-based safety policy before launching apps or running actions, and falls back to Gemini (`gemini-3.5-flash-lite` by default) for open-ended queries and clipboard explanation.

## 1. Overview & Architecture

Jarvis runs as a single-instance Windows system-tray application (`project/tray.py`) using a named Win32 mutex (`Local\JarvisTrayControllerMutex`).

### Core Modules (`project/`)

- **`tray.py`** — System-tray controller (`pystray` + `Pillow`), global hotkey manager (`keyboard` with `pynput` fallback), Win32 status capsule overlay, barge-in handling, background Whisper/Piper warmup, conversation memory, single-instance guard, crash/fault hooks, and Gemini fallback calls.
- **`router.py`** — Intent router that normalizes transcripts (strips filler prefixes, fixes common STT mishearings) and dispatches local fast-path commands (scenes, apps/PWAs/folders/UWP, YouTube PWA search, web search, volume/media controls, clipboard read/copy/explain, screenshots, exact-match power actions, time/date, system status) or returns a `cloud_gemini` route.
- **`policy.py`** — Security policy and allowlist validator (`ActionTier.TIER_1_AUTO` and `ActionTier.BLOCKED`). Loads `project/apps.json` merged over minimal defaults, blocks shell/system/registry utilities, validates Chrome `app_id` and `args`, and fails closed for non-allowlisted targets.
- **`tools.py`** — Read-only `system_status()` tool exposed to Gemini (local clock, OS, Python version, free disk space, and whether `GEMINI_API_KEY` is set).
- **`voice.py`** — Speech synthesis module using local **Piper** (`piper-tts` + cached ONNX model) by default for both local and Gemini replies, with automatic fallback to **Edge TTS** (`edge-tts`) when Piper is unavailable, or explicit `edge`/`off` mode via environment variables. Supports optional laptop-speaker routing via `sounddevice.OutputStream` (`JARVIS_TTS_LAPTOP_SPEAKER` / `JARVIS_TTS_OUTPUT_DEVICE`) with automatic fallback to WinMM MCI (and PowerShell `MediaPlayer` fallback for MP3).
- **`wakeword.py`** — Optional local hands-free `"Hey Jarvis"` detector using `openwakeword` (`inference_framework="onnx"`), dedicated daemon thread capturing 16 kHz mono int16 PCM in ~80 ms frames, non-WDM-KS input device pinning, cooldown debounce, `pause()`/`resume()` mic release, throttled near-miss score logging, and stream stall detection.
- **`logger.py`** — Structured rotating UTF-8 JSONL logger (`project/logs/jarvis.log`, 2 MB max × 3 backups) with secret redaction for API keys, tokens, JWTs, AWS keys, credentialed URLs, and secret environment variable values.

### Request Pipeline

```text
Global Hotkey (Ctrl+Alt+J) or Tray Menu
  -> Chime + Listening overlay (barges in immediately if TTS is playing)
  -> Audio capture (sounddevice) + trailing-silence / no-speech detection
  -> Local STT (faster-whisper on CPU, int8)
  -> Transcript normalization + router.CommandRouter
       ├── Blocked by policy.py      -> Spoken/logged refusal
       ├── Local fast-path intent    -> Execute locally (zero Gemini API call)
       └── cloud_gemini / explain    -> Gemini API (with bounded turn memory)
  -> TTS playback (voice.py: Piper default, Edge TTS fallback)
  -> Status capsule overlay updates (Listening / Thinking / Speaking / Action / Badge)
```

---

## 2. Features & Utility

- **Global Hotkey & Barge-In**: Press `Ctrl+Alt+J` (configurable via `JARVIS_HOTKEY`) to start a voice turn or trigger **Push-to-Talk / Voice Turn** from the tray menu. Pressing the hotkey while Jarvis is speaking immediately cancels active TTS, debounces accidental double-presses (350 ms), waits for playback teardown, and starts listening.
- **Status Capsule Overlay**: Lightweight Win32 floating pill overlay showing live states, transient action confirmations, and temporary badges such as `FALLBACK` or `RESTARTED`. Positioned via `JARVIS_PILL_POS` (`top_center`, `bottom_right`, or `bottom_left`).
- **Local Whisper STT & Piper TTS**:
  - **STT**: `faster-whisper` runs locally on CPU (`compute_type="int8"`), warmed up in a background thread on startup. Default model is `base` (`WHISPER_MODEL`). Includes a low-confidence / clipped-noise filter before hitting Gemini.
  - **TTS**: Piper (`en_US-hfc_male-medium.onnx` by default) is warmed up in the background and used first for both local and Gemini replies. If Piper fails or the model is missing, `voice.py` automatically falls back to `edge-tts` (and vice versa if `edge` is explicitly selected via env var and fails offline/times out).
- **Workspace Scenes**: Configured in `project/scenes.json` (hot-reloaded safely; malformed edits preserve the last known good config). Ships with six starter scenes: `study`, `project`, `music`, `sports`, `gaming`, and `movie`. Each scene can launch allowlisted apps, PWAs, folders, or UWP targets while skipping apps that are already running.
- **App, PWA, Folder & UWP Launches**: Driven by `project/apps.json`, supporting:
  - Plain executable path strings
  - Existing directory path strings or `{ "type": "folder", "path": "..." }` dicts
  - UWP targets (`shell:AppsFolder\...` strings or `{ "type": "uwp", "uri": "..." }` dicts)
  - Structured Chrome PWA dicts (`exe`, `profile`, `app_id`, optional `args`, optional `lnk`)
- **JioHotstar Aliases**: Common STT variants (`hotstar`, `hot star`, `jiohotstar`, `jio hotstar`, `geo hotstar`, `gio hotstar`, `heart star`, `hard start`, `heart style`, `jio star`, `geo star`) resolve to JioHotstar and map to the `"hot star"` or `"jiohotstar"` allowlist entry.
- **YouTube PWA Search**: `"search youtube for <query>"` launches the configured Chrome YouTube PWA directly with the encoded search URL (`shell=False`). If the `youtube` PWA entry is missing, malformed, or fails to launch, Jarvis logs a `youtube_pwa_fallback` warning and falls back to standard Chrome.
- **Media & Volume Controls**:
  - Media keys: play/pause/stop music or video, next/skip track, previous track (with optional `on spotify` / `on youtube` suffix note).
  - Volume: set exact percentage, turn up/down, mute/unmute. Uses `pycaw` + `comtypes` for exact Windows endpoint control when installed, with Win32 `keybd_event` fallback.
- **Clipboard Read, Copy & Explain**:
  - Read or copy text directly via Win32 clipboard APIs (`ctypes`).
  - `"explain this to me"` / `"explain my clipboard"` checks for empty text and sensitive secrets first, truncates to 250 words / 1500 characters, and sends a read-only spoken-friendly prompt to Gemini.
- **Local Screenshots**: `"take a screenshot"` / `"capture screen"` grabs the primary monitor only using `PIL.ImageGrab` in a background worker and saves `jarvis_YYYYMMDD_HHMMSS.png` to the Windows Screenshots Known Folder (falling back to `~/Pictures/Screenshots`), with numeric suffix collision handling.
- **Exact-Match Power Commands**: Only exact normalized phrases trigger **Shutdown** (`shutdown`, `shut down`, `shut down pc`, `shut down laptop`, `shut down the laptop`) or **Restart** (`restart`, `restart pc`, `restart laptop`, `restart the laptop`, `reboot`)—never substring matches. Before running `shutdown.exe`, Jarvis speaks confirmation, stops TTS, closes visible user windows cleanly via `WM_CLOSE`, and waits briefly. **Note:** Lock and Sleep Windows power commands were removed.
- **Local Utilities**: Current time/date, web search, and `system_status`.

### Tray Menu

Right-click the Jarvis tray icon to access:
- Current status header (disabled label)
- Standby / wake toggle (pauses or resumes tray state)
- **Push-to-Talk / Voice Turn** (default action)
- **Wake Word: On / Off** (live toggle for optional hands-free `"Hey Jarvis"` detection)
- **Stop Speaking**
- **Reset Memory**
- **Open Logs**
- **Restart Jarvis**
- **Exit** (writes `project/logs/.manual_exit` so the watchdog stops cleanly)

---

## Wake Word & Audio Isolation

Jarvis supports optional, local hands-free **`"Hey Jarvis"`** activation without replacing or delaying the **`Ctrl+Alt+J`** hotkey fallback.

- **Optional ONNX wake-word detection**: Powered by `openwakeword` with `inference_framework="onnx"` (using the existing `onnxruntime` dependency—no `tflite-runtime` needed on Windows). Disabled by default (`JARVIS_WAKE_WORD=false`) and toggleable live via **Wake Word: On / Off** in the tray menu. If `openwakeword` or its model files are missing, Jarvis logs `wake_word_unavailable` and continues working normally via `Ctrl+Alt+J`.
- **Activation flow**: When `"Hey Jarvis"` triggers while `IDLE`, Jarvis pauses and releases the wake-word mic stream, speaks a short pre-cached and silence-trimmed acknowledgment (`JARVIS_WAKE_WORD_REPLY`, default `Yes?`) via Piper, skips the redundant start chime, and opens Whisper STT capture (passing in-memory `float32` PCM and `JARVIS_WHISPER_LANG`). The wake-word stream automatically resumes only after returning to `IDLE`. Manual `Ctrl+Alt+J` presses keep the start chime and have zero acknowledgment delay.
- **Non-WDM-KS input pinning**: Both wake-word capture and Whisper voice-turn recording share `JARVIS_WAKE_WORD_DEVICE`. Device resolution skips all `WDM-KS` devices (avoiding Windows blocking errors such as `PaErrorCode -9999`) and prefers `MME` > `DirectSound` > `WASAPI`. Pinning to the laptop's built-in microphone also prevents Bluetooth earbuds from switching into low-quality HFP hands-free mode. If the pinned STT device fails to open, Jarvis logs `stt_input_fallback` and falls back to the default mic.
- **Laptop-speaker output isolation**: Setting `JARVIS_TTS_LAPTOP_SPEAKER=1` (or specifying `JARVIS_TTS_OUTPUT_DEVICE`) routes acknowledgments (`"Yes?"`), chimes, and Piper TTS playback directly to the internal non-WDM-KS laptop speaker via `sounddevice.OutputStream`, keeping Bluetooth media (A2DP) untouched on earbuds or room speakers. If selection or playback fails, Jarvis logs `tts_output_fallback` and falls back to the default WinMM MCI playback path.
- **Verify device indices on your machine**: Hardware indices (for example, MME device `2` for a Realtek microphone or device `5` for Realtek speakers) are **machine-specific** and can change across machines or driver updates. Check your actual indices before pinning:
  ```powershell
  .\.venv\Scripts\python.exe -c "import sounddevice as sd; apis=sd.query_hostapis(); [print(i, apis[d['hostapi']]['name'], d['max_input_channels'], d['max_output_channels'], d['name']) for i, d in enumerate(sd.query_devices())]"
  ```

### Wake-Word & Audio Routing Variables (`project/.env.example`)

| Variable | Default / Example | Purpose |
| --- | --- | --- |
| `JARVIS_WAKE_WORD` | `false` | Enable hands-free `"Hey Jarvis"` wake-word detection on startup |
| `JARVIS_WAKE_WORD_DEVICE` | *(blank in `.env.example`; falls back to index `2` if unset)* | Non-WDM-KS input device index or name substring shared by wake word and Whisper STT |
| `JARVIS_WAKE_WORD_THRESHOLD` | `0.5` | Detection score threshold (`(0, 1]`) |
| `JARVIS_WAKE_WORD_REPLY` | `Yes?` | Short spoken acknowledgment played via cached Piper WAV before listening |
| `JARVIS_WAKE_WORD_ACK_LEAD_MS` | `100` | Leading silence margin (ms) kept when trimming the acknowledgment WAV |
| `JARVIS_WAKE_WORD_NEAR_MISS_MIN` | `0.25` | Lower bound of the throttled near-miss score logging band |
| `JARVIS_WAKE_WORD_STALL_SEC` | `4.0` | Seconds without audio frames before logging a stall and requesting stream reopen |
| `JARVIS_TTS_LAPTOP_SPEAKER` | *(commented/unset; `1` to enable)* | Set to `1` to route ack/TTS/chimes to the internal Realtek laptop speaker |
| `JARVIS_TTS_OUTPUT_DEVICE` | *(blank/commented)* | Explicit non-WDM-KS output device index or name substring override |

Example snippet for `project/.env` (no spaces around `=`):

```dotenv
JARVIS_WAKE_WORD=false
JARVIS_WAKE_WORD_DEVICE=
JARVIS_WAKE_WORD_THRESHOLD=0.5
JARVIS_WAKE_WORD_REPLY=Yes?
JARVIS_WAKE_WORD_ACK_LEAD_MS=100
JARVIS_WAKE_WORD_NEAR_MISS_MIN=0.25
JARVIS_WAKE_WORD_STALL_SEC=4.0
# JARVIS_TTS_LAPTOP_SPEAKER=1
# JARVIS_TTS_OUTPUT_DEVICE=
```

### Troubleshooting & Tuning

- **Why a full Exit & relaunch is required after editing `.env`**: Clicking **Restart Jarvis** in the tray menu calls `subprocess.Popen(..., env=dict(os.environ))` (or lets the watchdog respawn with the inherited environment), and `load_dotenv()` defaults to `override=False`. As a result, edited values in `project/.env` are ignored on a tray restart—choose **Exit** and launch Jarvis fresh to load `.env` changes.
- **Tuning `JARVIS_WAKE_WORD_THRESHOLD`**: Adjust in **`0.05` steps** based on `wake_word_near_miss` scores in `project/logs/jarvis.log`. Try lowering toward `0.35`–`0.45` for quieter or farther-field speech, or raising above `0.5` (e.g., `0.55`–`0.65`) if room/media audio causes false triggers.
- **Diagnosing missed wakes or audio drops**: Inspect `project/logs/jarvis.log` for:
  - `wake_word_near_miss` — throttled peak scores inside `[JARVIS_WAKE_WORD_NEAR_MISS_MIN, threshold)` (confirms the mic is live and helps pick a threshold).
  - `wake_word_stream_stall` — no frames received for longer than `JARVIS_WAKE_WORD_STALL_SEC` (flags `auto_recovery=reopen_requested`).
  - `wake_word_stream_status` / `wake_word_stream_error` / `wake_word_predict_error` — rate-limited audio overflow, PortAudio, or ONNX inference errors.
  - `wake_word_activation_timing` & `wake_word_ack_done` — `pause_stream_ms`, `ack_ms`, `cache_hit`, and `total_activation_ms`.
  - `stt_input_fallback` / `tts_output_fallback` — confirms whether a pinned device failed and fell back to the Windows default.

---

## 3. Setup & Installation

### Prerequisites

- **OS**: Windows (uses Win32 APIs for tray, overlay, clipboard, audio, screenshots, UWP/folder launches, and Scheduled Tasks)
- **Python**: Python 3.14 (project virtual environment tested with `Python 3.14.5`)
- **Virtual environment**: Expected at `C:\JarvisWorkspace\.venv` (the PowerShell scripts in `project/scripts/` resolve `.venv\Scripts\pythonw.exe` / `python.exe` relative to the workspace root)

### 1. Create the virtual environment & install dependencies

```powershell
cd C:\JarvisWorkspace
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r project\requirements.txt
```

`project/requirements.txt` includes:
- **Core**: `python-dotenv`, `google-genai`, `edge-tts`, `sounddevice`, `numpy`, `faster-whisper`, `av<19`, `pystray`, `Pillow`, `keyboard`, `piper-tts`
- **Optional (included in the file)**: `pynput` (fallback global hotkey listener if `keyboard` is unavailable), `pycaw` and `comtypes` (exact Windows master volume control)

### 2. Configure `project/.env`

Create `project/.env` (gitignored; never commit):

```dotenv
GEMINI_API_KEY=your_gemini_api_key_here
GEMINI_MODEL=gemini-3.5-flash-lite
WHISPER_MODEL=base
JARVIS_HOTKEY=ctrl+alt+j
```

Optional environment variables supported by the codebase:

| Variable | Default | Purpose |
| --- | --- | --- |
| `GEMINI_API_KEY` | *(required for Gemini)* | API key for Gemini cloud fallback and clipboard explain |
| `GEMINI_MODEL` | `gemini-3.5-flash-lite` | Gemini model name |
| `WHISPER_MODEL` | `base` | `faster-whisper` model size/name |
| `JARVIS_WHISPER_BEAM_SIZE` | `2` | Beam size for Whisper decoding |
| `JARVIS_WHISPER_LANG` | `en` | Whisper language code (`auto` or empty string for auto-detection) |
| `JARVIS_WAKE_WORD` | `false` | Enable local hands-free `"Hey Jarvis"` wake-word detection on startup |
| `JARVIS_WAKE_WORD_DEVICE` | `2` | Pinned mic index or name substring for wake word & STT (skips WDM-KS) |
| `JARVIS_TTS_LAPTOP_SPEAKER` | *(unset)* | Set to `1` to route ack/TTS/chimes to internal Realtek laptop speaker |
| `JARVIS_TTS_OUTPUT_DEVICE` | *(unset)* | Explicit output device index or name substring for ack/TTS/chimes |
| `JARVIS_WAKE_WORD_THRESHOLD` | `0.5` | Wake-word detection score threshold (`(0, 1]`) |
| `JARVIS_WAKE_WORD_REPLY` | `Yes?` | Short spoken acknowledgment via cached Piper WAV before listening |
| `JARVIS_WAKE_WORD_ACK_LEAD_MS` | `100` | Leading silence margin (ms) kept when trimming the wake-word ack WAV |
| `JARVIS_WAKE_WORD_NEAR_MISS_MIN` | `0.25` | Lower bound of the throttled near-miss score logging band |
| `JARVIS_WAKE_WORD_STALL_SEC` | `4.0` | Seconds without audio frames before logging a stall and requesting reopen |
| `JARVIS_TRAILING_SILENCE_SEC` | `1.05` | Trailing silence threshold to stop recording |
| `JARVIS_NO_SPEECH_TIMEOUT_SEC` | `2.2` | Max wait before aborting a silent capture |
| `JARVIS_HOTKEY` | `ctrl+alt+j` | Global push-to-talk / barge-in hotkey |
| `JARVIS_TTS_ENGINE` | `piper` | Default TTS engine (`piper`, `edge`, or `off`) |
| `JARVIS_TTS_LOCAL_ENGINE` | *(uses `JARVIS_TTS_ENGINE`)* | Override TTS engine for local replies |
| `JARVIS_GEMINI_TTS_ENGINE` | *(uses `JARVIS_TTS_ENGINE`)* | Override TTS engine for Gemini replies |
| `JARVIS_PIPER_MODEL_PATH` | `models/piper/en_US-hfc_male-medium.onnx` | Path to local Piper ONNX model (relative to `project/` if not absolute) |
| `JARVIS_VOICE` | `en-GB-RyanNeural` | Edge TTS voice used when Edge is active/fallback |
| `JARVIS_EDGE_TTS_TIMEOUT_SEC` | `6.0` | Per-chunk Edge TTS timeout |
| `JARVIS_EDGE_TTS_CONNECT_TIMEOUT_SEC` | `4` | Edge TTS connect timeout (seconds) |
| `JARVIS_EDGE_TTS_RECEIVE_TIMEOUT_SEC` | `6` | Edge TTS receive timeout (seconds) |
| `JARVIS_EDGE_TTS_MAX_RETRIES` | `1` | Edge TTS max retries |
| `JARVIS_EDGE_TTS_RETRY_DELAY_SEC` | `0.3` | Edge TTS retry delay (seconds) |
| `JARVIS_MEMORY_TURNS` | `14` | Retained conversation turns (clamped `1`–`20`) |
| `JARVIS_PILL_POS` | `top_center` | Overlay position (`top_center`, `bottom_right`, `bottom_left`) |
| `JARVIS_PILL_SHOW_SPEAKING` | `true` | Show pill while speaking |
| `JARVIS_PILL_DONE_MS` | `700` | Transient action pill duration (ms, `0`–`5000`) |
| `JARVIS_TOAST_ON_SPEAK` | `false` | Show tray toast notifications when speaking |
| `JARVIS_CHIMES` | `true` | Play listen start/stop audio chimes |

### 3. Configure `project/apps.json` & review `project/scenes.json`

```powershell
Copy-Item project\apps.example.json project\apps.json
```

Edit `project/apps.json` with your own local executable, folder, UWP, and Chrome PWA entries (replacing `C:\Users\YourName\...` placeholders). Review `project/scenes.json` to make sure every app name listed in your scenes exists in `project/apps.json`.

### 4. Download the local Piper voice model

Place the ONNX voice model and its companion JSON config under `project/models/piper/`:

- `project/models/piper/en_US-hfc_male-medium.onnx`
- `project/models/piper/en_US-hfc_male-medium.onnx.json`

(Or point `JARVIS_PIPER_MODEL_PATH` to a different `.onnx` model that has a matching `.onnx.json` file alongside it.)

**Why these files are gitignored:** Large binary model weights (`**/models/piper/*.onnx*`) bloat Git repositories, and `project/apps.json`, `project/.env`, and `project/logs/` contain machine-specific paths, API keys, or runtime activity.

### 5. Run manually

```powershell
cd C:\JarvisWorkspace\project
..\.venv\Scripts\python.exe tray.py
```

---

## 4. Startup & Watchdog

Helper PowerShell scripts live in `project/scripts/`:

- **Register logon startup (`project/scripts/install_startup.ps1`)** — Creates the `JarvisTray` Windows Scheduled Task for the current user to launch `tray.py` windowless via `.venv\Scripts\pythonw.exe` 10 seconds after logon (configured to run on battery power).
  ```powershell
  powershell -ExecutionPolicy Bypass -File .\project\scripts\install_startup.ps1
  ```
- **Run with auto-restart watchdog (`project/scripts/start_jarvis_watchdog.ps1`)** — Launches `tray.py` with `JARVIS_WATCHDOG=1` and restarts it 2 seconds after any unexpected exit. Stops cleanly only when **Exit** is chosen from the tray menu (which creates `project/logs/.manual_exit`). Pass `-Console` to use `python.exe` instead of `pythonw.exe`.
  ```powershell
  powershell -ExecutionPolicy Bypass -File .\project\scripts\start_jarvis_watchdog.ps1
  # Optional console mode:
  powershell -ExecutionPolicy Bypass -File .\project\scripts\start_jarvis_watchdog.ps1 -Console
  ```
- **Remove logon startup (`project/scripts/uninstall_startup.ps1`)** — Stops (if running) and unregisters the `JarvisTray` Scheduled Task.
  ```powershell
  powershell -ExecutionPolicy Bypass -File .\project\scripts\uninstall_startup.ps1
  ```

### Logs

All runtime logs are written inside `project/logs/` (gitignored):
- `project/logs/jarvis.log` — Structured rotating JSONL event log (open quickly via tray menu **Open Logs**).
- `project/logs/faulthandler.log` — Native/C-level crash dumps captured by Python `faulthandler`.
- `project/logs/watchdog.log` — Watchdog start, unexpected exit, restart, manual exit, and stop records.
- `project/logs/.manual_exit` — Temporary sentinel written on manual tray exit so the watchdog halts.

---

## 5. Security, Privacy & Configuration Boundaries

### Secret Redaction (`logger.py` & `router.py`)

Both log output (`jarvis.log`) and clipboard explanation checks (`router.contains_sensitive_text()`) share `logger.redact_secrets()`, which redacts:
- Google/Gemini API keys (`AIza...`), OpenAI/Anthropic-style keys (`sk-...`), GitHub tokens (`gh*_...`, `github_pat_...`), Slack tokens (`xox*-...`)
- JWTs (`eyJ...`)
- AWS access key IDs (`AKIA...`, `ASIA...`)
- Credentialed database/broker URLs (`postgres://`, `postgresql://`, `mysql://`, `mongodb://`, `mongodb+srv://`, `redis://`, `amqp://` and `*s://` variants)
- `Authorization: Bearer ...` / `Bearer ...` headers and common `key=value` secret fields
- Exact values of any non-empty environment variable (>= 8 chars) whose name contains `KEY`, `SECRET`, `TOKEN`, `PASSWORD`, or `CREDENTIAL`

`router.py` additionally checks for PEM private key headers (`-----BEGIN ... PRIVATE KEY-----`) before allowing clipboard text to be sent to Gemini.

### App Launch & Command Validation (`policy.py`)

- Non-allowlisted apps fail closed (`BLOCKED`).
- Shell, system, and registry utilities (`cmd`, `powershell`, `pwsh`, `bash`, `wsl`, `reg`, `regedit`, `diskpart`, `bcdedit`, etc.) are blocked by executable name and dangerous command patterns.
- Chrome PWA `app_id` values must strictly match `^[a-z]{32}$`.
- `entry["args"]` rejects unsafe shell/control characters (`;`, `&`, `|`, `` ` ``, `<`, `>`, `$(`, `\r`, `\n`, `\x00`) and unexpected flags. Allowed flags are restricted to safe window flags (`--new-window`, `--new-tab`, `--incognito`, `--inprivate`, `--private`, `--start-maximized`, `--start-minimized`, `--fullscreen`, `--kiosk`, `--maximized`, `--minimized`, `--reuse-window`), `--app=http(s)://...`, and `--profile-directory=` matching `^[A-Za-z0-9 _.-]+$`, plus safe non-flag positional arguments.

### What Stays Local vs. Safe to Commit

- **Local only (gitignored)**: `.env`, `project/apps.json`, `project/logs/`, `**/models/piper/*.onnx*`, `**/models/openwakeword/`, `**/models/wakeword/`, `*.tflite`, `.venv/`, `__pycache__/`, `*.pyc`
- **Safe to commit**: Source modules (`project/*.py`), `project/.env.example`, `project/apps.example.json`, `project/scenes.json`, `project/requirements.txt`, `project/scripts/*.ps1`, unit tests (`project/test_*.py`), `.gitignore`, and `README.md`

### Troubleshooting

- **Tray fails to start / duplicate instance**: Jarvis prevents two instances via a named Win32 mutex. Check Task Manager for an existing `pythonw.exe` / `python.exe` running `tray.py`, or inspect `project/logs/jarvis.log`.
- **No voice / `FALLBACK` badge shown**: Confirm both `en_US-hfc_male-medium.onnx` and `.onnx.json` exist in `project/models/piper/` (or verify `JARVIS_PIPER_MODEL_PATH`). When Piper fails, Jarvis automatically falls back to `edge-tts`.
- **Global hotkey not working**: Ensure `keyboard` (or fallback `pynput`) is installed in `.venv` and check `hotkey_registered` / `hotkey_unavailable` entries in `project/logs/jarvis.log`.
- **Volume percentage is approximate**: Install `pycaw` and `comtypes` for exact Windows endpoint volume control.
- **Gemini replies fail**: Verify `GEMINI_API_KEY` is set in `project/.env` and check network connectivity or rate-limit messages.
- **App or YouTube PWA falls back or is blocked**: Confirm the path exists on disk, `app_id` is 32 lowercase letters, and `args` contain only allowed flags without shell metacharacters.

---

## 6. Testing & Contributing

### Running the Test Suite

```powershell
cd C:\JarvisWorkspace\project
..\.venv\Scripts\python.exe -m unittest discover -s . -p "test_*.py" -v
```

Current test files in `project/`:
- `test_barge_in.py` — TTS barge-in cancellation, debounce guard, and teardown timeout logging
- `test_clipboard_explain.py` — Empty clipboard handling, secret blocking, truncation caps, Gemini prompt routing, and non-interference
- `test_jiohotstar_aliases.py` — JioHotstar STT alias resolution, direct key support, and non-interference
- `test_media_play_pause.py` — Media play/pause/stop phrasing and spoken replies
- `test_power_commands.py` — Exact-match Shutdown/Restart validation, rejection of unrelated phrases, and tray shutdown sequence
- `test_scenes.py` — Scene loading/reload fallback, running-app skipping, folder/UWP entries, optional volume, error isolation, and non-interference
- `test_screenshot.py` — Filename formatting/collision handling, folder fallback, background capture worker, and overlay behavior
- `test_wakeword.py` — ONNX initialization, threshold/cooldown, pause/resume mic release, non-WDM-KS device resolution, STT pinning/fallback, laptop-speaker TTS routing/fallback, ack caching/trimming, start-chime skip, timing logs, and diagnostics
- `test_youtube_pwa.py` — YouTube PWA launch argv, fallback warnings on malformed/missing entries, and tray deferred launch fallback

### Contributing

Keep changes minimal, Windows-safe (`shell=False`, allowlist-first in `policy.py`), and covered by `unittest` tests under `project/`. Never commit `.env`, `project/apps.json`, logs, or `.onnx` voice model files.

### License & Disclaimer

No `LICENSE` file is currently present in this repository. Add your preferred open-source license (for example, MIT) before public distribution. Until a license is added, all rights are reserved by the repository author.
