"""Zero-API-call local fast-path router with allowlist safety policy and Gemini cloud fallback."""

from __future__ import annotations

import csv
import ctypes
import ctypes.wintypes as wintypes
import io
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.parse
import uuid
import webbrowser
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import logger
import tools
from policy import (
    ActionTier,
    PolicyDecision,
    classify_app_launch,
    classify_command_safety,
    classify_tier1_action,
    get_folder_entry_path,
    get_uwp_entry_uri,
    is_folder_app_entry,
    is_uwp_app_entry,
    load_approved_apps,
)

PROJECT_DIR = Path(__file__).resolve().parent
APPS_CONFIG_PATH = PROJECT_DIR / "apps.json"
SCENES_CONFIG_PATH = PROJECT_DIR / "scenes.json"

DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"

# Windows virtual-key codes for volume & media controls.
_VK_VOLUME_MUTE = 0xAD
_VK_VOLUME_DOWN = 0xAE
_VK_VOLUME_UP = 0xAF
_VK_MEDIA_NEXT_TRACK = 0xB0
_VK_MEDIA_PREV_TRACK = 0xB1
_VK_MEDIA_PLAY_PAUSE = 0xB3
_KEYEVENTF_KEYUP = 0x0002

# Windows clipboard constants.
_CF_UNICODETEXT = 13
_GMEM_MOVEABLE = 0x0002

_CHROME_FALLBACK_PATHS: tuple[Path, ...] = (
    Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
    Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
)

_CHROME_PROXY_FALLBACK_PATHS: tuple[Path, ...] = (
    Path(r"C:\Program Files\Google\Chrome\Application\chrome_proxy.exe"),
    Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome_proxy.exe"),
)

DEFAULT_CHROME_PROFILE = "Default"
DEFAULT_CHROME_EXE = r"C:\Program Files\Google\Chrome\Application\chrome.exe"

_FILLER_PREFIXES: tuple[str, ...] = (
    "hey jarvis",
    "ok jarvis",
    "okay jarvis",
    "jarvis",
    "please",
    "can you",
    "could you",
    "would you",
    "go ahead and",
)

_STT_CORRECTIONS: tuple[tuple[str, str], ...] = (
    ("garbage truck", "campus track"),
    ("campus truck", "campus track"),
    ("lay the next song", "play the next song"),
    ("lay next song", "play the next song"),
    ("lay the previous song", "play the previous song"),
    ("lay previous song", "play the previous song"),
    ("lay the music", "play the music"),
    ("lay music", "play the music"),
    ("lay the video", "play the video"),
    ("lay video", "play the video"),
)


def normalize_transcript(text: str) -> str:
    """Strips leading conversational fillers, trailing punctuation, and applies STT fixes.

    Preserves path characters (/, \\, ., :, -) and inner casing for file/note commands.
    """
    cleaned = (text or "").strip()
    cleaned = re.sub(r"[.!?]+$", "", cleaned).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)

    changed = True
    while changed and cleaned:
        changed = False
        for prefix in _FILLER_PREFIXES:
            pattern = r"^" + r"[\s,]+".join(re.escape(tok) for tok in prefix.split()) + r"[\s,:]+(?=\S)"
            match = re.match(pattern, cleaned, re.IGNORECASE)
            if match:
                cleaned = cleaned[match.end():].strip()
                changed = True
                break

    for wrong, right in _STT_CORRECTIONS:
        cleaned = re.sub(rf"\b{re.escape(wrong)}\b", right, cleaned, flags=re.IGNORECASE)

    return re.sub(r"\s+", " ", cleaned).strip()

_APP_ALIASES: dict[str, str] = {
    "calc": "calculator",
    "calculator app": "calculator",
    "windows calculator": "calculator",
    "file explorer": "explorer",
    "windows explorer": "explorer",
    "files": "explorer",
    "google chrome": "chrome",
    "vs code": "vscode",
    "visual studio code": "vscode",
    "visual studio": "vscode",
    "code": "vscode",
    "adobe acrobat": "acrobat",
    "adobe acrobat dc": "acrobat",
    "acrobat reader": "acrobat",
    "arduino ide": "arduino",
    "docker desktop": "docker",
    "google gemini": "gemini",
    "vlc media player": "vlc",
    "vlc player": "vlc",
    "bento pdf": "bentopdf",
    "campus track": "campustrack",
    "campus truck": "campustrack",
    "garbage truck": "campustrack",
    "google docs": "docs",
    "google doc": "docs",
    "google sheets": "sheets",
    "google sheet": "sheets",
    "google slides": "slides",
    "google slide": "slides",
    "whatsapp web": "whatsapp",
    "whats app": "whatsapp",
    "whats app web": "whatsapp",
    "asphalt 9": "asphalt",
    "asphalt legends": "asphalt",
    "anti gravity": "antigravity",
    "anti-gravity": "antigravity",
    "jiohotstar": "jiohotstar",
    "jio hotstar": "jiohotstar",
    "hotstar": "jiohotstar",
    "hot star": "jiohotstar",
    "heart star": "jiohotstar",
    "hard start": "jiohotstar",
    "geo hotstar": "jiohotstar",
    "gio hotstar": "jiohotstar",
    "heart style": "jiohotstar",
    "jio star": "jiohotstar",
    "geo star": "jiohotstar",
}

_JIOHOTSTAR_ALIASES: frozenset[str] = frozenset(
    alias for alias, target in _APP_ALIASES.items() if target == "jiohotstar"
)

_APP_DISPLAY_NAMES: dict[str, str] = {
    "jiohotstar": "JioHotstar",
}

_APP_KEY_FALLBACKS: dict[str, tuple[str, ...]] = {
    # Existing apps.json stores the JioHotstar PWA under "hot star".
    "jiohotstar": ("hot star",),
}

_SCENE_APP_DISPLAY_NAMES: dict[str, str] = {
    "hot star": "JioHotstar",
    "jiohotstar": "JioHotstar",
    "vscode": "VS Code",
    "github": "GitHub",
    "chrome": "Chrome",
    "brave browser": "Brave",
    "docs": "Google Docs",
    "sheets": "Google Sheets",
    "slides": "Google Slides",
    "spotify": "Spotify",
    "netflix": "Netflix",
    "asphalt": "Asphalt",
    "whatsapp": "WhatsApp",
    "vlc": "VLC",
    "antigravity": "Antigravity",
    "bentopdf": "BentoPDF",
    "books": "Books",
}

_SCENE_TRIGGER_PREFIX_RE = re.compile(
    r"^(?:open|launch|start|activate|enable|switch\s+to|enter|turn\s+on|run|go\s+(?:to|into)|put\s+on)\s+(?P<alias>.+)$",
    re.IGNORECASE,
)

_CHROME_APP_ID_RE = re.compile(r"--app-id=([a-z]{32})", re.IGNORECASE)

SleepCallback = Callable[[], None]


@dataclass
class RouteResult:
    """Outcome of routing a single user utterance or text command."""

    route: str  # "local" | "blocked" | "cloud_gemini"
    intent: str
    decision: PolicyDecision
    response: str = ""
    handled: bool = True
    should_sleep: bool = False
    model: str | None = None
    user_text: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


def get_gemini_model() -> str:
    """Returns the configured Gemini model name from GEMINI_MODEL or default."""
    return os.getenv("GEMINI_MODEL", DEFAULT_GEMINI_MODEL)


# ---------------------------------------------------------------------------
# Windows controls: volume, media keys, clipboard, power
# ---------------------------------------------------------------------------


def _send_vk(vk_code: int, times: int = 1) -> bool:
    """Sends a Windows virtual key press/release via user32.keybd_event."""
    if sys.platform != "win32":
        return False
    user32 = ctypes.windll.user32
    for _ in range(max(1, times)):
        user32.keybd_event(vk_code, 0, 0, 0)
        user32.keybd_event(vk_code, 0, _KEYEVENTF_KEYUP, 0)
    return True


def _get_pycaw_endpoint() -> Any | None:
    """Returns a pycaw IAudioEndpointVolume pointer if pycaw+comtypes are installed."""
    if sys.platform != "win32":
        return None
    try:
        from ctypes import POINTER, cast

        from comtypes import CLSCTX_ALL  # type: ignore[import-not-found]
        from pycaw.pycaw import (  # type: ignore[import-not-found]
            AudioUtilities,
            IAudioEndpointVolume,
        )

        devices = AudioUtilities.GetSpeakers()
        if hasattr(devices, "EndpointVolume"):
            return devices.EndpointVolume
        interface = devices.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
        return cast(interface, POINTER(IAudioEndpointVolume))
    except Exception:
        return None


def mute_volume(mute: bool) -> tuple[bool, str, dict[str, Any]]:
    """Mutes or unmutes Windows master volume (exact via pycaw, toggle fallback)."""
    if sys.platform != "win32":
        return False, "Volume control is only supported on Windows.", {}

    endpoint = _get_pycaw_endpoint()
    if endpoint is not None:
        try:
            endpoint.SetMute(1 if mute else 0, None)
            label = "Muted" if mute else "Unmuted"
            logger.log_event(
                "volume_control",
                tier="TIER_1_AUTO",
                detail=f"op={'mute' if mute else 'unmute'} backend=pycaw",
            )
            return True, f"{label} master volume.", {"backend": "pycaw", "muted": mute}
        except Exception as exc:
            logger.log_event(
                "volume_control",
                tier="TIER_1_AUTO",
                detail=f"op={'mute' if mute else 'unmute'} backend=pycaw error={exc}",
                ok=False,
            )
            return False, f"Failed to change mute state: {exc}", {"backend": "pycaw"}

    # Zero-dependency fallback: VK_VOLUME_MUTE toggles mute state on Windows.
    _send_vk(_VK_VOLUME_MUTE, times=1)
    verb = "mute" if mute else "unmute"
    logger.log_event(
        "volume_control",
        tier="TIER_1_AUTO",
        detail=f"op={verb} backend=keybd_event toggle_only=True (pycaw unavailable)",
    )
    return (
        True,
        f"Toggled master mute (install pycaw & comtypes for deterministic {verb}).",
        {"backend": "keybd_event", "toggle_only": True},
    )


def set_volume(percent: int) -> tuple[bool, str, dict[str, Any]]:
    """Sets master volume percentage (0-100)."""
    if sys.platform != "win32":
        return False, "Volume control is only supported on Windows.", {}

    clamped = max(0, min(100, int(percent)))
    endpoint = _get_pycaw_endpoint()
    if endpoint is not None:
        try:
            endpoint.SetMasterVolumeLevelScalar(clamped / 100.0, None)
            logger.log_event(
                "volume_control",
                tier="TIER_1_AUTO",
                detail=f"op=set percent={clamped} backend=pycaw",
            )
            return (
                True,
                f"Volume set to {clamped}%.",
                {"backend": "pycaw", "volume_percent": clamped},
            )
        except Exception as exc:
            logger.log_event(
                "volume_control",
                tier="TIER_1_AUTO",
                detail=f"op=set percent={clamped} backend=pycaw error={exc}",
                ok=False,
            )
            return False, f"Failed to set volume: {exc}", {"backend": "pycaw"}

    # Approximate fallback: 50 down taps hit 0%, then each up tap adds ~2%.
    _send_vk(_VK_VOLUME_DOWN, times=50)
    if clamped > 0:
        _send_vk(_VK_VOLUME_UP, times=max(1, round(clamped / 2)))
    logger.log_event(
        "volume_control",
        tier="TIER_1_AUTO",
        detail=f"op=set percent={clamped} backend=keybd_event approximate=True (pycaw unavailable)",
    )
    return (
        True,
        f"Volume set to approximately {clamped}% (install pycaw & comtypes for exact control).",
        {"backend": "keybd_event", "volume_percent": clamped, "approximate": True},
    )


def adjust_volume(direction: str, step_percent: int = 10) -> tuple[bool, str, dict[str, Any]]:
    """Increases or decreases master volume by step_percent."""
    if sys.platform != "win32":
        return False, "Volume control is only supported on Windows.", {}

    step = max(2, min(100, int(step_percent)))
    is_up = direction.lower() == "up"
    endpoint = _get_pycaw_endpoint()
    if endpoint is not None:
        try:
            current = float(endpoint.GetMasterVolumeLevelScalar())
            new_scalar = current + (step / 100.0 if is_up else -step / 100.0)
            new_scalar = max(0.0, min(1.0, new_scalar))
            endpoint.SetMasterVolumeLevelScalar(new_scalar, None)
            pct = int(round(new_scalar * 100))
            logger.log_event(
                "volume_control",
                tier="TIER_1_AUTO",
                detail=f"op={'up' if is_up else 'down'} step={step} percent={pct} backend=pycaw",
            )
            return (
                True,
                f"Volume {'increased' if is_up else 'decreased'} to {pct}%.",
                {"backend": "pycaw", "volume_percent": pct},
            )
        except Exception as exc:
            logger.log_event(
                "volume_control",
                tier="TIER_1_AUTO",
                detail=f"op={'up' if is_up else 'down'} step={step} backend=pycaw error={exc}",
                ok=False,
            )
            return False, f"Failed to adjust volume: {exc}", {"backend": "pycaw"}

    vk = _VK_VOLUME_UP if is_up else _VK_VOLUME_DOWN
    taps = max(1, round(step / 2))
    _send_vk(vk, times=taps)
    logger.log_event(
        "volume_control",
        tier="TIER_1_AUTO",
        detail=f"op={'up' if is_up else 'down'} step={step} taps={taps} backend=keybd_event (pycaw unavailable)",
    )
    return (
        True,
        f"Volume turned {'up' if is_up else 'down'} by about {taps * 2}%.",
        {"backend": "keybd_event", "taps": taps},
    )


_MEDIA_PLAY_PAUSE_REPLIES: dict[tuple[str | None, str], str] = {
    ("music", "stop"): "Music stopped.",
    ("music", "play"): "Playing music.",
    ("video", "stop"): "Video stopped.",
    ("video", "play"): "Playing video.",
}


def _parse_media_play_pause_intent(text: str) -> tuple[str | None, str]:
    """Parses (subject, action) from a media play/pause transcript before key dispatch."""
    lower = (text or "").lower()
    if re.search(r"\bplay\s*(?:/|\s+)\s*pause\b|\btoggle\b", lower):
        action = "toggle"
    elif re.search(r"\b(?:stop|pause)\b", lower):
        action = "stop"
    elif re.search(r"\bplay\b", lower):
        action = "play"
    else:
        action = "toggle"

    if re.search(r"\bmusic\b", lower):
        subject: str | None = "music"
    elif re.search(r"\bvideo\b", lower):
        subject = "video"
    else:
        subject = None
    return subject, action


def _format_media_play_pause_reply(subject: str | None, action: str) -> str:
    """Maps parsed (subject, action) to a short spoken confirmation."""
    return _MEDIA_PLAY_PAUSE_REPLIES.get((subject, action), "Playback toggled.")


def media_key(action: str) -> tuple[bool, str]:
    """Sends a Windows media key (play_pause, next, prev)."""
    if sys.platform != "win32":
        return False, "Media keys are only supported on Windows."

    mapping = {
        "play_pause": (_VK_MEDIA_PLAY_PAUSE, "Toggled media play/pause."),
        "next": (_VK_MEDIA_NEXT_TRACK, "Skipped to next track."),
        "prev": (_VK_MEDIA_PREV_TRACK, "Returned to previous track."),
    }
    entry = mapping.get(action)
    if entry is None:
        return False, f"Unsupported media action: {action}"

    vk, msg = entry
    _send_vk(vk, times=1)
    return True, msg


CLIPBOARD_EXPLAIN_MAX_CHARS = 1500
CLIPBOARD_EXPLAIN_MAX_WORDS = 250
_CLIPBOARD_EMPTY_REPLY = "Your clipboard doesn't have any text right now."
_CLIPBOARD_SECRET_REPLY = (
    "I won't send your clipboard to Gemini because it looks like it contains sensitive data or a secret."
)

_CLIPBOARD_EXPLAIN_RE = re.compile(
    r"^(?:please\s+)?(?:"
    r"explain\s+(?:this|that|it)(?:\s+to\s+me)?"
    r"|explain\s+(?:what(?:'s|\s+is)\s+(?:in|on)\s+)?(?:the\s+|my\s+)?clipboard(?:\s+(?:text|content|contents))?(?:\s+to\s+me)?"
    r"|what\s+does\s+(?:this|that|(?:the\s+|my\s+)?clipboard)\s+mean"
    r"|can\s+you\s+explain\s+(?:this|that|(?:the\s+|my\s+)?clipboard)(?:\s+to\s+me)?"
    r")$",
    re.IGNORECASE,
)

_EXTRA_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "private_key",
        re.compile(r"-----BEGIN\s+(?:[A-Z0-9]+\s+)?PRIVATE KEY-----", re.IGNORECASE),
    ),
)


def contains_sensitive_text(text: str) -> tuple[bool, str]:
    """Detects private keys, bearer/API tokens, JWTs, or secret env values."""
    if not text:
        return False, ""
    for reason, pattern in _EXTRA_SECRET_PATTERNS:
        if pattern.search(text):
            return True, reason
    if logger.redact_secrets(text) != text:
        return True, "token_or_secret_pattern"
    return False, ""


def truncate_clipboard_text(
    text: str,
    *,
    max_chars: int = CLIPBOARD_EXPLAIN_MAX_CHARS,
    max_words: int = CLIPBOARD_EXPLAIN_MAX_WORDS,
) -> tuple[str, bool]:
    """Truncates clipboard text safely by word and character caps."""
    cleaned = (text or "").strip()
    if not cleaned:
        return "", False
    truncated = False
    words = cleaned.split()
    if len(words) > max_words:
        cleaned = " ".join(words[:max_words])
        truncated = True
    if len(cleaned) > max_chars:
        cut = cleaned[:max_chars]
        if " " in cut:
            cut = cut.rsplit(" ", 1)[0]
        cleaned = cut.rstrip()
        truncated = True
    return cleaned, truncated


def build_clipboard_explain_prompt(text: str, *, truncated: bool = False) -> str:
    """Builds a short, spoken-friendly Gemini prompt for read-only clipboard explanation."""
    trunc_note = " (truncated for length)" if truncated else ""
    return (
        "Briefly explain the following clipboard text in 2 to 4 short, clear sentences "
        "suitable for being read aloud. Do not use markdown, code blocks, or bullet lists.\n\n"
        f"Clipboard text{trunc_note}:\n{text}"
    )


_SCREENSHOT_RE = re.compile(
    r"^(?:please\s+)?(?:"
    r"(?:take|capture|grab|save)\s+(?:a\s+|the\s+|my\s+)?screen\s*shot"
    r"|capture\s+(?:the\s+|my\s+)?screen"
    r"|screen\s*shot(?:\s+(?:the\s+|my\s+)?screen)?"
    r")$",
    re.IGNORECASE,
)


def _get_windows_screenshots_known_folder() -> Path | None:
    """Queries Windows Known Folder API for FOLDERID_Screenshots ({B7BEDE81-...})."""
    if sys.platform != "win32":
        return None
    try:
        class _GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", wintypes.DWORD),
                ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8),
            ]

        folder_id = _GUID(
            0xB7BEDE81,
            0xDF94,
            0x4682,
            (ctypes.c_ubyte * 8)(0xA7, 0xD8, 0x57, 0xA5, 0x26, 0x20, 0x18, 0x6F),
        )
        shell32 = ctypes.windll.shell32
        ole32 = ctypes.windll.ole32
        shell32.SHGetKnownFolderPath.argtypes = [
            ctypes.POINTER(_GUID),
            wintypes.DWORD,
            wintypes.HANDLE,
            ctypes.POINTER(ctypes.c_wchar_p),
        ]
        shell32.SHGetKnownFolderPath.restype = ctypes.c_long
        ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
        ole32.CoTaskMemFree.restype = None

        out_ptr = ctypes.c_wchar_p()
        hr = int(shell32.SHGetKnownFolderPath(ctypes.byref(folder_id), 0, None, ctypes.byref(out_ptr)))
        if hr == 0 and out_ptr.value:
            try:
                return Path(os.path.expandvars(out_ptr.value))
            finally:
                ole32.CoTaskMemFree(ctypes.cast(out_ptr, ctypes.c_void_p))
    except Exception:
        pass
    return None


def _get_windows_screenshots_registry_path() -> Path | None:
    """Reads FOLDERID_Screenshots from HKCU User Shell Folders registry key."""
    if sys.platform != "win32":
        return None
    try:
        import winreg

        key_path = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
            raw_val, _reg_type = winreg.QueryValueEx(
                key, "{B7BEDE81-DF94-4682-A7D8-57A52620186F}"
            )
            if isinstance(raw_val, str) and raw_val.strip():
                return Path(os.path.expandvars(raw_val.strip()))
    except Exception:
        pass
    return None


def resolve_screenshots_dir() -> Path:
    """Resolves the Windows Screenshots directory, falling back to ~/Pictures/Screenshots."""
    folder = (
        _get_windows_screenshots_known_folder()
        or _get_windows_screenshots_registry_path()
        or (Path.home() / "Pictures" / "Screenshots")
    )
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def build_screenshot_path(folder: Path, now: datetime | None = None) -> Path:
    """Formats jarvis_YYYYMMDD_HHMMSS.png with a short numeric suffix on collision."""
    ts = (now or datetime.now().astimezone()).strftime("%Y%m%d_%H%M%S")
    base = folder / f"jarvis_{ts}.png"
    if not base.exists():
        return base
    for idx in range(1, 1000):
        candidate = folder / f"jarvis_{ts}_{idx}.png"
        if not candidate.exists():
            return candidate
    return folder / f"jarvis_{ts}_{uuid.uuid4().hex[:6]}.png"


def capture_primary_monitor_png(output_path: Path) -> Path:
    """Captures the primary monitor only and saves it as a PNG."""
    from PIL import ImageGrab

    output_path.parent.mkdir(parents=True, exist_ok=True)
    img = ImageGrab.grab(all_screens=False)
    try:
        img.save(str(output_path), format="PNG")
    finally:
        try:
            img.close()
        except Exception:
            pass
    return output_path


def _configure_clipboard_api() -> tuple[Any, Any]:
    """Configures 64-bit-safe argtypes/restype for Win32 clipboard APIs."""
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32

    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
    user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
    user32.GetClipboardData.argtypes = [wintypes.UINT]
    user32.GetClipboardData.restype = wintypes.HANDLE
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE

    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.restype = wintypes.HGLOBAL

    return user32, kernel32


def read_clipboard() -> tuple[bool, str]:
    """Reads Unicode text from the Windows clipboard using ctypes."""
    if sys.platform != "win32":
        return False, "Clipboard access is only supported on Windows."

    user32, kernel32 = _configure_clipboard_api()
    if not user32.OpenClipboard(None):
        return False, "Could not open the Windows clipboard."

    try:
        if not user32.IsClipboardFormatAvailable(_CF_UNICODETEXT):
            return True, ""
        handle = user32.GetClipboardData(_CF_UNICODETEXT)
        if not handle:
            return True, ""
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return False, "Could not lock clipboard memory."
        try:
            text = ctypes.wstring_at(ptr)
            return True, text
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()


def write_clipboard(text: str) -> tuple[bool, str]:
    """Writes Unicode text to the Windows clipboard using ctypes."""
    if sys.platform != "win32":
        return False, "Clipboard access is only supported on Windows."

    user32, kernel32 = _configure_clipboard_api()
    encoded = (text + "\x00").encode("utf-16-le")

    if not user32.OpenClipboard(None):
        return False, "Could not open the Windows clipboard."

    try:
        if not user32.EmptyClipboard():
            return False, "Could not clear the Windows clipboard."
        hglobal = kernel32.GlobalAlloc(_GMEM_MOVEABLE, len(encoded))
        if not hglobal:
            return False, "Could not allocate clipboard memory."
        ptr = kernel32.GlobalLock(hglobal)
        if not ptr:
            kernel32.GlobalFree(hglobal)
            return False, "Could not lock clipboard memory."
        try:
            ctypes.memmove(ptr, encoded, len(encoded))
        finally:
            kernel32.GlobalUnlock(hglobal)

        if not user32.SetClipboardData(_CF_UNICODETEXT, hglobal):
            kernel32.GlobalFree(hglobal)
            return False, "Could not set clipboard data."
        # On success, the system owns hglobal; do not call GlobalFree.
        return True, f"Copied {len(text)} character{'s' if len(text) != 1 else ''} to clipboard."
    finally:
        user32.CloseClipboard()


_POWER_COMMAND_PHRASES: dict[str, tuple[str, ...]] = {
    "shutdown": (
        "shutdown",
        "shut down",
        "shut down pc",
        "shut down laptop",
        "shut down the laptop",
    ),
    "restart": (
        "restart",
        "restart pc",
        "restart laptop",
        "restart the laptop",
        "reboot",
    ),
}

_POWER_ACTION_LOOKUP: dict[str, str] = {
    phrase: action
    for action, phrases in _POWER_COMMAND_PHRASES.items()
    for phrase in phrases
}

_POWER_CONFIRMATIONS: dict[str, str] = {
    "shutdown": "Shutting down.",
    "restart": "Restarting.",
}


def _normalize_power_phrase(text: str) -> str:
    """Strips leading/trailing whitespace & punctuation and lowercases for exact matching."""
    cleaned = (text or "").strip()
    cleaned = re.sub(
        r"^[\s.,!?;:\"'`\-–—()\[\]{}]+|[\s.,!?;:\"'`\-–—()\[\]{}]+$",
        "",
        cleaned,
    )
    return re.sub(r"\s+", " ", cleaned).strip().lower()


def match_power_command(text: str) -> tuple[str, str] | None:
    """Strictly exact-matches an entire normalized phrase to a Windows power action.

    Returns (action, matched_phrase) or None. Never uses substring matching.
    """
    normalized = _normalize_power_phrase(text)
    if not normalized:
        return None
    action = _POWER_ACTION_LOOKUP.get(normalized)
    if action is None:
        return None
    return action, normalized


_WM_CLOSE = 0x0010
_GWL_EXSTYLE = -20
_WS_EX_TOOLWINDOW = 0x00000080
_GRACEFUL_CLOSE_WAIT_SECONDS = 1.5
_SHELL_WINDOW_CLASSES: frozenset[str] = frozenset(
    {
        "progman",
        "workerw",
        "shell_traywnd",
        "shell_secondarytraywnd",
        "dv2controlhost",
        "notifyiconoverflowwindow",
        "windows.ui.core.corewindow",
        "applicationframeinputsource",
    }
)


def close_open_windows(*, wait_seconds: float = _GRACEFUL_CLOSE_WAIT_SECONDS) -> tuple[int, list[str]]:
    """Sends non-blocking WM_CLOSE to visible top-level user windows.

    Excludes Jarvis's own process and core Windows shell/taskbar windows.
    Logs any window-close errors to logs/jarvis.log and returns (closed_count, errors).
    """
    if sys.platform != "win32":
        return 0, []

    import time

    closed_count = 0
    errors: list[str] = []
    own_pid = os.getpid()

    try:
        user32 = ctypes.windll.user32
        enum_proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        user32.EnumWindows.argtypes = [enum_proc_type, wintypes.LPARAM]
        user32.EnumWindows.restype = wintypes.BOOL
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.IsWindowVisible.restype = wintypes.BOOL
        user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        user32.GetWindowTextLengthW.restype = ctypes.c_int
        user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetClassNameW.restype = ctypes.c_int
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        user32.PostMessageW.restype = wintypes.BOOL
        user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.GetWindowLongW.restype = ctypes.c_long

        def _enum_cb(hwnd: int, _lparam: int) -> bool:
            nonlocal closed_count
            try:
                if not user32.IsWindowVisible(hwnd):
                    return True
                if user32.GetWindowTextLengthW(hwnd) <= 0:
                    return True
                ex_style = int(user32.GetWindowLongW(hwnd, _GWL_EXSTYLE))
                if ex_style & _WS_EX_TOOLWINDOW:
                    return True
                pid = wintypes.DWORD(0)
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if int(pid.value) == own_pid:
                    return True
                cls_buf = ctypes.create_unicode_buffer(256)
                cls_len = user32.GetClassNameW(hwnd, cls_buf, 256)
                cls_name = cls_buf.value[:cls_len].strip().lower() if cls_len > 0 else ""
                if cls_name in _SHELL_WINDOW_CLASSES:
                    return True
                if user32.PostMessageW(hwnd, _WM_CLOSE, 0, 0):
                    closed_count += 1
                else:
                    errors.append(f"PostMessageW(WM_CLOSE) failed for hwnd={hwnd} class={cls_name!r}")
            except Exception as exc:
                errors.append(f"hwnd={hwnd}: {exc}")
            return True

        user32.EnumWindows(enum_proc_type(_enum_cb), 0)
    except Exception as exc:
        errors.append(f"EnumWindows failed: {exc}")

    if closed_count > 0 and wait_seconds > 0:
        time.sleep(wait_seconds)

    if errors:
        logger.log_event(
            "power_window_close",
            tier=ActionTier.TIER_1_AUTO.value,
            detail=f"closed={closed_count} errors={errors!r}",
            ok=False,
            extra={"closed_count": closed_count, "errors": errors},
        )
    else:
        logger.log_event(
            "power_window_close",
            tier=ActionTier.TIER_1_AUTO.value,
            detail=f"closed={closed_count} errors=0 wait_seconds={wait_seconds}",
            ok=True,
            extra={"closed_count": closed_count, "errors": []},
        )
    return closed_count, errors


def execute_power_action(action: str) -> tuple[bool, str]:
    """Executes a Windows power action without shell=True.

    Supported actions: shutdown, restart.
    Sends a graceful WM_CLOSE pass to visible user windows before running
    ``shutdown /s /f /t 5`` or ``shutdown /r /f /t 5``.
    """
    if sys.platform != "win32":
        return False, f"Power action '{action}' is only supported on Windows."

    try:
        commands: dict[str, list[str]] = {
            "shutdown": ["shutdown", "/s", "/f", "/t", "5"],
            "restart": ["shutdown", "/r", "/f", "/t", "5"],
        }
        argv = commands.get(action)
        if argv is None:
            return False, f"Unsupported power action: {action}"

        closed_count, close_errors = close_open_windows()
        close_note = f" (closed_windows={closed_count}, close_errors={len(close_errors)})"

        cmd_str = " ".join(argv)
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.run(
            argv,
            shell=False,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            creationflags=creationflags,
        )
        if proc.returncode != 0:
            err_detail = (proc.stderr or proc.stdout or "").strip() or f"exit code {proc.returncode}"
            return False, f"cmd='{cmd_str}' error={err_detail}{close_note}"
        return True, f"cmd='{cmd_str}'{close_note}"
    except Exception as exc:
        return False, str(exc)


# ---------------------------------------------------------------------------
# URL and application launchers
# ---------------------------------------------------------------------------


def _find_chrome_executable(config_path: Path | None = None) -> str | None:
    apps = load_approved_apps(config_path or APPS_CONFIG_PATH)
    chrome_cfg = apps.get("chrome", "chrome.exe")
    if isinstance(chrome_cfg, dict):
        chrome_cfg = str(chrome_cfg.get("exe") or "chrome.exe")
    cfg_path = Path(chrome_cfg)
    if cfg_path.is_absolute() and cfg_path.exists():
        return str(cfg_path)
    found = shutil.which(chrome_cfg) or shutil.which("chrome.exe")
    if found:
        return found
    for candidate in _CHROME_FALLBACK_PATHS:
        if candidate.exists():
            return str(candidate)
    return None


def _find_chrome_proxy_executable() -> str | None:
    found = shutil.which("chrome_proxy.exe")
    if found:
        return found
    for candidate in _CHROME_PROXY_FALLBACK_PATHS:
        if candidate.exists():
            return str(candidate)
    return None


def get_chrome_profile(config_path: Path | None = None) -> str:
    """Reads optional 'chrome_profile' from apps.json, defaulting to 'Default'."""
    path = (config_path or APPS_CONFIG_PATH).resolve()
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                raw_prof = data.get("chrome_profile")
                if isinstance(raw_prof, str):
                    cleaned = raw_prof.strip()
                    if cleaned and "\r" not in cleaned and "\n" not in cleaned:
                        return cleaned
        except (OSError, json.JSONDecodeError):
            pass
    return DEFAULT_CHROME_PROFILE


def _open_url(
    url: str,
    *,
    profile: str | None = None,
    config_path: Path | None = None,
) -> tuple[bool, str, list[str]]:
    """Opens an https:// URL in Chrome (--profile-directory) or default browser."""
    if not url.startswith("https://"):
        return False, "Only https:// URLs are allowed.", []
    prof = (profile or get_chrome_profile(config_path)).strip() or DEFAULT_CHROME_PROFILE
    chrome = _find_chrome_executable(config_path)
    if chrome:
        argv = [chrome, f"--profile-directory={prof}", url]
        try:
            subprocess.Popen(argv, shell=False)
            return True, "chrome", argv
        except OSError:
            pass
    try:
        opened = webbrowser.open(url)
        return bool(opened), "default_browser", [url]
    except Exception as exc:
        return False, str(exc), []


def _clean_app_alias_key(raw_name: str) -> str:
    cleaned = re.sub(r"[.!?]+$", "", raw_name.strip()).strip().lower()
    return re.sub(r"^(?:the|my|app)\s+", "", cleaned).strip()


def _normalize_app_name(raw_name: str) -> str:
    cleaned = _clean_app_alias_key(raw_name)
    return _APP_ALIASES.get(cleaned, cleaned)


def _resolve_policy_app_key(
    raw_name: str,
    approved: Mapping[str, object],
) -> tuple[str, str]:
    """Resolves (canonical_app_key, allowlist_policy_key) using aliases & fallbacks."""
    cleaned = _clean_app_alias_key(raw_name)
    app_key = _APP_ALIASES.get(cleaned, cleaned)
    policy_key = app_key
    if policy_key not in approved:
        for fallback_key in _APP_KEY_FALLBACKS.get(app_key, ()):
            if fallback_key in approved:
                policy_key = fallback_key
                break
    return app_key, policy_key


# ---------------------------------------------------------------------------
# Additive workspace scenes (scenes.json)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SceneDefinition:
    """Validated additive workspace scene loaded from scenes.json."""

    name: str
    aliases: tuple[str, ...]
    apps: tuple[str, ...]
    volume: int | None = None
    skip_if_running: bool = True


def _normalize_scene_alias(text: str) -> str:
    cleaned = re.sub(r"[.!?]+$", "", (text or "").strip()).strip().lower()
    return re.sub(r"\s+", " ", cleaned)


def _format_scene_label(scene_name: str) -> str:
    clean = (scene_name or "").replace("_", " ").replace("-", " ").strip()
    return f"{clean.title()} mode" if clean else "Scene"


def _format_scene_app_name(app_key: str) -> str:
    lower = (app_key or "").strip().lower()
    return _SCENE_APP_DISPLAY_NAMES.get(lower) or lower.replace("_", " ").replace("-", " ").title()


def _join_natural(items: list[str]) -> str:
    if not items:
        return ""
    if len(items) == 1:
        return items[0]
    if len(items) == 2:
        return f"{items[0]} and {items[1]}"
    return f"{', '.join(items[:-1])}, and {items[-1]}"


def _log_scene_warning(detail: str) -> None:
    try:
        logger.log_event(
            "scenes_config_warning",
            tier=ActionTier.TIER_1_AUTO.value,
            detail=detail,
            ok=False,
        )
    except Exception:
        pass


def load_scenes(
    config_path: Path | None = None,
    *,
    apps_config_path: Path | None = None,
    approved_apps: Mapping[str, object] | None = None,
    raise_on_error: bool = False,
) -> dict[str, SceneDefinition]:
    """Loads and validates workspace scenes from scenes.json with safe fallback.

    Logs warnings to logs/jarvis.log if the file is missing, malformed, or
    contains invalid scene entries or unknown app keys.
    """
    path = (config_path or SCENES_CONFIG_PATH).resolve()
    if not path.exists():
        _log_scene_warning(f"scenes.json missing at {path}; scenes disabled")
        if raise_on_error:
            raise FileNotFoundError(f"scenes.json missing: {path}")
        return {}

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        _log_scene_warning(f"Failed to load scenes.json ({path}): {exc}")
        if raise_on_error:
            raise
        return {}

    if not isinstance(raw, dict):
        _log_scene_warning(f"scenes.json top-level must be an object, got {type(raw).__name__}")
        if raise_on_error:
            raise ValueError("scenes.json top-level must be a JSON object")
        return {}

    approved = (
        approved_apps
        if approved_apps is not None
        else load_approved_apps(apps_config_path or APPS_CONFIG_PATH)
    )

    scenes: dict[str, SceneDefinition] = {}
    for raw_name, raw_cfg in raw.items():
        if not isinstance(raw_name, str) or not raw_name.strip():
            _log_scene_warning(f"Skipping invalid scene key: {raw_name!r}")
            continue
        name = raw_name.strip().lower()
        if not isinstance(raw_cfg, dict):
            _log_scene_warning(
                f"Skipping scene {name!r}: expected object, got {type(raw_cfg).__name__}"
            )
            continue

        # Validate apps list (keep unknown keys so runtime isolates & reports partial failure).
        raw_apps = raw_cfg.get("apps")
        apps_list: list[str] = []
        seen_apps: set[str] = set()
        if not isinstance(raw_apps, list):
            _log_scene_warning(f"Scene {name!r} missing valid 'apps' list; defaulting to empty")
        else:
            for item in raw_apps:
                if not isinstance(item, str) or not item.strip():
                    _log_scene_warning(f"Scene {name!r} ignored invalid app entry: {item!r}")
                    continue
                app_str = item.strip().lower()
                if app_str in seen_apps:
                    continue
                seen_apps.add(app_str)
                _, policy_key = _resolve_policy_app_key(app_str, approved)
                if policy_key not in approved:
                    _log_scene_warning(
                        f"Scene {name!r} references unknown app key {app_str!r} (not in apps.json)"
                    )
                apps_list.append(app_str)

        # Validate optional aliases list.
        default_alias = _normalize_scene_alias(f"{name} mode")
        aliases_list: list[str] = []
        seen_aliases: set[str] = set()
        raw_aliases = raw_cfg.get("aliases")
        if raw_aliases is not None:
            if not isinstance(raw_aliases, list):
                _log_scene_warning(
                    f"Scene {name!r} has non-list 'aliases'; using default {default_alias!r}"
                )
            else:
                for item in raw_aliases:
                    if not isinstance(item, str) or not item.strip():
                        _log_scene_warning(
                            f"Scene {name!r} ignored invalid alias: {item!r}"
                        )
                        continue
                    norm_alias = _normalize_scene_alias(item)
                    if norm_alias and norm_alias not in seen_aliases:
                        seen_aliases.add(norm_alias)
                        aliases_list.append(norm_alias)
        if default_alias not in seen_aliases:
            aliases_list.append(default_alias)

        # Validate optional per-scene volume (0-100; omit if untouched).
        volume: int | None = None
        if "volume" in raw_cfg and raw_cfg["volume"] is not None:
            raw_vol = raw_cfg["volume"]
            if isinstance(raw_vol, bool) or not isinstance(raw_vol, (int, float)):
                _log_scene_warning(
                    f"Scene {name!r} has invalid 'volume' {raw_vol!r}; ignoring"
                )
            else:
                vol_int = int(round(raw_vol))
                if vol_int < 0 or vol_int > 100:
                    _log_scene_warning(
                        f"Scene {name!r} volume {raw_vol!r} out of range 0-100; clamping"
                    )
                    vol_int = max(0, min(100, vol_int))
                volume = vol_int

        # Validate optional skip_if_running flag (default True).
        skip_if_running = True
        if "skip_if_running" in raw_cfg and raw_cfg["skip_if_running"] is not None:
            raw_skip = raw_cfg["skip_if_running"]
            if isinstance(raw_skip, bool):
                skip_if_running = raw_skip
            else:
                _log_scene_warning(
                    f"Scene {name!r} has non-bool 'skip_if_running' {raw_skip!r}; defaulting to True"
                )

        scenes[name] = SceneDefinition(
            name=name,
            aliases=tuple(aliases_list),
            apps=tuple(apps_list),
            volume=volume,
            skip_if_running=skip_if_running,
        )

    return scenes


def _build_scene_alias_index(scenes: Mapping[str, SceneDefinition]) -> dict[str, SceneDefinition]:
    index: dict[str, SceneDefinition] = {}
    for scene in scenes.values():
        for alias in scene.aliases:
            norm = _normalize_scene_alias(alias)
            if norm and norm not in index:
                index[norm] = scene
    return index


def _get_running_process_names() -> set[str]:
    """Returns lowercased running process image names on Windows (empty on error)."""
    if sys.platform != "win32":
        return set()
    try:
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
            creationflags=creationflags,
        )
        names: set[str] = set()
        for row in csv.reader(io.StringIO(proc.stdout or "")):
            if row and row[0].strip():
                names.add(row[0].strip().lower())
        return names
    except Exception:
        return set()


def _get_running_chrome_app_ids() -> set[str]:
    """Returns lowercased Chrome PWA --app-id values currently present on command lines."""
    if sys.platform != "win32":
        return set()
    try:
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" "
                "| ForEach-Object { $_.CommandLine }",
            ],
            capture_output=True,
            text=True,
            timeout=4,
            check=False,
            creationflags=creationflags,
        )
        ids: set[str] = set()
        for match in _CHROME_APP_ID_RE.finditer(proc.stdout or ""):
            ids.add(match.group(1).lower())
        return ids
    except Exception:
        return set()


def is_app_running(
    app_key: str,
    entry: str | dict[str, object],
    *,
    process_names: set[str] | None = None,
    chrome_app_ids: set[str] | None = None,
) -> bool:
    """Best-effort check whether an apps.json target is already running."""
    del app_key  # reserved for callers/mocks matching (app_key, entry)
    try:
        # Never skip folder or UWP entries via generic explorer.exe process matching.
        if is_folder_app_entry(entry) or is_uwp_app_entry(entry):
            return False

        if isinstance(entry, dict) and entry.get("app_id"):
            app_id = str(entry["app_id"]).strip().lower()
            ids = chrome_app_ids if chrome_app_ids is not None else _get_running_chrome_app_ids()
            return bool(app_id and app_id in ids)

        exe: str | None = None
        if isinstance(entry, str):
            exe = entry
        elif isinstance(entry, dict) and entry.get("exe"):
            exe = str(entry["exe"])
        if not exe:
            return False

        image_name = Path(exe).name.strip().lower()
        if not image_name:
            return False
        names = process_names if process_names is not None else _get_running_process_names()
        return image_name in names
    except Exception:
        return False


def _format_scene_reply(
    scene: SceneDefinition,
    launched: list[str],
    skipped: list[str],
    failed: list[dict[str, str]],
) -> str:
    label = _format_scene_label(scene.name)
    if not scene.apps:
        return f"{label} has no apps configured."
    if not failed:
        return f"{label} ready."
    failed_names = [_format_scene_app_name(item["app"]) for item in failed]
    failed_str = _join_natural(failed_names)
    if launched or skipped:
        return f"{label} ready, but {failed_str} couldn't open."
    return f"Couldn't start {label}; {failed_str} couldn't open."


def execute_scene(
    scene: SceneDefinition,
    approved: Mapping[str, str | dict[str, object]],
    *,
    raw_text: str = "",
    execute_actions: bool = True,
    is_running_fn: Callable[[str, str | dict[str, object]], bool] | None = None,
) -> RouteResult:
    """Executes an additive workspace scene with per-app error isolation.

    Never closes running windows and never changes screen brightness.
    """
    launched: list[str] = []
    skipped: list[str] = []
    failed: list[dict[str, str]] = []
    volume_applied: int | None = None

    # Pre-snapshot running apps once per scene when skip_if_running is active.
    proc_names: set[str] | None = None
    chrome_app_ids: set[str] | None = None
    if scene.skip_if_running and execute_actions and is_running_fn is None:
        has_native = False
        has_pwa = False
        for raw_app in scene.apps:
            _, pol_key = _resolve_policy_app_key(raw_app, approved)
            entry = approved.get(pol_key)
            if is_folder_app_entry(entry) or is_uwp_app_entry(entry):
                continue
            if isinstance(entry, dict) and entry.get("app_id"):
                has_pwa = True
            elif isinstance(entry, str) or (isinstance(entry, dict) and entry.get("exe")):
                has_native = True
        if has_native:
            proc_names = _get_running_process_names()
        if has_pwa:
            chrome_app_ids = _get_running_chrome_app_ids()

    for raw_app in scene.apps:
        app_key, policy_key = _resolve_policy_app_key(raw_app, approved)
        try:
            decision = classify_app_launch(policy_key, approved)
            if decision.is_blocked:
                failed.append({"app": raw_app, "reason": decision.reason})
                if execute_actions:
                    logger.log_event(
                        "scene_app_failed",
                        tier=decision.tier.value,
                        detail=f"scene={scene.name!r} app={raw_app!r} reason={decision.reason}",
                        ok=False,
                    )
                continue

            entry = approved.get(policy_key)
            if entry is None:
                reason = f"App '{raw_app}' is not configured in apps.json."
                failed.append({"app": raw_app, "reason": reason})
                if execute_actions:
                    logger.log_event(
                        "scene_app_failed",
                        tier=ActionTier.TIER_1_AUTO.value,
                        detail=f"scene={scene.name!r} app={raw_app!r} reason={reason}",
                        ok=False,
                    )
                continue

            if scene.skip_if_running and not (
                is_folder_app_entry(entry) or is_uwp_app_entry(entry)
            ) and (
                execute_actions or is_running_fn is not None
            ):
                already_running = False
                try:
                    if is_running_fn is not None:
                        already_running = bool(is_running_fn(app_key, entry))
                    else:
                        already_running = is_app_running(
                            app_key,
                            entry,
                            process_names=proc_names,
                            chrome_app_ids=chrome_app_ids,
                        )
                except Exception as exc:
                    _log_scene_warning(
                        f"Scene {scene.name!r} running check failed for {raw_app!r}: {exc}"
                    )
                if already_running:
                    skipped.append(raw_app)
                    if execute_actions:
                        logger.log_event(
                            "scene_app_skipped",
                            tier=ActionTier.TIER_1_AUTO.value,
                            detail=f"scene={scene.name!r} app={raw_app!r} reason=already_running",
                            ok=True,
                        )
                    continue

            if execute_actions:
                ok, detail, _ = _launch_app_entry(entry)
                if ok:
                    launched.append(raw_app)
                else:
                    failed.append({"app": raw_app, "reason": detail})
                    logger.log_event(
                        "scene_app_failed",
                        tier=ActionTier.TIER_1_AUTO.value,
                        detail=f"scene={scene.name!r} app={raw_app!r} error={detail}",
                        ok=False,
                    )
            else:
                argv, lnk_path, build_err = _build_launch_command(entry)
                if argv or lnk_path:
                    launched.append(raw_app)
                else:
                    failed.append({"app": raw_app, "reason": build_err})
        except Exception as exc:
            failed.append({"app": raw_app, "reason": str(exc)})
            if execute_actions:
                logger.log_event(
                    "scene_app_failed",
                    tier=ActionTier.TIER_1_AUTO.value,
                    detail=f"scene={scene.name!r} app={raw_app!r} exception={exc}",
                    ok=False,
                )

    # Optional per-scene volume (omitted -> untouched).
    if scene.volume is not None and execute_actions:
        try:
            vol_ok, vol_msg, _ = set_volume(scene.volume)
            if vol_ok:
                volume_applied = scene.volume
            else:
                _log_scene_warning(
                    f"Scene {scene.name!r} volume={scene.volume} failed: {vol_msg}"
                )
        except Exception as exc:
            _log_scene_warning(
                f"Scene {scene.name!r} volume={scene.volume} exception: {exc}"
            )

    reply = _format_scene_reply(scene, launched, skipped, failed)
    all_ok = len(failed) == 0 and bool(scene.apps)
    partial_failure = bool(failed) and bool(launched or skipped)

    if execute_actions:
        logger.log_event(
            "scene_executed",
            tier=ActionTier.TIER_1_AUTO.value,
            detail=(
                f"scene={scene.name!r} launched={launched!r} "
                f"skipped={skipped!r} failed={failed!r} volume={volume_applied!r}"
            ),
            ok=not failed,
            extra={
                "scene": scene.name,
                "launched": launched,
                "skipped": skipped,
                "failed": failed,
                "volume": volume_applied,
            },
        )

    return RouteResult(
        route="local",
        intent="scene_launch",
        decision=classify_tier1_action(
            "scene_launch",
            f"Activate {_format_scene_label(scene.name)}",
        ),
        response=reply,
        handled=True,
        user_text=raw_text,
        metadata={
            "scene": scene.name,
            "scene_label": _format_scene_label(scene.name),
            "apps": list(scene.apps),
            "launched": launched,
            "skipped": skipped,
            "failed": failed,
            "partial_failure": partial_failure,
            "volume": volume_applied if execute_actions else scene.volume,
            "skip_if_running": scene.skip_if_running,
            "ok": all_ok if scene.apps else False,
        },
    )


def _resolve_executable_path(exe: str) -> tuple[str | None, str]:
    """Resolves an executable path without invoking a shell."""
    target = Path(exe)
    if target.is_absolute():
        if not target.exists():
            return None, f"Executable not found: {exe}"
        return str(target), ""
    found = shutil.which(exe)
    if not found:
        return (
            None,
            f"Executable '{exe}' was not found on PATH. Set its full path in apps.json.",
        )
    return found, ""


def _build_launch_command(entry: str | dict[str, object]) -> tuple[list[str] | None, str | None, str]:
    """Builds a shell-free argv command (or folder/.lnk shell target) for an allowlisted app entry.

    Returns:
        (argv, shell_target_path, error_message)
    """
    folder_path = get_folder_entry_path(entry)
    if folder_path is not None:
        if not Path(folder_path).is_dir():
            return None, None, f"Folder not found: {folder_path}"
        return None, folder_path, ""

    uwp_uri = get_uwp_entry_uri(entry)
    if uwp_uri is not None:
        if (
            not uwp_uri.lower().startswith("shell:appsfolder\\")
            or len(uwp_uri) <= len("shell:appsfolder\\")
        ):
            return None, None, f"Invalid UWP URI: {uwp_uri}"
        explorer = shutil.which("explorer.exe") or "explorer.exe"
        return [explorer, uwp_uri], None, ""

    if isinstance(entry, str):
        resolved, err = _resolve_executable_path(entry)
        return ([resolved], None, "") if resolved else (None, None, err)

    exe = str(entry["exe"]) if "exe" in entry else None
    lnk = str(entry["lnk"]) if "lnk" in entry else None
    app_id = str(entry["app_id"]) if "app_id" in entry else None
    profile = str(entry.get("profile") or "Default")
    extra_args = (
        [str(a) for a in entry["args"]]
        if isinstance(entry.get("args"), list)
        else []
    )

    # Chrome PWA / standalone app window via chrome_proxy.exe (preferred) or .lnk fallback.
    if app_id:
        proxy = exe or _find_chrome_proxy_executable() or "chrome_proxy.exe"
        resolved, err = _resolve_executable_path(proxy)
        if resolved:
            argv = [
                resolved,
                f"--profile-directory={profile}",
                f"--app-id={app_id}",
                *extra_args,
            ]
            return argv, None, ""
        if lnk and Path(lnk).exists():
            return None, lnk, ""
        return None, None, err or f"chrome_proxy.exe not found for PWA app_id={app_id}"

    if exe:
        resolved, err = _resolve_executable_path(exe)
        if resolved:
            return [resolved, *extra_args], None, ""
        if lnk and Path(lnk).exists():
            return None, lnk, ""
        return None, None, err

    if lnk:
        if Path(lnk).exists():
            return None, lnk, ""
        return None, None, f"Shortcut not found: {lnk}"

    return None, None, "App entry has no exe, app_id, or lnk target."


def _launch_app_entry(entry: str | dict[str, object]) -> tuple[bool, str, list[str]]:
    """Launches a native executable, Chrome PWA app window, folder, UWP app, or .lnk shortcut safely."""
    folder_path = get_folder_entry_path(entry)
    if folder_path is not None:
        try:
            if not Path(folder_path).is_dir():
                return False, f"Folder not found: {folder_path}", []
            if sys.platform == "win32" and hasattr(os, "startfile"):
                os.startfile(folder_path)  # type: ignore[attr-defined]
                return True, folder_path, [folder_path]
            return False, "Opening folders is only supported on Windows.", [folder_path]
        except OSError as exc:
            return False, str(exc), [folder_path]

    uwp_uri = get_uwp_entry_uri(entry)
    if uwp_uri is not None:
        if sys.platform != "win32":
            return False, "Launching UWP apps is only supported on Windows.", [uwp_uri]
        if (
            not uwp_uri.lower().startswith("shell:appsfolder\\")
            or len(uwp_uri) <= len("shell:appsfolder\\")
        ):
            return False, f"Invalid UWP URI: {uwp_uri}", [uwp_uri]
        explorer = shutil.which("explorer.exe") or "explorer.exe"
        argv = [explorer, uwp_uri]
        try:
            subprocess.Popen(argv, shell=False)
            return True, uwp_uri, argv
        except OSError as exc:
            return False, str(exc), argv

    argv, lnk_path, err = _build_launch_command(entry)
    if argv:
        try:
            subprocess.Popen(argv, shell=False)
            return True, argv[0], argv
        except OSError as exc:
            return False, str(exc), argv
    if lnk_path:
        if sys.platform == "win32" and hasattr(os, "startfile"):
            try:
                os.startfile(lnk_path)  # type: ignore[attr-defined]
                return True, lnk_path, [lnk_path]
            except OSError as exc:
                return False, str(exc), [lnk_path]
        return False, "Launching .lnk shortcuts is only supported on Windows.", [lnk_path]
    return False, err, []


# ---------------------------------------------------------------------------
class CommandRouter:
    """Routes voice/text input to local fast-path handlers or cloud Gemini."""

    def __init__(
        self,
        *,
        on_sleep: SleepCallback | None = None,
        apps_config_path: Path | None = None,
        scenes_config_path: Path | None = None,
        execute_actions: bool = True,
        execute_urls: bool = True,
        execute_power_actions: bool = True,
        is_app_running_fn: Callable[[str, str | dict[str, object]], bool] | None = None,
    ) -> None:
        self.on_sleep = on_sleep
        self.apps_config_path = (apps_config_path or APPS_CONFIG_PATH).resolve()
        self.scenes_config_path = (scenes_config_path or SCENES_CONFIG_PATH).resolve()
        self.execute_actions = execute_actions
        self.execute_urls = execute_urls
        self.execute_power_actions = execute_power_actions
        self._is_app_running_fn = is_app_running_fn
        self._scenes: dict[str, SceneDefinition] = {}
        self._scene_alias_index: dict[str, SceneDefinition] = {}
        self._scenes_file_sig: tuple[int, int] | str | None = None
        self._reload_scenes(force=True)

    def _reload_scenes(self, *, force: bool = False) -> dict[str, SceneDefinition]:
        path = self.scenes_config_path
        try:
            st = path.stat()
            sig: tuple[int, int] | str = (st.st_mtime_ns, st.st_size)
        except OSError:
            sig = "missing"

        if not force and sig == self._scenes_file_sig:
            return self._scenes

        self._scenes_file_sig = sig
        if sig == "missing":
            _log_scene_warning(f"scenes.json missing at {path}; scenes disabled")
            self._scenes = {}
            self._scene_alias_index = {}
            return self._scenes

        try:
            loaded = load_scenes(
                path,
                apps_config_path=self.apps_config_path,
                raise_on_error=True,
            )
        except (OSError, json.JSONDecodeError, ValueError):
            # Keep last-known-good scenes on malformed reload (warning already logged).
            return self._scenes

        self._scenes = loaded
        self._scene_alias_index = _build_scene_alias_index(loaded)
        return self._scenes

    def route(
        self,
        text: str,
        *,
        on_sleep: SleepCallback | None = None,
    ) -> RouteResult:
        """Evaluates input locally before ever falling back to cloud Gemini."""
        raw = (text or "").strip()
        if not raw:
            return RouteResult(
                route="local",
                intent="empty",
                decision=classify_tier1_action("empty", "Empty input ignored."),
                response="",
                handled=True,
                user_text="",
                metadata={"raw_transcript": "", "normalized_transcript": ""},
            )

        sleep_cb = on_sleep if on_sleep is not None else self.on_sleep
        norm = normalize_transcript(raw)

        def _stamp(result: RouteResult) -> RouteResult:
            result.user_text = raw
            result.metadata.setdefault("raw_transcript", raw)
            result.metadata.setdefault("normalized_transcript", norm)
            return result

        # 0. Hard safety block (shell commands, registry, disk format, path escapes).
        blocked = classify_command_safety(raw)
        if blocked is not None:
            return _stamp(
                RouteResult(
                    route="blocked",
                    intent="blocked",
                    decision=blocked,
                    response=f"Blocked: {blocked.reason}",
                    handled=True,
                    user_text=raw,
                )
            )

        # 1. Strict exact-match local Windows power commands (before any LLM fallback).
        res = self._match_power_command(norm, norm)
        if res is not None:
            return _stamp(res)

        # 2. Time / date.
        res = self._match_time_date(norm, norm)
        if res is not None:
            return _stamp(res)

        # 3. System status (reuses tools.system_status).
        res = self._match_system_status(norm, norm)
        if res is not None:
            return _stamp(res)

        # 4. Volume & media controls.
        res = self._match_volume(norm, norm)
        if res is not None:
            return _stamp(res)
        res = self._match_media(norm, norm)
        if res is not None:
            return _stamp(res)

        # 5. Clipboard read / copy.
        res = self._match_clipboard(norm, norm)
        if res is not None:
            return _stamp(res)

        # 6. URL launches (YouTube-first, then Docs/Sheets/Slides, then web_search).
        res = self._match_urls(norm, norm)
        if res is not None:
            return _stamp(res)

        # 7. Additive workspace scenes (ahead of generic app-launch routes).
        res = self._match_scene(norm, norm)
        if res is not None:
            return _stamp(res)

        # 9. App launch via policy.py allowlist (TIER_1_AUTO for configured apps.json).
        res = self._match_app_launch(norm, norm)
        if res is not None:
            return _stamp(res)

        # 9b. Explicit read-only clipboard explanation (isolated after app/media/search routes).
        res = self._match_clipboard_explain(norm, norm)
        if res is not None:
            return _stamp(res)

        # 9c. Explicit local zero-LLM screenshot capture.
        res = self._match_screenshot(norm, norm)
        if res is not None:
            return _stamp(res)

        # 10. Unmatched general Q&A / follow-up -> Cloud Gemini.
        model = get_gemini_model()
        return _stamp(
            RouteResult(
                route="cloud_gemini",
                intent="cloud_chat",
                decision=classify_tier1_action(
                    action="cloud_chat",
                    summary=f"Route to Gemini ({model})",
                    reason="General voice Q&A / follow-up falls back to cloud Gemini.",
                ),
                response="",
                handled=False,
                model=model,
                user_text=raw,
                metadata={"model": model},
            )
        )

    def _match_power_command(self, raw: str, norm: str) -> RouteResult | None:
        matched = match_power_command(norm)
        if matched is None:
            return None

        action, matched_phrase = matched
        confirmation = _POWER_CONFIRMATIONS[action]
        intent = f"power_{action}"
        decision = classify_tier1_action(
            action=intent,
            summary=f"Windows power action: {action}",
            reason="Explicit exact-match local Windows power command.",
        )
        meta: dict[str, Any] = {
            "power_action": action,
            "matched_phrase": matched_phrase,
            "confirmation": confirmation,
        }

        if not self.execute_actions:
            meta["dry_run"] = True
            meta["ok"] = True
            return RouteResult(
                route="local",
                intent=intent,
                decision=decision,
                response=confirmation,
                handled=True,
                user_text=raw,
                metadata=meta,
            )

        if not self.execute_power_actions:
            meta["defer_to_tray"] = True
            meta["ok"] = True
            return RouteResult(
                route="local",
                intent=intent,
                decision=decision,
                response=confirmation,
                handled=True,
                user_text=raw,
                metadata=meta,
            )

        logger.log_event(
            "power_command_matched",
            tier=decision.tier.value,
            detail=f"action={action!r} matched_phrase={matched_phrase!r}",
            ok=True,
            extra={"action": action, "matched_phrase": matched_phrase},
        )
        ok, detail = execute_power_action(action)
        logger.log_event(
            "power_command_executed",
            tier=decision.tier.value,
            detail=f"action={action!r} matched_phrase={matched_phrase!r} detail={detail}",
            ok=ok,
            extra={"action": action, "matched_phrase": matched_phrase, "detail": detail},
        )
        meta["ok"] = ok
        meta["detail"] = detail
        return RouteResult(
            route="local",
            intent=intent,
            decision=decision,
            response=confirmation if ok else f"Couldn't run {action} right now.",
            handled=True,
            user_text=raw,
            metadata=meta,
        )

    def _match_time_date(self, raw: str, norm: str) -> RouteResult | None:
        lower = norm.lower()
        now = datetime.now().astimezone()

        if re.match(
            r"^(?:what(?:'s|\s+is)\s+(?:the\s+)?)?(?:current\s+)?(?:time\s+and\s+date|date\s+and\s+time)(?:\s+now)?$",
            lower,
        ):
            time_str = now.strftime("%I:%M %p").lstrip("0")
            date_str = now.strftime("%A, %B %d, %Y").replace(" 0", " ")
            return RouteResult(
                route="local",
                intent="time_date",
                decision=classify_tier1_action("time_date", "Report local time and date"),
                response=f"It's {time_str} on {date_str}.",
                handled=True,
                user_text=raw,
            )

        if re.match(
            r"^(?:what\s+time\s+is\s+it|what(?:'s|\s+is)\s+(?:the\s+)?(?:current\s+)?time|tell\s+me\s+the\s+time|time(?:\s+now)?|current\s+time)$",
            lower,
        ):
            time_str = now.strftime("%I:%M %p").lstrip("0")
            return RouteResult(
                route="local",
                intent="time",
                decision=classify_tier1_action("time", "Report local time"),
                response=f"It's {time_str}.",
                handled=True,
                user_text=raw,
            )

        if re.match(
            r"^(?:what\s+day\s+is\s+it(?:\s+today)?|what(?:'s|\s+is)\s+(?:today'?s\s+|the\s+(?:current\s+)?)?date|what\s+day\s+of\s+the\s+week(?:\s+is\s+it)?|tell\s+me\s+the\s+date|date|today'?s\s+date|today)$",
            lower,
        ):
            date_str = now.strftime("%A, %B %d, %Y").replace(" 0", " ")
            return RouteResult(
                route="local",
                intent="date",
                decision=classify_tier1_action("date", "Report local date"),
                response=f"Today is {date_str}.",
                handled=True,
                user_text=raw,
            )
        return None

    def _match_system_status(self, raw: str, norm: str) -> RouteResult | None:
        if not re.match(
            r"^(?:please\s+)?(?:check\s+|show\s+|get\s+|report\s+|give\s+me\s+)?(?:the\s+|my\s+)?"
            r"(?:system\s+status|pc\s+status|computer\s+status|status\s+report|"
            r"system\s+info|system\s+diagnostics|disk\s+space|free\s+disk(?:\s+space)?)$|"
            r"^how\s+is\s+(?:the\s+|my\s+)?(?:system|pc|computer)(?:\s+doing)?$",
            norm,
            re.IGNORECASE,
        ):
            return None

        status = tools.system_status()
        return RouteResult(
            route="local",
            intent="system_status",
            decision=classify_tier1_action("system_status", "Report local system status"),
            response=status,
            handled=True,
            user_text=raw,
        )

    def _match_volume(self, raw: str, norm: str) -> RouteResult | None:
        lower = norm.lower()

        if re.match(
            r"^(?:please\s+)?(?:unmute(?:\s+(?:the\s+)?(?:volume|audio|sound|speakers?))?|volume\s+unmute|turn\s+on\s+(?:the\s+)?sound|restore\s+sound)$",
            lower,
        ):
            ok, msg, meta = (
                mute_volume(False)
                if self.execute_actions
                else (True, "Would unmute master volume.", {})
            )
            meta["ok"] = ok
            return RouteResult(
                route="local",
                intent="volume_unmute",
                decision=classify_tier1_action("volume_unmute", "Unmute master volume"),
                response=msg,
                handled=True,
                user_text=raw,
                metadata=meta,
            )

        if re.match(
            r"^(?:please\s+)?(?:mute(?:\s+(?:the\s+)?(?:volume|audio|sound|speakers?))?|volume\s+mute|turn\s+off\s+(?:the\s+)?sound|silence\s+(?:the\s+)?(?:volume|audio|sound))$",
            lower,
        ):
            ok, msg, meta = (
                mute_volume(True)
                if self.execute_actions
                else (True, "Would mute master volume.", {})
            )
            meta["ok"] = ok
            return RouteResult(
                route="local",
                intent="volume_mute",
                decision=classify_tier1_action("volume_mute", "Mute master volume"),
                response=msg,
                handled=True,
                user_text=raw,
                metadata=meta,
            )

        set_match = re.match(
            r"^(?:please\s+)?(?:"
            r"set\s+(?:the\s+)?volume(?:\s+to)?"
            r"|volume(?:\s+to)?"
            r"|change\s+(?:the\s+)?volume\s+to"
            r"|(?:decrease|lower|reduce|drop|increase|raise|boost|bump|crank)\s+(?:the\s+)?volume\s+to"
            r"|turn\s+(?:down|up)\s+(?:the\s+)?volume\s+to"
            r"|turn\s+(?:the\s+)?volume\s+(?:down|up)\s+to"
            r")\s+(?P<pct>\d{1,3})\s*(?:%|percent)?$",
            lower,
        )
        if set_match:
            pct = max(0, min(100, int(set_match.group("pct"))))
            ok, msg, meta = (
                set_volume(pct)
                if self.execute_actions
                else (True, f"Would set volume to {pct}%.", {"volume_percent": pct})
            )
            meta["ok"] = ok
            return RouteResult(
                route="local",
                intent="volume_set",
                decision=classify_tier1_action("volume_set", f"Set master volume to {pct}%"),
                response=msg,
                handled=True,
                user_text=raw,
                metadata=meta,
            )

        up_match = re.match(
            r"^(?:please\s+)?(?:(?:turn|bump|crank)\s+up\s+(?:the\s+)?volume|"
            r"(?:turn|volume)\s+(?:the\s+)?volume\s+up|"
            r"volume\s+up|increase\s+(?:the\s+)?volume|raise\s+(?:the\s+)?volume|louder)"
            r"(?:\s+(?:by\s+)?(?P<step>\d{1,3})\s*(?:%|percent)?)?$",
            lower,
        )
        if up_match:
            step = int(up_match.group("step")) if up_match.group("step") else 10
            ok, msg, meta = (
                adjust_volume("up", step)
                if self.execute_actions
                else (True, f"Would increase volume by {step}%.", {"step": step})
            )
            meta["ok"] = ok
            return RouteResult(
                route="local",
                intent="volume_up",
                decision=classify_tier1_action("volume_up", f"Increase master volume by {step}%"),
                response=msg,
                handled=True,
                user_text=raw,
                metadata=meta,
            )

        down_match = re.match(
            r"^(?:please\s+)?(?:(?:turn|bring)\s+down\s+(?:the\s+)?volume|"
            r"(?:turn|volume)\s+(?:the\s+)?volume\s+down|"
            r"volume\s+down|decrease\s+(?:the\s+)?volume|lower\s+(?:the\s+)?volume|quieter|softer)"
            r"(?:\s+(?:by\s+)?(?P<step>\d{1,3})\s*(?:%|percent)?)?$",
            lower,
        )
        if down_match:
            step = int(down_match.group("step")) if down_match.group("step") else 10
            ok, msg, meta = (
                adjust_volume("down", step)
                if self.execute_actions
                else (True, f"Would decrease volume by {step}%.", {"step": step})
            )
            meta["ok"] = ok
            return RouteResult(
                route="local",
                intent="volume_down",
                decision=classify_tier1_action("volume_down", f"Decrease master volume by {step}%"),
                response=msg,
                handled=True,
                user_text=raw,
                metadata=meta,
            )

        return None

    def _match_media(self, raw: str, norm: str) -> RouteResult | None:
        lower = norm.lower().strip()
        target_app: str | None = None
        app_suffix = re.search(r"\s+(?:on|in)\s+(?P<app>spotify|youtube)$", lower)
        if app_suffix:
            target_app = app_suffix.group("app")
            core = lower[: app_suffix.start()].strip()
        else:
            core = lower

        media_noun = r"(?:music|video|song|track|audio|media|playback)"

        def _make_media_result(intent: str, action: str, summary: str, dry_msg: str) -> RouteResult:
            ok, msg = media_key(action) if self.execute_actions else (True, dry_msg)
            meta: dict[str, Any] = {"ok": ok, "global_media_key": True}
            if target_app:
                meta["target_app"] = target_app
                msg = (
                    f"{msg} (Global media key sent; make sure {target_app.title()} is active.)"
                )
            return RouteResult(
                route="local",
                intent=intent,
                decision=classify_tier1_action(intent, summary),
                response=msg,
                handled=True,
                user_text=raw,
                metadata=meta,
            )

        if re.match(
            rf"^(?:please\s+)?(?:"
            rf"play\s*/\s*pause|play\s+pause|toggle\s+playback"
            rf"|(?:play|resume|pause|stop)(?:\s+the)?\s+{media_noun}"
            rf"|pause|resume|play"
            rf")$",
            core,
        ):
            # Parse subject/action before dispatching the unchanged Windows media key.
            subject, media_action = _parse_media_play_pause_intent(core)
            ok, key_detail = (
                media_key("play_pause")
                if self.execute_actions
                else (True, "Would toggle media play/pause.")
            )
            logger.log_event(
                "media_play_pause",
                tier="TIER_1_AUTO",
                detail=(
                    f"toggled media player play/pause "
                    f"subject={subject!r} action={media_action!r} "
                    f"ok={ok} key_detail={key_detail!r}"
                    + (f" target_app={target_app!r}" if target_app else "")
                ),
                ok=ok,
            )
            reply = (
                _format_media_play_pause_reply(subject, media_action)
                if ok
                else key_detail
            )
            meta: dict[str, Any] = {
                "ok": ok,
                "global_media_key": True,
                "subject": subject,
                "action": media_action,
                "key_detail": key_detail,
            }
            if target_app:
                meta["target_app"] = target_app
            return RouteResult(
                route="local",
                intent="media_play_pause",
                decision=classify_tier1_action("media_play_pause", "Media play/pause key"),
                response=reply,
                handled=True,
                user_text=raw,
                metadata=meta,
            )

        if re.match(
            rf"^(?:please\s+)?(?:"
            rf"(?:play\s+(?:the\s+)?next|next|skip(?:\s+this|\s+the)?)\s+{media_noun}"
            rf"|skip\s+forward|skip|next"
            rf")$",
            core,
        ):
            return _make_media_result(
                "media_next",
                "next",
                "Media next track key",
                "Would skip to next track.",
            )

        if re.match(
            rf"^(?:please\s+)?(?:"
            rf"(?:play\s+(?:the\s+)?(?:previous|prev|last)|(?:previous|prev|last))\s+{media_noun}"
            rf"|go\s+back\s+(?:a\s+)?{media_noun}"
            rf"|previous\s+one|previous|prev"
            rf")$",
            core,
        ):
            return _make_media_result(
                "media_prev",
                "prev",
                "Media previous track key",
                "Would go to previous track.",
            )

        return None

    def _match_clipboard(self, raw: str, norm: str) -> RouteResult | None:
        lower = norm.lower()

        if re.match(
            r"^(?:please\s+)?(?:read|show|get|check|paste|print)\s+(?:the\s+|my\s+)?clipboard$|"
            r"^what(?:'s|\s+is)\s+(?:in|on)\s+(?:the\s+|my\s+)?clipboard$",
            lower,
        ):
            if not self.execute_actions:
                return RouteResult(
                    route="local",
                    intent="clipboard_read",
                    decision=classify_tier1_action("clipboard_read", "Read clipboard"),
                    response="Would read clipboard.",
                    handled=True,
                    user_text=raw,
                )
            ok, content = read_clipboard()
            if not ok:
                return RouteResult(
                    route="local",
                    intent="clipboard_read",
                    decision=classify_tier1_action("clipboard_read", "Read clipboard"),
                    response=content,
                    handled=True,
                    user_text=raw,
                    metadata={"ok": False},
                )
            if not content:
                reply = "Your clipboard is empty (or does not contain text)."
            elif len(content) > 500:
                reply = f"Clipboard ({len(content)} chars): {content[:500]}..."
            else:
                reply = f"Clipboard: {content}"
            return RouteResult(
                route="local",
                intent="clipboard_read",
                decision=classify_tier1_action("clipboard_read", "Read clipboard"),
                response=reply,
                handled=True,
                user_text=raw,
                metadata={"ok": True, "clipboard_text": content},
            )

        copy_patterns = (
            r"^(?:please\s+)?copy\s+to\s+(?:the\s+|my\s+)?clipboard\s*[:\-]?\s*(?P<text>.+)$",
            r"^(?:please\s+)?set\s+(?:the\s+|my\s+)?clipboard\s+(?:to\s+)?(?P<text>.+)$",
            r"^(?:please\s+)?clipboard\s+copy\s*[:\-]?\s*(?P<text>.+)$",
            r"^(?:please\s+)?copy\s+(?P<text>.+?)\s+to\s+(?:the\s+|my\s+)?clipboard$",
        )
        for pattern in copy_patterns:
            match = re.match(pattern, raw, re.IGNORECASE | re.DOTALL)
            if match:
                payload = match.group("text").strip()
                if len(payload) >= 2 and payload[0] == payload[-1] and payload[0] in {'"', "'"}:
                    payload = payload[1:-1]
                ok, msg = (
                    write_clipboard(payload)
                    if self.execute_actions
                    else (True, f"Would copy {len(payload)} chars to clipboard.")
                )
                return RouteResult(
                    route="local",
                    intent="clipboard_copy",
                    decision=classify_tier1_action(
                        "clipboard_copy",
                        f"Copy text to clipboard ({len(payload)} chars)",
                    ),
                    response=msg,
                    handled=True,
                    user_text=raw,
                    metadata={"ok": ok, "length": len(payload)},
                )

        return None

    def _match_clipboard_explain(self, raw: str, norm: str) -> RouteResult | None:
        if not _CLIPBOARD_EXPLAIN_RE.match(norm.strip()):
            return None

        if not self.execute_actions:
            return RouteResult(
                route="local",
                intent="clipboard_explain",
                decision=classify_tier1_action(
                    "clipboard_explain",
                    "Explain clipboard text (dry run)",
                ),
                response="Would read and explain clipboard text.",
                handled=True,
                user_text=raw,
                metadata={"ok": True, "dry_run": True},
            )

        ok, content = read_clipboard()
        if not ok:
            logger.log_event(
                "clipboard_explain_read_failed",
                tier="TIER_1_AUTO",
                detail=f"error={logger.redact_secrets(str(content))}",
                ok=False,
            )
            return RouteResult(
                route="local",
                intent="clipboard_explain_empty",
                decision=classify_tier1_action(
                    "clipboard_explain",
                    "Read clipboard for explanation",
                ),
                response="I couldn't read your clipboard right now.",
                handled=True,
                user_text=raw,
                metadata={"ok": False},
            )

        trimmed = (content or "").strip()
        if not trimmed:
            return RouteResult(
                route="local",
                intent="clipboard_explain_empty",
                decision=classify_tier1_action(
                    "clipboard_explain",
                    "Clipboard empty or non-text",
                ),
                response=_CLIPBOARD_EMPTY_REPLY,
                handled=True,
                user_text=raw,
                metadata={"ok": True, "empty": True},
            )

        has_secret, secret_reason = contains_sensitive_text(trimmed)
        if has_secret:
            logger.log_event(
                "clipboard_explain_blocked_secret",
                tier="TIER_1_AUTO",
                detail=f"reason={secret_reason} chars={len(trimmed)}",
                ok=False,
            )
            return RouteResult(
                route="local",
                intent="clipboard_explain_blocked",
                decision=classify_tier1_action(
                    "clipboard_explain",
                    "Blocked sensitive clipboard text",
                ),
                response=_CLIPBOARD_SECRET_REPLY,
                handled=True,
                user_text=raw,
                metadata={"ok": False, "blocked_secret": True, "reason": secret_reason},
            )

        capped, was_truncated = truncate_clipboard_text(trimmed)
        model = get_gemini_model()
        prompt = build_clipboard_explain_prompt(capped, truncated=was_truncated)
        return RouteResult(
            route="cloud_gemini",
            intent="clipboard_explain",
            decision=classify_tier1_action(
                action="clipboard_explain",
                summary=f"Explain clipboard text via Gemini ({model})",
                reason="Explicit read-only clipboard explanation request.",
            ),
            response="",
            handled=False,
            model=model,
            user_text=raw,
            metadata={
                "model": model,
                "prompt": prompt,
                "original_chars": len(trimmed),
                "sent_chars": len(capped),
                "truncated": was_truncated,
            },
        )

    def _match_screenshot(self, raw: str, norm: str) -> RouteResult | None:
        if not _SCREENSHOT_RE.match(norm.strip()):
            return None
        return RouteResult(
            route="local",
            intent="screenshot",
            decision=classify_tier1_action(
                action="screenshot",
                summary="Capture primary monitor screenshot",
                reason="Explicit local zero-LLM screenshot request.",
            ),
            response="",
            handled=True,
            user_text=raw,
            metadata={"ok": True, "defer_to_tray": True},
        )

    def _match_urls(self, raw: str, norm: str) -> RouteResult | None:
        # Evaluate YouTube FIRST (before generic "open chrome" or web_search rules).
        approved_apps = load_approved_apps(self.apps_config_path)
        chrome_profile = get_chrome_profile(self.apps_config_path)
        chrome_bin = _find_chrome_executable(self.apps_config_path) or DEFAULT_CHROME_EXE

        def _launch_chrome_url(url: str) -> tuple[bool, str, list[str]]:
            if self.execute_actions and self.execute_urls:
                return _open_url(
                    url,
                    profile=chrome_profile,
                    config_path=self.apps_config_path,
                )
            return (
                True,
                "deferred" if (self.execute_actions and not self.execute_urls) else "dry_run",
                [chrome_bin, f"--profile-directory={chrome_profile}", url],
            )

        def _build_youtube_pwa_launch(
            url: str,
        ) -> tuple[list[str] | None, dict[str, Any], str]:
            """Builds YouTube PWA argv from apps.json, or returns (None, {}, reason)."""
            yt_entry = approved_apps.get("youtube")
            if not isinstance(yt_entry, dict):
                return None, {}, "missing or malformed 'youtube' PWA entry in apps.json"

            app_id = str(yt_entry.get("app_id") or "").strip()
            if not app_id:
                return None, {}, "'youtube' entry in apps.json is missing app_id"

            decision = classify_app_launch("youtube", approved_apps)
            if decision.is_blocked:
                return None, {}, f"'youtube' entry rejected by policy: {decision.reason}"

            profile = str(yt_entry.get("profile") or DEFAULT_CHROME_PROFILE).strip() or DEFAULT_CHROME_PROFILE
            raw_exe = str(yt_entry.get("exe") or "").strip()
            proxy = raw_exe or _find_chrome_proxy_executable() or "chrome_proxy.exe"
            resolved_proxy, resolve_err = _resolve_executable_path(proxy)
            if not resolved_proxy:
                return None, {}, resolve_err or f"YouTube PWA executable not found: {proxy}"

            argv = [
                resolved_proxy,
                f"--profile-directory={profile}",
                f"--app-id={app_id}",
                url,
            ]
            pwa_meta = {
                "is_pwa": True,
                "profile": profile,
                "app_id": app_id,
                "pwa_exe": resolved_proxy,
            }
            return argv, pwa_meta, ""

        def _log_youtube_pwa_fallback(reason: str) -> None:
            try:
                logger.log_event(
                    "youtube_pwa_fallback",
                    tier=ActionTier.TIER_1_AUTO.value,
                    detail=f"reason={reason}; falling back to browser launch",
                    ok=False,
                )
            except Exception:
                pass

        # 1. YouTube search / play (highest priority among URL/browser rules).
        yt_match = re.match(
            r"^(?:(?:open|launch|start)\s+)?youtube\s+(?:and\s+)?(?:play|put\s+on|search(?:\s+for)?|find|look\s+up)\s+(?P<q_yt0>.+)$"
            r"|^(?:(?:open|launch|start)\s+)?(?:google\s+)?chrome\s+(?:and\s+)?(?:play|put\s+on|search(?:\s+for)?|find|look\s+up)\s+(?P<q_yt1>.+?)\s+on\s+youtube$"
            r"|^(?:(?:open|launch|start)\s+)?(?:google\s+)?chrome\s+(?:and\s+)?(?:search\s+youtube\s+for|youtube(?:\s+play|\s+search)?)\s+(?P<q_yt2>.+)$"
            r"|^(?:play|put\s+on|search|find|look\s+up)\s+(?P<q_yt3>.+?)\s+on\s+youtube$"
            r"|^(?:search\s+youtube\s+for|youtube\s+search(?:\s+for)?|youtube\s+play|youtube|find\s+on\s+youtube)\s+(?P<q_yt4>.+)$"
            r"|^.*?\byoutube\b.*?\b(?:play|put\s+on)\s+(?P<q_yt5>.+)$",
            norm,
            re.IGNORECASE,
        )
        if yt_match:
            query = (
                yt_match.group("q_yt0")
                or yt_match.group("q_yt1")
                or yt_match.group("q_yt2")
                or yt_match.group("q_yt3")
                or yt_match.group("q_yt4")
                or yt_match.group("q_yt5")
                or ""
            ).strip()
            if query:
                url = f"https://www.youtube.com/results?search_query={urllib.parse.quote_plus(query)}"
                pwa_argv, pwa_meta, pwa_err = _build_youtube_pwa_launch(url)
                meta: dict[str, Any] = {
                    "url": url,
                    "query": query,
                    "chrome_exe": chrome_bin,
                }
                if pwa_argv is not None:
                    if self.execute_actions and self.execute_urls:
                        try:
                            subprocess.Popen(pwa_argv, shell=False)
                            ok, browser, argv = True, "youtube_pwa", pwa_argv
                        except OSError as exc:
                            _log_youtube_pwa_fallback(f"PWA launch failed: {exc}")
                            ok, browser, argv = _launch_chrome_url(url)
                            meta["fallback_reason"] = str(exc)
                            pwa_meta = {"is_pwa": False, "profile": chrome_profile}
                    else:
                        ok = True
                        browser = (
                            "deferred"
                            if (self.execute_actions and not self.execute_urls)
                            else "dry_run"
                        )
                        argv = pwa_argv
                    meta.update(pwa_meta)
                    meta["browser"] = browser
                    meta["argv"] = argv
                    meta["ok"] = ok
                else:
                    _log_youtube_pwa_fallback(pwa_err)
                    ok, browser, argv = _launch_chrome_url(url)
                    meta.update(
                        {
                            "is_pwa": False,
                            "fallback_reason": pwa_err,
                            "browser": browser,
                            "profile": chrome_profile,
                            "argv": argv,
                            "ok": ok,
                        }
                    )
                return RouteResult(
                    route="local",
                    intent="youtube_search",
                    decision=classify_tier1_action(
                        "youtube_search",
                        f"YouTube search: {query}",
                        target_path=url,
                    ),
                    response=(
                        f"Searching YouTube for {query}."
                        if ok
                        else f"Could not open YouTube search: {browser}"
                    ),
                    handled=True,
                    user_text=raw,
                    metadata=meta,
                )

        # 2. Google Docs / Sheets / Slides (prefer standalone PWA app window when in apps.json).
        workspace_urls = (
            (
                "google_docs",
                "docs",
                "Google Docs",
                r"^(?:(?P<new>new|create)\s+)?(?:open\s+)?(?:a\s+)?google\s+docs?(?:\s+document)?$|^open\s+docs$",
                "https://docs.google.com/document/u/0/",
                "https://docs.google.com/document/create",
            ),
            (
                "google_sheets",
                "sheets",
                "Google Sheets",
                r"^(?:(?P<new>new|create)\s+)?(?:open\s+)?(?:a\s+)?google\s+sheets?(?:\s+spreadsheet)?$|^open\s+sheets$",
                "https://docs.google.com/spreadsheets/u/0/",
                "https://docs.google.com/spreadsheets/create",
            ),
            (
                "google_slides",
                "slides",
                "Google Slides",
                r"^(?:(?P<new>new|create)\s+)?(?:open\s+)?(?:a\s+)?google\s+slides?(?:\s+presentation)?$|^open\s+slides$",
                "https://docs.google.com/presentation/u/0/",
                "https://docs.google.com/presentation/create",
            ),
        )
        for intent, app_key, label, pattern, home_url, create_url in workspace_urls:
            match = re.match(pattern, norm, re.IGNORECASE)
            if match:
                is_new = bool(match.groupdict().get("new"))
                if not is_new and isinstance(approved_apps.get(app_key), dict):
                    return self._launch_allowlisted_or_confirm(raw, app_key, approved_apps)
                url = create_url if is_new else home_url
                ok, browser, argv = _launch_chrome_url(url)
                return RouteResult(
                    route="local",
                    intent=intent,
                    decision=classify_tier1_action(intent, f"Open {label}", target_path=url),
                    response=(
                        f"Opening {label}."
                        if ok
                        else f"Could not open {label}: {browser}"
                    ),
                    handled=True,
                    user_text=raw,
                    metadata={
                        "url": url,
                        "browser": browser,
                        "profile": chrome_profile,
                        "chrome_exe": chrome_bin,
                        "argv": argv,
                        "ok": ok,
                    },
                )

        # 3. Web search (TIER_1_AUTO, tolerates clipped "open" like "chrome and search <q>" or "search <q>").
        g_match = re.match(
            r"^(?:(?:open|launch|start)\s+)?(?:google\s+)?chrome\s+(?:and\s+)?(?:search(?:\s+google|\s+the\s+web)?(?:\s+for)?|google|look\s+up)\s+(?P<q0>.+)$"
            r"|^(?:search|find|look\s+up)\s+(?P<q2>.+?)\s+on\s+google$"
            r"|^(?:search\s+(?:google|the\s+web)\s+for|google\s+search(?:\s+for)?|google|search\s+for|look\s+up)\s+(?P<q>.+)$"
            r"|^search\s+(?P<q3>.+)$",
            norm,
            re.IGNORECASE,
        )
        if g_match:
            query = (
                g_match.group("q0")
                or g_match.group("q2")
                or g_match.group("q")
                or g_match.group("q3")
                or ""
            ).strip()
            if query:
                url = f"https://www.google.com/search?q={urllib.parse.quote_plus(query)}"
                ok, browser, argv = _launch_chrome_url(url)
                return RouteResult(
                    route="local",
                    intent="web_search",
                    decision=classify_tier1_action(
                        "web_search",
                        f"Web search: {query}",
                        target_path=url,
                    ),
                    response=(
                        f"Searching Google for {query}."
                        if ok
                        else f"Could not open Google search: {browser}"
                    ),
                    handled=True,
                    user_text=raw,
                    metadata={
                        "url": url,
                        "query": query,
                        "browser": browser,
                        "profile": chrome_profile,
                        "chrome_exe": chrome_bin,
                        "argv": argv,
                        "ok": ok,
                    },
                )

        return None

    def _match_scene(self, raw: str, norm: str) -> RouteResult | None:
        scenes = self._reload_scenes()
        if not scenes:
            return None

        norm_alias = _normalize_scene_alias(norm)
        matched_scene = self._scene_alias_index.get(norm_alias)
        if matched_scene is None:
            prefix_match = _SCENE_TRIGGER_PREFIX_RE.match(norm_alias)
            if prefix_match:
                candidate = _normalize_scene_alias(prefix_match.group("alias"))
                matched_scene = self._scene_alias_index.get(candidate)
        if matched_scene is None:
            return None

        approved = load_approved_apps(self.apps_config_path)
        return execute_scene(
            matched_scene,
            approved,
            raw_text=raw,
            execute_actions=self.execute_actions,
            is_running_fn=self._is_app_running_fn,
        )

    def _launch_allowlisted_or_confirm(
        self,
        raw: str,
        app_key: str,
        approved: dict[str, str | dict[str, object]],
        *,
        matched_alias: str | None = None,
    ) -> RouteResult:
        policy_key = app_key
        if policy_key not in approved:
            for fallback_key in _APP_KEY_FALLBACKS.get(app_key, ()):
                if fallback_key in approved:
                    policy_key = fallback_key
                    break

        decision = classify_app_launch(policy_key, approved)

        if matched_alias is not None and self.execute_actions:
            extra_log: dict[str, Any] = {
                "matched_alias": matched_alias,
                "target_key": app_key,
            }
            detail_msg = f"matched_alias={matched_alias!r} target_key={app_key!r}"
            if policy_key != app_key:
                extra_log["allowlist_key"] = policy_key
                detail_msg += f" allowlist_key={policy_key!r}"
            logger.log_event(
                "app_alias_matched",
                tier=decision.tier.value,
                detail=detail_msg,
                ok=not decision.is_blocked,
                extra=extra_log,
            )

        if decision.is_blocked:
            return RouteResult(
                route="blocked",
                intent="launch_app_blocked",
                decision=decision,
                response=f"Blocked: {decision.reason}",
                handled=True,
                user_text=raw,
            )

        # Tier 1 allowlisted launch (supports string path or structured PWA/exe/lnk dict).
        entry = approved.get(policy_key, decision.target_path or policy_key)
        display_name = _APP_DISPLAY_NAMES.get(app_key, app_key)
        argv, lnk_path, build_err = _build_launch_command(entry)
        is_pwa = isinstance(entry, dict) and bool(entry.get("app_id"))
        if self.execute_actions:
            ok, detail, launched_argv = _launch_app_entry(entry)
            if not ok:
                logger.log_event(
                    "app_launch_failed",
                    tier=decision.tier.value,
                    detail=f"app={app_key!r} policy_key={policy_key!r} error={detail}",
                    ok=False,
                )
            reply = f"Opening {display_name}." if ok else f"Could not open {display_name}: {detail}"
        else:
            ok = bool(argv or lnk_path)
            launched_argv = argv or ([lnk_path] if lnk_path else [])
            detail = launched_argv[0] if launched_argv else build_err
            reply = (
                f"Would open {display_name} ({' '.join(launched_argv)})."
                if ok
                else f"Cannot open {display_name}: {build_err}"
            )
        meta: dict[str, Any] = {
            "app_name": app_key,
            "exe": decision.target_path,
            "argv": launched_argv,
            "is_pwa": is_pwa,
            "ok": ok,
            "detail": detail,
        }
        if matched_alias is not None:
            meta["matched_alias"] = matched_alias
            meta["target_key"] = app_key
        if policy_key != app_key:
            meta["allowlist_key"] = policy_key
        if isinstance(entry, dict):
            if "profile" in entry:
                meta["profile"] = entry["profile"]
            if "app_id" in entry:
                meta["app_id"] = entry["app_id"]
        return RouteResult(
            route="local",
            intent="launch_app",
            decision=decision,
            response=reply,
            handled=True,
            user_text=raw,
            metadata=meta,
        )

    def _match_app_launch(self, raw: str, norm: str) -> RouteResult | None:
        approved = load_approved_apps(self.apps_config_path)

        match = re.match(
            r"^(?:open|launch|start|run)\s+(?P<app>.+)$",
            norm,
            re.IGNORECASE,
        )
        if match:
            raw_app = match.group("app").strip()
            # Avoid intercepting conversational phrases like "open up about your day".
            if re.match(r"^(?:up\s+about|a\s+discussion|question|mind)\b", raw_app, re.IGNORECASE):
                return None

            cleaned_app = _clean_app_alias_key(raw_app)
            app_key = _APP_ALIASES.get(cleaned_app, cleaned_app)
            matched_alias = cleaned_app if cleaned_app in _JIOHOTSTAR_ALIASES else None
            return self._launch_allowlisted_or_confirm(
                raw,
                app_key,
                approved,
                matched_alias=matched_alias,
            )

        # Clipped-"open" fallback: ONLY auto-launch exact allowlisted apps.json entries or known aliases.
        bare_cleaned = _clean_app_alias_key(norm)
        if bare_cleaned in _JIOHOTSTAR_ALIASES:
            return None
        bare_key = _APP_ALIASES.get(bare_cleaned, bare_cleaned)
        if bare_key in approved:
            return self._launch_allowlisted_or_confirm(raw, bare_key, approved)

        return None


_default_router = CommandRouter()


def route(
    text: str,
    *,
    on_sleep: SleepCallback | None = None,
    execute_actions: bool = True,
) -> RouteResult:
    """Convenience entry point using the default CommandRouter configuration."""
    if execute_actions and on_sleep is None:
        return _default_router.route(text)
    return CommandRouter(on_sleep=on_sleep, execute_actions=execute_actions).route(text)
