"""Windows system-tray controller for Jarvis (Phase 2).

Integrates:
- pystray + Pillow tray icon with dynamic state colors
- Optional global hotkey listener (keyboard or pynput, graceful fallback)
- Non-blocking push-to-talk voice turn (listen -> router -> Gemini -> speak)
- Safe shutdown with zero orphan listeners or threads
"""

from __future__ import annotations

import atexit
import ctypes
import faulthandler
import gc
import os
import queue
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import uuid
from collections import deque
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any

import logger
import router
import tools
import wakeword

PROJECT_DIR = Path(__file__).resolve().parent
WORKSPACE_DIR = PROJECT_DIR.parent
APPS_PATH = PROJECT_DIR / "apps.json"
SCENES_PATH = PROJECT_DIR / "scenes.json"
LOGS_DIR = PROJECT_DIR / "logs"
LOG_FILE_PATH = LOGS_DIR / "jarvis.log"
FAULTHANDLER_LOG_PATH = LOGS_DIR / "faulthandler.log"
MANUAL_EXIT_SENTINEL_PATH = LOGS_DIR / ".manual_exit"

_faulthandler_file: Any | None = None
_crash_hooks_installed = False


def _enable_faulthandler() -> None:
    """Enables Python faulthandler dumping native/C-level crashes to logs/faulthandler.log."""
    global _faulthandler_file
    if _faulthandler_file is not None:
        return
    try:
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        fh = FAULTHANDLER_LOG_PATH.open("a", encoding="utf-8", errors="replace", buffering=1)
        fh.write(
            f"\n=== Jarvis faulthandler enabled pid={os.getpid()} "
            f"ts={datetime.now().astimezone().isoformat()} ===\n"
        )
        fh.flush()
        faulthandler.enable(file=fh, all_threads=True)
        _faulthandler_file = fh
    except Exception:
        pass


def _flush_faulthandler() -> None:
    fh = _faulthandler_file
    if fh is not None:
        try:
            fh.flush()
        except Exception:
            pass


def _install_crash_hooks() -> None:
    """Installs sys.excepthook and threading.excepthook to record PID and tracebacks."""
    global _crash_hooks_installed
    if _crash_hooks_installed:
        return
    _crash_hooks_installed = True

    orig_sys_hook = sys.excepthook
    orig_thread_hook = getattr(threading, "excepthook", None)

    def _sys_excepthook(exc_type: Any, exc_value: Any, exc_tb: Any) -> None:
        try:
            tb_text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
            logger.log_event(
                "unhandled_exception",
                tier="TIER_1_AUTO",
                detail=(
                    f"pid={os.getpid()} thread=MainThread "
                    f"error={logger.redact_secrets(f'{exc_type.__name__}: {exc_value}')} | "
                    f"{logger.redact_secrets(tb_text)}"
                ),
                ok=False,
            )
        except Exception:
            pass
        _flush_faulthandler()
        if orig_sys_hook is not None and not isinstance(getattr(sys, "stderr", None), _NullStream):
            try:
                orig_sys_hook(exc_type, exc_value, exc_tb)
            except Exception:
                pass

    def _thread_excepthook(args: Any) -> None:
        try:
            thread_name = getattr(getattr(args, "thread", None), "name", "unknown")
            exc_type = getattr(args, "exc_type", Exception)
            exc_value = getattr(args, "exc_value", "")
            exc_tb = getattr(args, "exc_traceback", None)
            tb_text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
            logger.log_event(
                "unhandled_thread_exception",
                tier="TIER_1_AUTO",
                detail=(
                    f"pid={os.getpid()} thread={thread_name} "
                    f"error={logger.redact_secrets(f'{exc_type.__name__}: {exc_value}')} | "
                    f"{logger.redact_secrets(tb_text)}"
                ),
                ok=False,
            )
        except Exception:
            pass
        _flush_faulthandler()
        if orig_thread_hook is not None and not isinstance(getattr(sys, "stderr", None), _NullStream):
            try:
                orig_thread_hook(args)
            except Exception:
                pass

    sys.excepthook = _sys_excepthook
    if hasattr(threading, "excepthook"):
        threading.excepthook = _thread_excepthook


def _write_manual_exit_sentinel() -> None:
    """Marks the current exit as intentional so the watchdog stops instead of restarting."""
    try:
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        MANUAL_EXIT_SENTINEL_PATH.write_text(
            f"pid={os.getpid()} ts={datetime.now().astimezone().isoformat()}\n",
            encoding="utf-8",
        )
    except Exception:
        pass


def _clear_manual_exit_sentinel() -> None:
    try:
        if MANUAL_EXIT_SENTINEL_PATH.exists():
            MANUAL_EXIT_SENTINEL_PATH.unlink()
    except OSError:
        pass
ENV_PATH = PROJECT_DIR / ".env"
DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
DEFAULT_WHISPER_MODEL = "base"
DEFAULT_WHISPER_LANG = "en"
DEFAULT_WAKE_ACK_LEAD_MS = 100
DEFAULT_WAKE_ACK_TRAIL_MS = 40
_WAKE_ACK_SILENCE_THRESHOLD = 250
_WAKE_ACK_CACHE_DIR = Path(tempfile.gettempdir()) / "jarvis_wake_ack"
DEFAULT_MEMORY_TURNS = 14
DEFAULT_PILL_POS = "top_center"
DEFAULT_PILL_DONE_MS = 700
_VALID_PILL_POSITIONS: frozenset[str] = frozenset(
    {"top_center", "bottom_right", "bottom_left"}
)


def _get_bool_env(name: str, default: bool) -> bool:
    """Reads a boolean env var (1/true/yes/on vs 0/false/no/off) with fallback default."""
    raw = os.getenv(name)
    if raw is None:
        return default
    val = raw.strip().lower()
    if val in {"1", "true", "yes", "on"}:
        return True
    if val in {"0", "false", "no", "off"}:
        return False
    return default


def _get_pill_pos() -> str:
    """Reads pill position from JARVIS_PILL_POS (default: top_center)."""
    raw = (os.getenv("JARVIS_PILL_POS") or DEFAULT_PILL_POS).strip().lower().replace("-", "_")
    return raw if raw in _VALID_PILL_POSITIONS else DEFAULT_PILL_POS


def _get_pill_show_speaking() -> bool:
    """Reads JARVIS_PILL_SHOW_SPEAKING toggle (default: True)."""
    return _get_bool_env("JARVIS_PILL_SHOW_SPEAKING", True)


def _get_pill_done_ms() -> int:
    """Reads transient action pill duration from JARVIS_PILL_DONE_MS (default: 700 ms)."""
    raw = (os.getenv("JARVIS_PILL_DONE_MS") or str(DEFAULT_PILL_DONE_MS)).strip()
    try:
        val = int(raw)
    except ValueError:
        val = DEFAULT_PILL_DONE_MS
    return max(0, min(5000, val))


def _get_toast_on_speak() -> bool:
    """Reads JARVIS_TOAST_ON_SPEAK toggle (default: False to avoid duplicate toasts)."""
    return _get_bool_env("JARVIS_TOAST_ON_SPEAK", False)


def _get_chimes_enabled() -> bool:
    """Reads JARVIS_CHIMES toggle (default: True)."""
    return _get_bool_env("JARVIS_CHIMES", True)


def _get_memory_turns() -> int:
    """Reads max retained conversation turns from JARVIS_MEMORY_TURNS (default: 14, max: 20)."""
    raw = (os.getenv("JARVIS_MEMORY_TURNS") or str(DEFAULT_MEMORY_TURNS)).strip()
    try:
        val = int(raw)
    except ValueError:
        val = DEFAULT_MEMORY_TURNS
    return max(1, min(20, val))


class _NullStream:
    """Safe no-op stream for windowless pythonw.exe launches with missing stdio."""

    encoding = "utf-8"

    def write(self, _data: str) -> int:
        return 0

    def flush(self) -> None:
        return None

    def isatty(self) -> bool:
        return False


def _ensure_safe_stdio() -> None:
    """Replaces detached/None stdout/stderr handles so libraries never crash under pythonw.exe."""
    for attr in ("stdout", "stderr"):
        stream = getattr(sys, attr, None)
        if stream is None:
            setattr(sys, attr, _NullStream())
            continue
        try:
            # Verify the stream has a usable write method without touching output.
            if not callable(getattr(stream, "write", None)):
                setattr(sys, attr, _NullStream())
        except Exception:
            setattr(sys, attr, _NullStream())


def _safe_print(message: str) -> None:
    """Prints only when a valid console stream exists (safe under pythonw.exe)."""
    stream = getattr(sys, "stdout", None)
    if stream is None or isinstance(stream, _NullStream):
        return
    try:
        stream.write(f"{message}\n")
        stream.flush()
    except Exception:
        pass


_ensure_safe_stdio()

try:
    from dotenv import load_dotenv

    load_dotenv(ENV_PATH)
except ImportError:
    pass

DEFAULT_VOICE = os.getenv("JARVIS_VOICE", "en-GB-RyanNeural")
DEFAULT_HOTKEY = os.getenv("JARVIS_HOTKEY", "ctrl+alt+j")
_SINGLE_INSTANCE_MUTEX_NAME = r"Local\JarvisTrayControllerMutex"
_ERROR_ALREADY_EXISTS = 183


class _SingleInstanceLock:
    """OS-released single-instance guard using a named Win32 mutex."""

    def __init__(self, name: str = _SINGLE_INSTANCE_MUTEX_NAME) -> None:
        self.name = name
        self._handle: Any | None = None

    def acquire(self) -> bool:
        """Attempts to acquire the single-instance lock; returns False if already running."""
        if sys.platform != "win32":
            return True
        if self._handle is not None:
            return True

        kernel32 = ctypes.windll.kernel32
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        kernel32.GetLastError.argtypes = []
        kernel32.GetLastError.restype = ctypes.c_uint32
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_bool

        handle = kernel32.CreateMutexW(None, False, self.name)
        if not handle:
            return False
        if kernel32.GetLastError() == _ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(handle)
            return False
        self._handle = handle
        return True

    def release(self) -> None:
        """Releases the mutex handle cleanly on shutdown."""
        handle = self._handle
        self._handle = None
        if handle is not None and sys.platform == "win32":
            try:
                ctypes.windll.kernel32.CloseHandle(handle)
            except Exception:
                pass


def _get_whisper_model_name() -> str:
    """Returns configured Whisper model from WHISPER_MODEL env var (default: 'base')."""
    value = (os.getenv("WHISPER_MODEL") or DEFAULT_WHISPER_MODEL).strip()
    return value or DEFAULT_WHISPER_MODEL


def _get_whisper_language() -> str | None:
    """Returns configured Whisper language from JARVIS_WHISPER_LANG (default: 'en'; ''/'auto' -> None)."""
    raw = os.getenv("JARVIS_WHISPER_LANG")
    if raw is None:
        return DEFAULT_WHISPER_LANG
    cleaned = raw.strip().lower()
    if not cleaned or cleaned == "auto":
        return None
    return cleaned


def _get_wake_ack_lead_ms() -> int:
    """Reads leading silence margin for trimmed wake-word ack WAV (default: 100 ms for BT safety)."""
    raw = (os.getenv("JARVIS_WAKE_WORD_ACK_LEAD_MS") or str(DEFAULT_WAKE_ACK_LEAD_MS)).strip()
    try:
        val = int(raw)
    except ValueError:
        val = DEFAULT_WAKE_ACK_LEAD_MS
    return max(0, min(400, val))


def _trim_wav_silence(
    wav_path: Path,
    *,
    lead_ms: int = DEFAULT_WAKE_ACK_LEAD_MS,
    trail_ms: int = DEFAULT_WAKE_ACK_TRAIL_MS,
    threshold: int = _WAKE_ACK_SILENCE_THRESHOLD,
) -> tuple[float, float]:
    """Trims dead leading/trailing silence from a mono int16 PCM WAV, preserving safe margins."""
    import wave

    import numpy as np

    with wave.open(str(wav_path), "rb") as wf:
        channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        sr = wf.getframerate()
        raw = wf.readframes(wf.getnframes())

    if channels != 1 or sampwidth != 2 or sr <= 0 or not raw:
        return 0.0, 0.0

    samples = np.frombuffer(raw, dtype=np.int16)
    orig_ms = (len(samples) / sr) * 1000.0
    nz = np.where(np.abs(samples) >= threshold)[0]
    if len(nz) == 0:
        return orig_ms, orig_ms

    lead_samples = max(0, int(sr * (lead_ms / 1000.0)))
    trail_samples = max(0, int(sr * (trail_ms / 1000.0)))
    start = max(0, int(nz[0]) - lead_samples)
    end = min(len(samples), int(nz[-1]) + 1 + trail_samples)
    if start == 0 and end >= len(samples):
        return orig_ms, orig_ms

    trimmed = samples[start:end]
    new_ms = (len(trimmed) / sr) * 1000.0
    tmp_path = wav_path.with_suffix(".wav.trim.tmp")
    with wave.open(str(tmp_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(trimmed.tobytes())
    os.replace(tmp_path, wav_path)
    return orig_ms, new_ms


def _write_wav_pcm16(path: Path, audio: Any, sample_rate: int = 16000, channels: int = 1) -> None:
    """Writes mono int16 PCM frames to a WAV file using stdlib wave."""
    import wave

    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)  # int16 = 2 bytes
        wf.setframerate(sample_rate)
        wf.writeframes(audio.tobytes())


class JarvisState(str, Enum):
    """Visible operating states for the system-tray controller."""

    IDLE = "Idle"
    LISTENING = "Listening"
    SPEAKING = "Speaking"
    SLEEPING = "Sleeping"


_STATE_COLORS: dict[JarvisState, tuple[str, str]] = {
    JarvisState.IDLE: ("#38BDF8", "#0F172A"),       # sky blue ring
    JarvisState.LISTENING: ("#22C55E", "#052E16"),  # green ring
    JarvisState.SPEAKING: ("#F59E0B", "#451A03"),   # amber ring
    JarvisState.SLEEPING: ("#64748B", "#1E293B"),   # muted slate ring
}

_STATE_TOOLTIPS: dict[JarvisState, str] = {
    JarvisState.IDLE: "Jarvis — Idle (Ready)",
    JarvisState.LISTENING: "Jarvis — Listening...",
    JarvisState.SPEAKING: "Jarvis — Speaking...",
    JarvisState.SLEEPING: "Jarvis — Sleeping",
}

_LISTEN_START_CHIME: tuple[tuple[int, int], ...] = (
    (660, 100),  # E5
    (990, 110),  # B5 (210 ms ascending two-tone chime)
)
_LISTEN_STOP_CHIME: tuple[tuple[int, int], ...] = (
    (784, 100),  # G5
    (523, 110),  # C5 (210 ms descending two-tone chime)
)

_CHIME_SAMPLE_RATE = 16000
_CHIME_LEAD_IN_MS = 120  # Silent lead-in wakes Bluetooth earbuds before the first tone.
_CHIME_CACHE_DIR = Path(tempfile.gettempdir()) / "jarvis_chimes"
_chime_cache_lock = threading.Lock()
_chime_wav_cache: dict[tuple[tuple[int, int], ...], Path] = {}

_NO_SPEECH_TIMEOUT_SEC = 2.2
_SILENCE_CLIP_RMS_MIN = 180.0
_SILENCE_CLIP_PEAK_MIN = 900.0
_LOW_ENERGY_HALLUCINATION_RMS = 500.0
_LOW_ENERGY_HALLUCINATIONS: frozenset[str] = frozenset(
    {
        "thank you",
        "thanks",
        "thank you for watching",
        "thanks for watching",
        "okay",
        "ok",
        "understood",
        "you",
    }
)

# Win32 PlaySoundW flags.
_SND_SYNC = 0x0000
_SND_NODEFAULT = 0x0002
_SND_FILENAME = 0x00020000


def _synthesize_chime_pcm16(
    notes: tuple[tuple[int, int], ...],
    sample_rate: int = _CHIME_SAMPLE_RATE,
    amplitude: float = 0.45,
    lead_in_ms: int = _CHIME_LEAD_IN_MS,
) -> bytes:
    """Synthesizes mono 16-bit PCM sine notes with silent lead-in padding for BT earbuds."""
    import math
    import struct

    lead_in_samples = max(0, int(sample_rate * (lead_in_ms / 1000.0)))
    samples: list[int] = [0] * lead_in_samples
    fade_samples = max(1, int(sample_rate * 0.008))  # 8 ms ramp per note edge
    for freq_hz, duration_ms in notes:
        total = max(1, int(sample_rate * (duration_ms / 1000.0)))
        omega = 2.0 * math.pi * float(freq_hz) / float(sample_rate)
        for i in range(total):
            env = 1.0
            if i < fade_samples:
                env = i / fade_samples
            elif i >= total - fade_samples:
                env = (total - 1 - i) / fade_samples
            val = math.sin(omega * i) * amplitude * max(0.0, env)
            samples.append(max(-32767, min(32767, int(val * 32767))))
    return struct.pack(f"<{len(samples)}h", *samples)


def _get_or_create_chime_wav(notes: tuple[tuple[int, int], ...]) -> Path:
    """Returns a cached mono 16kHz PCM WAV path with silent lead-in padding."""
    with _chime_cache_lock:
        cached = _chime_wav_cache.get(notes)
        if cached is not None and cached.exists() and cached.stat().st_size > 44:
            return cached

        import wave

        _CHIME_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        slug = "_".join(f"{int(f)}_{int(d)}" for f, d in notes)
        wav_path = _CHIME_CACHE_DIR / f"jarvis_chime_li{_CHIME_LEAD_IN_MS}_{slug}.wav"
        if not wav_path.exists() or wav_path.stat().st_size <= 44:
            pcm = _synthesize_chime_pcm16(notes)
            tmp_path = wav_path.with_suffix(".wav.tmp")
            with wave.open(str(tmp_path), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(_CHIME_SAMPLE_RATE)
                wf.writeframes(pcm)
            os.replace(tmp_path, wav_path)
        _chime_wav_cache[notes] = wav_path
        return wav_path


def _play_wav_default_output(wav_path: Path) -> bool:
    """Plays a chime WAV on the configured laptop speaker (if set) or default Windows output."""
    ok, _backend, _device = _play_chime_wav(wav_path)
    return ok


def _play_chime_wav(wav_path: Path) -> tuple[bool, str, str]:
    """Plays a chime WAV ignoring stale TTS stop flags and returns (ok, backend, device)."""
    try:
        import voice

        spec = voice.get_tts_output_device_spec()
        if spec is not None:
            _dev_idx, dev_desc = voice.resolve_output_device(spec)
            if voice.play_wav_mci(wav_path, ignore_stop=True):
                return True, "voice_routed", dev_desc
    except Exception:
        pass

    if sys.platform == "win32":
        # Primary default: WinMM MCI waveaudio with blocking "wait".
        try:
            winmm = ctypes.windll.winmm
            alias = f"jarvis_chime_{uuid.uuid4().hex[:8]}"
            buf = ctypes.create_unicode_buffer(128)
            rc = int(
                winmm.mciSendStringW(
                    f'open "{wav_path}" type waveaudio alias {alias}',
                    buf,
                    len(buf),
                    0,
                )
            )
            if rc == 0:
                try:
                    play_rc = int(
                        winmm.mciSendStringW(f"play {alias} wait", buf, len(buf), 0)
                    )
                    if play_rc == 0:
                        return True, "mci_default", "default"
                finally:
                    winmm.mciSendStringW(f"close {alias}", buf, len(buf), 0)
        except Exception:
            pass

        # Fallback 1: WinMM PlaySoundW synchronous.
        try:
            winmm = ctypes.windll.winmm
            ok = bool(
                winmm.PlaySoundW(
                    str(wav_path),
                    None,
                    _SND_FILENAME | _SND_SYNC | _SND_NODEFAULT,
                )
            )
            if ok:
                return True, "playsound", "default"
        except Exception:
            pass

    # Fallback 2: sounddevice OutputStream blocking write on default output device.
    try:
        import wave

        import numpy as np
        import sounddevice as sd

        with wave.open(str(wav_path), "rb") as wf:
            sr = wf.getframerate()
            channels = wf.getnchannels()
            frames = wf.readframes(wf.getnframes())
        audio = np.frombuffer(frames, dtype=np.int16).reshape(-1, channels)
        with sd.OutputStream(samplerate=sr, channels=channels, dtype="int16") as stream:
            stream.write(audio)
        return True, "sounddevice_default", "default"
    except Exception:
        return False, "none", "default"


def _play_chime_fallback_tone(notes: tuple[tuple[int, int], ...]) -> tuple[bool, str]:
    """Synthesizes a system beep fallback if WAV chime playback fails."""
    if sys.platform != "win32":
        return False, "none"
    try:
        import winsound

        for freq_hz, duration_ms in notes:
            winsound.Beep(max(37, min(32767, int(freq_hz))), max(40, int(duration_ms)))
        return True, "winsound_beep"
    except Exception:
        try:
            import winsound

            winsound.MessageBeep(winsound.MB_OK)
            return True, "winsound_messagebeep"
        except Exception:
            return False, "none"


def _play_chime(
    notes: tuple[tuple[int, int], ...],
    *,
    background: bool = False,
) -> None:
    """Plays a cached two-tone chime WAV on the resolved output device with fallback & logging."""
    if not notes or not _get_chimes_enabled():
        return

    def _play_seq() -> None:
        t0 = time.monotonic()
        wav_path: Path | None = None
        try:
            wav_path = _get_or_create_chime_wav(notes)
            if not wav_path.exists() or wav_path.stat().st_size <= 44:
                _chime_wav_cache.pop(notes, None)
                wav_path = _get_or_create_chime_wav(notes)

            ok, backend, device_desc = _play_chime_wav(wav_path)
            if not ok:
                # Try regenerating once if cached file was corrupt, else fall back to system tone.
                _chime_wav_cache.pop(notes, None)
                try:
                    if wav_path.exists():
                        wav_path.unlink()
                    wav_path = _get_or_create_chime_wav(notes)
                    ok, backend, device_desc = _play_chime_wav(wav_path)
                except Exception:
                    ok = False

            if not ok:
                ok, backend = _play_chime_fallback_tone(notes)
                device_desc = "system_fallback"

            elapsed_ms = max(0, int((time.monotonic() - t0) * 1000))
            if ok:
                logger.log_event(
                    "chime_played",
                    tier="TIER_1_AUTO",
                    detail=(
                        f"backend={backend} device={device_desc} "
                        f"file={wav_path.name} elapsed_ms={elapsed_ms}"
                    ),
                    ok=True,
                )
            else:
                logger.log_event(
                    "audio_device_error",
                    tier="TIER_1_AUTO",
                    detail=(
                        f"chime_playback_failed backend={backend} device={device_desc} "
                        f"file={wav_path.name} elapsed_ms={elapsed_ms}"
                    ),
                    ok=False,
                )
        except Exception as exc:
            logger.log_event(
                "audio_device_error",
                tier="TIER_1_AUTO",
                detail=f"chime_playback_error={logger.redact_secrets(str(exc))}",
                ok=False,
            )

    if background:
        threading.Thread(target=_play_seq, name="jarvis-chime", daemon=True).start()
    else:
        _play_seq()


_ERR_MISSING_KEY = "API key isn't set up. Check your config."
_ERR_RATE_LIMIT = "Hit a quick rate limit. Try again in a moment."
_ERR_CONNECTION = "Connection hiccup. Give me a second and try again."
_ERR_GENERIC = "Couldn't reach Gemini right now. Try again shortly."
_VOICE_ERROR_REPLIES: frozenset[str] = frozenset(
    {_ERR_MISSING_KEY, _ERR_RATE_LIMIT, _ERR_CONNECTION, _ERR_GENERIC}
)


def _format_voice_friendly_error(exc: Exception | str) -> str:
    """Maps Gemini/network/auth exceptions to short, natural spoken messages."""
    text = str(exc or "").lower()
    if any(
        tok in text
        for tok in (
            "api_key",
            "api key",
            "invalid key",
            "api_key_invalid",
            "unauthenticated",
            "permission_denied",
            "401",
            "403",
        )
    ):
        return _ERR_MISSING_KEY
    if any(
        tok in text
        for tok in (
            "429",
            "resource_exhausted",
            "resource exhausted",
            "rate limit",
            "ratelimit",
            "quota",
            "too many requests",
        )
    ):
        return _ERR_RATE_LIMIT
    if any(
        tok in text
        for tok in (
            "timeout",
            "timed out",
            "connection",
            "connecterror",
            "network",
            "dns",
            "gaierror",
            "name resolution",
            "unreachable",
            "ssl",
            "remoteprotocolerror",
            "eof occurred",
        )
    ):
        return _ERR_CONNECTION
    return _ERR_GENERIC


def _short_notification_text(
    text: str,
    *,
    intent: str = "",
    route: str = "",
    limit: int = 90,
) -> str:
    """Formats a concise single-line toast summary instead of dumping long/multi-line output."""
    if route == "blocked":
        return "Blocked by safety policy."
    if intent == "system_status":
        return "System status checked."
    if intent == "list_files":
        return "Workspace files listed."
    if intent == "search_files":
        return "Workspace search complete."
    if intent == "read_file":
        return "File read complete."

    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    first = " ".join(lines[0].split()) if lines else ""
    if not first:
        return ""
    if len(first) <= limit:
        return first
    return first[: limit - 3].rstrip() + "..."


_SYSTEM_INSTRUCTION = """You are Jarvis, a concise, practical Windows assistant.
- Keep answers short and direct, since they may be read aloud.
- Never claim an app was opened or a system action succeeded unless confirmed.
"""


def _build_state_icon(state: JarvisState, size: int = 64) -> Any:
    """Generates a clean state-colored tray icon using Pillow."""
    from PIL import Image, ImageDraw

    accent, bg = _STATE_COLORS[state]
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # Outer badge + colored status ring.
    draw.ellipse((2, 2, size - 3, size - 3), fill=bg, outline=accent, width=5)

    if state == JarvisState.SLEEPING:
        # Subtle muted horizontal bar for sleeping state.
        y = size // 2
        draw.line((18, y, size - 18, y), fill=accent, width=5)
    elif state == JarvisState.LISTENING:
        # Three active voice bars (taller center bar).
        bars = ((20, 26, 26, 38), (29, 16, 35, 48), (38, 26, 44, 38))
        for box in bars:
            draw.rounded_rectangle(box, radius=3, fill=accent)
    elif state == JarvisState.SPEAKING:
        # Wide audio bars to indicate output speech.
        bars = ((16, 24, 21, 40), (24, 15, 29, 49), (33, 20, 38, 44), (42, 26, 47, 38))
        for box in bars:
            draw.rounded_rectangle(box, radius=2, fill=accent)
    else:
        # Idle: clean centered core dot.
        draw.ellipse((21, 21, size - 21, size - 21), fill=accent)

    return img


def _load_or_create_icon(state: JarvisState) -> Any:
    """Generates a state-colored tray icon with Pillow."""
    return _build_state_icon(state)


def _looks_like_low_confidence_stt(text: str) -> tuple[bool, str]:
    """Detects obviously garbled, non-English, or clipped noise transcripts before Gemini."""
    cleaned = (text or "").strip()
    if not cleaned:
        return True, "empty"

    alpha_chars = [ch for ch in cleaned if ch.isalpha()]
    if not alpha_chars:
        return True, "no_alpha"

    ascii_alpha = sum(1 for ch in alpha_chars if "a" <= ch.lower() <= "z")
    if (ascii_alpha / len(alpha_chars)) < 0.75:
        return True, "non_english_script"

    words = re.findall(r"[A-Za-z']+", cleaned.lower())
    if not words:
        return True, "no_ascii_words"

    # Reject pure filler/stutter sequences (e.g., "uh um ah er").
    filler_noise = {"uh", "um", "ah", "er", "erm", "hmm", "hm", "mm", "oh"}
    if all(w in filler_noise for w in words):
        return True, "filler_noise"

    # Allow clear single-word greetings/questions, reject single clipped/garbage tokens.
    valid_single_words = {
        "hi", "hey", "hello", "yo", "yes", "yeah", "no", "nope",
        "ok", "okay", "thanks", "thank", "why", "who", "what",
        "when", "where", "how", "help", "repeat",
    }
    if len(words) == 1 and words[0] not in valid_single_words:
        return True, "clipped_single_word"

    return False, ""


def _open_logs_file() -> None:
    """Ensures logs/jarvis.log exists and opens it with the default Windows app."""
    logger.get_logger("jarvis")
    if not LOG_FILE_PATH.exists():
        LOG_FILE_PATH.parent.mkdir(parents=True, exist_ok=True)
        LOG_FILE_PATH.touch(exist_ok=True)

    if sys.platform == "win32" and hasattr(os, "startfile"):
        os.startfile(str(LOG_FILE_PATH))  # type: ignore[attr-defined]
    else:
        import webbrowser

        webbrowser.open(LOG_FILE_PATH.as_uri())


class _HotkeyManager:
    """Optional background-safe global hotkey listener (keyboard or pynput)."""

    def __init__(self, hotkey: str, callback: Any) -> None:
        self.hotkey = hotkey
        self.callback = callback
        self.backend: str | None = None
        self._handle: Any | None = None
        self._listener: Any | None = None

    def _to_pynput_hotkey(self, spec: str) -> str:
        tokens = [t.strip().lower() for t in spec.split("+") if t.strip()]
        special = {"ctrl", "control", "alt", "shift", "win", "super", "cmd"}
        converted = []
        for tok in tokens:
            if tok == "control":
                tok = "ctrl"
            elif tok in {"win", "super"}:
                tok = "cmd"
            converted.append(f"<{tok}>" if tok in special else tok)
        return "+".join(converted)

    def start(self) -> str | None:
        """Starts listening if keyboard or pynput is installed; returns backend name or None."""
        # Prefer `keyboard` (simple Windows global hotkeys).
        try:
            import keyboard  # type: ignore[import-not-found]

            self._handle = keyboard.add_hotkey(self.hotkey, self.callback, suppress=False)
            self.backend = "keyboard"
            logger.log_event("hotkey_registered", detail=f"backend=keyboard hotkey={self.hotkey}")
            return self.backend
        except Exception as exc:
            logger.log_event(
                "hotkey_unavailable",
                detail=f"backend=keyboard error={exc}",
                ok=False,
            )

        # Fallback: `pynput` GlobalHotKeys.
        try:
            from pynput import keyboard as pynput_kb  # type: ignore[import-not-found]

            pynput_spec = self._to_pynput_hotkey(self.hotkey)
            self._listener = pynput_kb.GlobalHotKeys({pynput_spec: self.callback})
            self._listener.daemon = True
            self._listener.start()
            self.backend = "pynput"
            logger.log_event("hotkey_registered", detail=f"backend=pynput hotkey={pynput_spec}")
            return self.backend
        except Exception as exc:
            logger.log_event(
                "hotkey_unavailable",
                detail=f"backend=pynput error={exc}",
                ok=False,
            )

        self.backend = None
        return None

    def stop(self) -> None:
        """Removes registered hotkeys and stops listener threads cleanly."""
        if self.backend == "keyboard" and self._handle is not None:
            try:
                import keyboard  # type: ignore[import-not-found]

                keyboard.remove_hotkey(self._handle)
            except Exception:
                pass
            self._handle = None

        if self.backend == "pynput" and self._listener is not None:
            try:
                self._listener.stop()
            except Exception:
                pass
            self._listener = None

        self.backend = None


_OVERLAY_ACCENT_BLUE = "#3B82F6"
_OVERLAY_BADGE_TTL_MS = 4000


def _did_watchdog_auto_restart() -> bool:
    """Checks whether the watchdog restarted Jarvis after an unexpected exit or explicit restart."""
    if (os.getenv("JARVIS_RESTARTED") or "").strip() == "1":
        return True
    if (os.getenv("JARVIS_WATCHDOG") or "").strip() != "1":
        return False
    wd_log = LOGS_DIR / "watchdog.log"
    if not wd_log.exists():
        return False
    try:
        lines = [ln.strip() for ln in wd_log.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
        if lines and "unexpected_exit" in lines[-1]:
            return True
    except OSError:
        pass
    return False

_APP_DISPLAY_NAMES: dict[str, str] = {
    "vscode": "VS Code",
    "vs code": "VS Code",
    "code": "VS Code",
    "chrome": "Chrome",
    "google chrome": "Chrome",
    "edge": "Edge",
    "firefox": "Firefox",
    "notepad": "Notepad",
    "explorer": "Explorer",
    "file explorer": "Explorer",
    "calc": "Calculator",
    "calculator": "Calculator",
    "terminal": "Terminal",
    "powershell": "PowerShell",
    "cmd": "Command Prompt",
    "spotify": "Spotify",
    "discord": "Discord",
    "slack": "Slack",
    "whatsapp": "WhatsApp",
    "jiohotstar": "JioHotstar",
    "docs": "Google Docs",
    "sheets": "Google Sheets",
    "slides": "Google Slides",
    "word": "Word",
    "excel": "Excel",
    "powerpoint": "PowerPoint",
    "outlook": "Outlook",
    "settings": "Settings",
}


def _truncate_pill_label(label: str, limit: int = 28) -> str:
    clean = " ".join((label or "").split()).strip()
    if len(clean) <= limit:
        return clean
    return clean[: limit - 3].rstrip() + "..."


def _format_action_pill_label(result: router.RouteResult) -> str | None:
    """Returns a concise pill status label for local actions/launches, or None."""
    intent = (result.intent or "").strip()
    ok = result.metadata.get("ok") is not False

    if intent == "launch_app":
        raw_app = str(result.metadata.get("app_name") or "").strip()
        if raw_app:
            display = _APP_DISPLAY_NAMES.get(raw_app.lower()) or (
                raw_app.replace("_", " ").replace("-", " ").title()
            )
            return _truncate_pill_label(
                f"Opening {display}" if ok else f"Couldn't open {display}"
            )
        return "Opening app" if ok else "Couldn't open app"

    if intent == "scene_launch":
        scene_label = str(result.metadata.get("scene_label") or "Scene").strip()
        if result.metadata.get("partial_failure"):
            return _truncate_pill_label(f"{scene_label} partial")
        return _truncate_pill_label(
            f"{scene_label} ready" if ok else f"{scene_label} failed"
        )

    if intent == "web_search":
        return "Searching Google" if ok else "Couldn't open Chrome"
    if intent == "youtube_search":
        return "Searching YouTube" if ok else "Couldn't open Chrome"

    workspace_labels = {
        "google_docs": "Google Docs",
        "google_sheets": "Google Sheets",
        "google_slides": "Google Slides",
    }
    if intent in workspace_labels:
        name = workspace_labels[intent]
        return f"Opening {name}" if ok else f"Couldn't open {name}"

    simple_labels = {
        "volume_up": "Volume up",
        "volume_down": "Volume down",
        "volume_mute": "Muted",
        "volume_unmute": "Unmuted",
        "volume_set": "Volume set",
        "clipboard_copy": "Copied",
    }
    return simple_labels.get(intent)


def _get_overlay_position(
    width: int,
    height: int,
    pos: str | None = None,
    margin_x: int = 18,
    margin_y: int = 16,
    margin_top: int = 14,
) -> tuple[int, int]:
    """Computes pill coordinates within the Windows work area (default: top_center)."""
    resolved = (pos or _get_pill_pos()).strip().lower().replace("-", "_")
    if resolved not in _VALID_PILL_POSITIONS:
        resolved = DEFAULT_PILL_POS

    if sys.platform == "win32":
        try:
            class _RECT(ctypes.Structure):
                _fields_ = [
                    ("left", ctypes.c_long),
                    ("top", ctypes.c_long),
                    ("right", ctypes.c_long),
                    ("bottom", ctypes.c_long),
                ]

            rect = _RECT()
            # SPI_GETWORKAREA = 0x0030 excludes the taskbar.
            if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):
                if resolved == "bottom_right":
                    return max(rect.left, rect.right - width - margin_x), max(
                        rect.top, rect.bottom - height - margin_y
                    )
                if resolved == "bottom_left":
                    return rect.left + margin_x, max(rect.top, rect.bottom - height - margin_y)
                # top_center
                work_w = max(0, rect.right - rect.left)
                return rect.left + max(0, (work_w - width) // 2), rect.top + margin_top
        except Exception:
            pass
    return 100, 14 if resolved == "top_center" else 100


def _apply_clickthrough_noactivate(win: Any, x: int, y: int, width: int, height: int) -> int | None:
    """Applies Win32 topmost, click-through, no-activate, toolwindow styles to a Tk window."""
    if sys.platform != "win32":
        return None
    try:
        user32 = ctypes.windll.user32
        win.update_idletasks()
        inner_hwnd = int(win.winfo_id())
        hwnd = int(user32.GetParent(inner_hwnd)) or inner_hwnd

        gwl_exstyle = -20
        ws_ex_layered = 0x00080000
        ws_ex_transparent = 0x00000020
        ws_ex_noactivate = 0x08000000
        ws_ex_toolwindow = 0x00000080
        ws_ex_topmost = 0x00000008

        get_long = getattr(user32, "GetWindowLongPtrW", user32.GetWindowLongW)
        set_long = getattr(user32, "SetWindowLongPtrW", user32.SetWindowLongW)
        get_long.argtypes = [ctypes.c_void_p, ctypes.c_int]
        get_long.restype = ctypes.c_ssize_t
        set_long.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
        set_long.restype = ctypes.c_ssize_t

        ex_style = int(get_long(hwnd, gwl_exstyle))
        new_style = (
            ex_style
            | ws_ex_layered
            | ws_ex_transparent
            | ws_ex_noactivate
            | ws_ex_toolwindow
            | ws_ex_topmost
        )
        set_long(hwnd, gwl_exstyle, new_style)

        hwnd_topmost = ctypes.c_void_p(-1)
        swp_noactivate = 0x0010
        user32.SetWindowPos(
            hwnd,
            hwnd_topmost,
            int(x),
            int(y),
            int(width),
            int(height),
            swp_noactivate,
        )
        return hwnd
    except Exception:
        return None


def _draw_rounded_capsule(
    canvas: Any,
    x1: int,
    y1: int,
    x2: int,
    y2: int,
    *,
    fill: str,
    outline: str,
    border: int = 1,
    tag: str = "capsule",
) -> None:
    """Draws a symmetrical rounded capsule with a crisp outer border on a Tk Canvas."""
    h = max(2, y2 - y1)
    r = h // 2
    if border > 0 and outline:
        canvas.create_oval(x1, y1, x1 + h, y2, fill=outline, outline="", tags=(tag,))
        canvas.create_oval(x2 - h, y1, x2, y2, fill=outline, outline="", tags=(tag,))
        if x2 - r > x1 + r:
            canvas.create_rectangle(x1 + r, y1, x2 - r, y2, fill=outline, outline="", tags=(tag,))
        x1 += border
        y1 += border
        x2 -= border
        y2 -= border
        h = max(2, y2 - y1)
        r = h // 2
    canvas.create_oval(x1, y1, x1 + h, y2, fill=fill, outline="", tags=(tag,))
    canvas.create_oval(x2 - h, y1, x2, y2, fill=fill, outline="", tags=(tag,))
    if x2 - r > x1 + r:
        canvas.create_rectangle(x1 + r, y1, x2 - r, y2, fill=fill, outline="", tags=(tag,))


class _CornerStatusOverlay:
    """Thread-safe, click-through, non-activating 32-bit premultiplied BGRA capsule overlay.

    Uses Win32 UpdateLayeredWindow + Pillow 4x supersampling on its own daemon thread so:
    - Hotkey, Whisper, Piper, and Gemini threads never block on drawing or Win32 calls.
    - Static pill chrome (shadow, shell, border, rail, text, badge) is cached once.
    - Animations redraw only the tiny waveform patch (<1% steady CPU).
    - Zero Tk/tcl86t.dll objects are owned by the overlay.
    """

    _FILL_RGB = (24, 27, 34)             # #181B22
    _BORDER_IDLE_RGB = (44, 51, 64)      # #2C3340
    _BORDER_ACTIVE_RGB = (45, 86, 163)   # #2D56A3
    _BORDER_FALLBACK_RGB = (107, 78, 30) # #6B4E1E
    _BORDER_RESTART_RGB = (45, 61, 89)   # #2D3D59
    _RAIL_ACTIVE_RGB = (59, 130, 246)    # #3B82F6
    _RAIL_IDLE_RGB = (199, 192, 179)     # #C7C0B3
    _RAIL_FALLBACK_RGB = (201, 138, 46)  # #C98A2E
    _RAIL_RESTART_RGB = (91, 141, 239)   # #5B8DEF
    _MICRO_RGB = (130, 139, 154)         # #828B9A
    _TEXT_SAND_RGB = (234, 228, 215)     # #EAE4D7
    _SAND_DIM_RGB = (167, 160, 146)      # #A7A092
    _BLUE_BRIGHT_RGB = (96, 165, 250)    # #60A5FA
    _BLUE_LIGHT_RGB = (147, 197, 253)    # #93C5FD
    _BLUE_DIM_RGB = (43, 74, 134)        # #2B4A86
    _AMBER_BG_RGB = (42, 34, 21)         # #2A2215 (flat, borderless)
    _AMBER_TEXT_RGB = (212, 155, 67)     # #D49B43
    _RESTART_BG_RGB = (29, 43, 66)       # #1D2B42 (flat, borderless)
    _RESTART_TEXT_RGB = (127, 167, 232)  # #7FA7E8

    _BASE_HEIGHT = 46
    _BASE_MIN_WIDTH = 168
    _BASE_MAX_WIDTH = 304
    _SHADOW_PAD = 8
    _MAX_BASE_CACHE = 16

    def __init__(self) -> None:
        self._queue: queue.SimpleQueue[tuple[str, dict[str, Any]]] = queue.SimpleQueue()
        self._thread: threading.Thread | None = None
        self._start_lock = threading.Lock()
        self._stopped = False

    def start(self) -> None:
        with self._start_lock:
            if self._stopped or (self._thread is not None and self._thread.is_alive()):
                return
            self._thread = threading.Thread(
                target=self._ui_loop,
                name="jarvis-overlay-ui",
                daemon=True,
            )
            self._thread.start()

    def show(
        self,
        label: str,
        dot_color: str = _OVERLAY_ACCENT_BLUE,
        *,
        mode: str = "static",
        hold_ms: int = 0,
    ) -> None:
        if self._stopped:
            return
        self._queue.put(
            (
                "show",
                {
                    "label": _truncate_pill_label(label, limit=34),
                    "dot_color": dot_color,
                    "mode": mode,
                    "hold_ms": max(0, int(hold_ms)),
                },
            )
        )

    def show_badge(self, badge: str, ttl_ms: int = _OVERLAY_BADGE_TTL_MS) -> None:
        """Displays a compact auto-clearing Telemetry Rail badge (e.g. FALLBACK, RESTARTED)."""
        clean_badge = (badge or "").strip().upper()
        if self._stopped or not clean_badge:
            return
        self._queue.put(
            (
                "badge",
                {
                    "badge": clean_badge,
                    "ttl_ms": max(500, min(15000, int(ttl_ms))),
                },
            )
        )

    def hide(
        self,
        *,
        force: bool = False,
        only_modes: set[str] | frozenset[str] | None = None,
        immediate: bool = False,
    ) -> None:
        if self._stopped:
            return
        self._queue.put(
            (
                "hide",
                {
                    "force": bool(force),
                    "only_modes": set(only_modes) if only_modes is not None else None,
                    "immediate": bool(immediate),
                },
            )
        )

    def hide_immediate(self, *, wait_timeout: float = 0.5) -> None:
        """Hides the layered window immediately on the UI thread (no fade) and awaits completion."""
        thread = self._thread
        if self._stopped or thread is None or not thread.is_alive():
            return
        done = threading.Event()
        self._queue.put(
            (
                "hide",
                {
                    "force": True,
                    "only_modes": None,
                    "immediate": True,
                    "done": done,
                },
            )
        )
        done.wait(timeout=max(0.05, float(wait_timeout)))

    def shutdown(self) -> None:
        self._stopped = True
        self._queue.put(("shutdown", {}))
        thread = self._thread
        self._thread = None
        if thread is not None and thread is not threading.current_thread() and thread.is_alive():
            thread.join(timeout=2.0)

    def _ui_loop(self) -> None:
        if sys.platform != "win32":
            return

        import math
        from ctypes import wintypes

        try:
            import numpy as np
            from PIL import Image, ImageDraw, ImageFilter, ImageFont
        except Exception as exc:
            logger.log_event("overlay_unavailable", detail=str(exc), ok=False)
            return

        # Enable Per-Monitor V2 DPI awareness for crisp text/border scaling.
        user32 = ctypes.windll.user32
        gdi32 = ctypes.windll.gdi32
        kernel32 = ctypes.windll.kernel32

        try:
            user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
            user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
            user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        except Exception:
            try:
                user32.SetProcessDPIAware()
            except Exception:
                pass

        scale = 1.0
        try:
            user32.GetDpiForSystem.argtypes = []
            user32.GetDpiForSystem.restype = wintypes.UINT
            dpi = float(user32.GetDpiForSystem())
            if dpi > 0:
                scale = max(1.0, min(2.5, dpi / 96.0))
        except Exception:
            scale = 1.0

        def _px(val: float) -> int:
            return max(1, int(round(val * scale)))

        pill_h = _px(self._BASE_HEIGHT)
        if pill_h % 2 == 1:
            pill_h += 1
        shadow_pad = _px(self._SHADOW_PAD)
        resample = getattr(Image, "Resampling", Image).LANCZOS

        def _load_font(candidates: tuple[str, ...], px_size: int) -> Any:
            for fp in candidates:
                if Path(fp).exists():
                    try:
                        return ImageFont.truetype(fp, max(7, px_size))
                    except Exception:
                        pass
            return ImageFont.load_default()

        micro_font_ss = _load_font((r"C:\Windows\Fonts\consola.ttf",), int(round(9.5 * scale * 4)))
        state_font_ss = _load_font(
            (r"C:\Windows\Fonts\segoeuib.ttf", r"C:\Windows\Fonts\segoeui.ttf"),
            int(round(13.0 * scale * 4)),
        )
        badge_font_ss = _load_font(
            (r"C:\Windows\Fonts\segoeuib.ttf", r"C:\Windows\Fonts\segoeui.ttf"),
            int(round(7.5 * scale * 4)),
        )

        # Win32 structs & typed API bindings (64-bit safe)
        ws_popup = 0x80000000
        ws_ex_topmost = 0x00000008
        ws_ex_transparent = 0x00000020
        ws_ex_toolwindow = 0x00000080
        ws_ex_layered = 0x00080000
        ws_ex_noactivate = 0x08000000
        sw_shownoactivate = 4
        sw_hide = 0
        ulw_alpha = 0x00000002
        ac_src_over = 0x00
        ac_src_alpha = 0x01
        bi_rgb = 0
        dib_rgb_colors = 0
        pm_remove = 0x0001

        wndproc_type = ctypes.WINFUNCTYPE(
            ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
        )

        class _POINT(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

        class _SIZE(ctypes.Structure):
            _fields_ = [("cx", ctypes.c_long), ("cy", ctypes.c_long)]

        class _BLENDFUNCTION(ctypes.Structure):
            _fields_ = [
                ("BlendOp", ctypes.c_ubyte),
                ("BlendFlags", ctypes.c_ubyte),
                ("SourceConstantAlpha", ctypes.c_ubyte),
                ("AlphaFormat", ctypes.c_ubyte),
            ]

        class _BITMAPINFOHEADER(ctypes.Structure):
            _fields_ = [
                ("biSize", wintypes.DWORD),
                ("biWidth", ctypes.c_long),
                ("biHeight", ctypes.c_long),
                ("biPlanes", wintypes.WORD),
                ("biBitCount", wintypes.WORD),
                ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD),
                ("biXPelsPerMeter", ctypes.c_long),
                ("biYPelsPerMeter", ctypes.c_long),
                ("biClrUsed", wintypes.DWORD),
                ("biClrImportant", wintypes.DWORD),
            ]

        class _BITMAPINFO(ctypes.Structure):
            _fields_ = [("bmiHeader", _BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]

        class _WNDCLASSEXW(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.UINT),
                ("style", wintypes.UINT),
                ("lpfnWndProc", wndproc_type),
                ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int),
                ("hInstance", wintypes.HINSTANCE),
                ("hIcon", wintypes.HICON),
                ("hCursor", wintypes.HANDLE),
                ("hbrBackground", wintypes.HBRUSH),
                ("lpszMenuName", wintypes.LPCWSTR),
                ("lpszClassName", wintypes.LPCWSTR),
                ("hIconSm", wintypes.HICON),
            ]

        user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        user32.DefWindowProcW.restype = ctypes.c_ssize_t
        user32.CreateWindowExW.argtypes = [
            wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p,
        ]
        user32.CreateWindowExW.restype = wintypes.HWND
        user32.UpdateLayeredWindow.argtypes = [
            wintypes.HWND, wintypes.HDC, ctypes.POINTER(_POINT), ctypes.POINTER(_SIZE),
            wintypes.HDC, ctypes.POINTER(_POINT), wintypes.COLORREF,
            ctypes.POINTER(_BLENDFUNCTION), wintypes.DWORD,
        ]
        user32.UpdateLayeredWindow.restype = wintypes.BOOL
        user32.GetDC.argtypes = [wintypes.HWND]
        user32.GetDC.restype = wintypes.HDC
        user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
        user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.DestroyWindow.argtypes = [wintypes.HWND]
        gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
        gdi32.CreateCompatibleDC.restype = wintypes.HDC
        gdi32.CreateDIBSection.argtypes = [
            wintypes.HDC, ctypes.POINTER(_BITMAPINFO), wintypes.UINT,
            ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD,
        ]
        gdi32.CreateDIBSection.restype = wintypes.HBITMAP
        gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
        gdi32.SelectObject.restype = wintypes.HGDIOBJ
        gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
        gdi32.DeleteDC.argtypes = [wintypes.HDC]

        wndproc = wndproc_type(lambda h, m, w, l: user32.DefWindowProcW(h, m, w, l))
        hinst = kernel32.GetModuleHandleW(None)
        cls_name = f"JarvisLayeredCapsule_{os.getpid()}_{id(self)}"
        wc = _WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(_WNDCLASSEXW)
        wc.lpfnWndProc = wndproc
        wc.hInstance = hinst
        wc.lpszClassName = cls_name
        if not user32.RegisterClassExW(ctypes.byref(wc)):
            logger.log_event("overlay_unavailable", detail="RegisterClassExW failed", ok=False)
            return

        ex_style = (
            ws_ex_layered
            | ws_ex_transparent
            | ws_ex_noactivate
            | ws_ex_toolwindow
            | ws_ex_topmost
        )
        hwnd = user32.CreateWindowExW(
            ex_style, cls_name, "Jarvis Overlay", ws_popup,
            0, 0, 1, 1, None, None, hinst, None,
        )
        if not hwnd:
            user32.UnregisterClassW(cls_name, hinst)
            logger.log_event("overlay_unavailable", detail="CreateWindowExW failed", ok=False)
            return

        screen_dc = user32.GetDC(None)
        mem_dc = gdi32.CreateCompatibleDC(screen_dc)
        hbmp: Any | None = None
        old_bmp: Any | None = None
        bits_ptr = ctypes.c_void_p()
        dib_size = (0, 0)

        def _rgba_to_premul_bgra(img: Any) -> Any:
            arr = np.asarray(img, dtype=np.uint16)
            alpha = arr[:, :, 3]
            out = np.empty_like(arr, dtype=np.uint8)
            out[:, :, 0] = (arr[:, :, 2] * alpha + 127) // 255
            out[:, :, 1] = (arr[:, :, 1] * alpha + 127) // 255
            out[:, :, 2] = (arr[:, :, 0] * alpha + 127) // 255
            out[:, :, 3] = arr[:, :, 3]
            return out

        def _ensure_dib(win_w: int, win_h: int) -> None:
            nonlocal hbmp, old_bmp, bits_ptr, dib_size
            if dib_size == (win_w, win_h) and hbmp is not None:
                return
            if hbmp is not None:
                if old_bmp is not None:
                    gdi32.SelectObject(mem_dc, old_bmp)
                    old_bmp = None
                gdi32.DeleteObject(hbmp)
                hbmp = None
            bmi = _BITMAPINFO()
            bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
            bmi.bmiHeader.biWidth = win_w
            bmi.bmiHeader.biHeight = -win_h  # top-down DIB
            bmi.bmiHeader.biPlanes = 1
            bmi.bmiHeader.biBitCount = 32
            bmi.bmiHeader.biCompression = bi_rgb
            bits_ptr = ctypes.c_void_p()
            hbmp = gdi32.CreateDIBSection(
                screen_dc, ctypes.byref(bmi), dib_rgb_colors, ctypes.byref(bits_ptr), None, 0
            )
            if hbmp:
                old_bmp = gdi32.SelectObject(mem_dc, hbmp)
                dib_size = (win_w, win_h)

        # Static base-layer cache: avoids re-rendering pill shell, shadow, border, and text.
        base_cache: dict[tuple[Any, ...], dict[str, Any]] = {}

        def _visual_group(mode: str, badge: str) -> str:
            if badge in {"FALLBACK", "RESTARTED"}:
                return badge.lower()
            if mode in {"listening", "speaking", "thinking"}:
                return "active"
            return "idle"

        def _fit_text_ss(draw: Any, font: Any, text: str, max_px_ss: int) -> str:
            if not text or max_px_ss <= 0:
                return ""
            if draw.textbbox((0, 0), text, font=font)[2] <= max_px_ss:
                return text
            ellipsis = "..."
            if draw.textbbox((0, 0), ellipsis, font=font)[2] >= max_px_ss:
                return ellipsis
            lo, hi = 0, len(text)
            best = ellipsis
            while lo <= hi:
                mid = (lo + hi) // 2
                cand = text[:mid].rstrip() + ellipsis
                if draw.textbbox((0, 0), cand, font=font)[2] <= max_px_ss:
                    best = cand
                    lo = mid + 1
                else:
                    hi = mid - 1
            return best

        def _build_base_layer(label: str, mode: str, badge: str) -> dict[str, Any]:
            group = _visual_group(mode, badge)
            key = (label, group, badge, pill_h)
            cached = base_cache.get(key)
            if cached is not None:
                return cached

            if group == "fallback":
                border_rgb = self._BORDER_FALLBACK_RGB
                rail_rgb = self._RAIL_FALLBACK_RGB
            elif group == "restarted":
                border_rgb = self._BORDER_RESTART_RGB
                rail_rgb = self._RAIL_RESTART_RGB
            elif group == "active":
                border_rgb = self._BORDER_ACTIVE_RGB
                rail_rgb = self._RAIL_ACTIVE_RGB
            else:
                border_rgb = self._BORDER_IDLE_RGB
                rail_rgb = self._RAIL_IDLE_RGB

            ss = 4
            probe = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
            left_pad = _px(16)
            rail_w = max(3, _px(3.8))
            rail_h = _px(22)
            gap_rail_text = _px(11)
            gap_text_cue = _px(14)
            cue_w = _px(18)
            right_pad = _px(22)

            micro_w = math.ceil(probe.textbbox((0, 0), "JARVIS", font=micro_font_ss)[2] / ss)
            badge_gap = _px(6) if badge else 0
            badge_w = 0
            b_bbox = (0, 0, 0, 0)
            if badge:
                b_bbox = probe.textbbox((0, 0), badge, font=badge_font_ss)
                badge_w = math.ceil((b_bbox[2] - b_bbox[0]) / ss) + _px(7)
            top_row_w = micro_w + badge_gap + badge_w
            state_w = math.ceil(probe.textbbox((0, 0), label, font=state_font_ss)[2] / ss)
            content_w = max(top_row_w, state_w)

            raw_w = left_pad + rail_w + gap_rail_text + content_w + gap_text_cue + cue_w + right_pad
            pill_w = max(_px(self._BASE_MIN_WIDTH), min(_px(self._BASE_MAX_WIDTH), raw_w))
            win_w = pill_w + shadow_pad * 2
            win_h = pill_h + shadow_pad * 2

            # Soft outer drop shadow (true per-pixel alpha, zero halo!)
            shadow = Image.new("RGBA", (win_w, win_h), (0, 0, 0, 0))
            sd = ImageDraw.Draw(shadow)
            sd.rounded_rectangle(
                (shadow_pad, shadow_pad + _px(2), shadow_pad + pill_w - 1, shadow_pad + pill_h - 1 + _px(2)),
                radius=pill_h // 2,
                fill=(0, 0, 0, 96),
            )
            shadow = shadow.filter(ImageFilter.GaussianBlur(radius=max(1.0, 2.8 * scale)))

            # Supersampled 4x shell + hairline border + rail + crisp text + badge
            big = Image.new("RGBA", (win_w * ss, win_h * ss), (0, 0, 0, 0))
            d = ImageDraw.Draw(big)

            bx0, by0 = shadow_pad * ss, shadow_pad * ss
            bx1, by1 = (shadow_pad + pill_w) * ss - 1, (shadow_pad + pill_h) * ss - 1
            rad = (pill_h * ss) // 2
            bw = max(ss, int(round(1.15 * scale * ss)))

            d.rounded_rectangle((bx0, by0, bx1, by1), radius=rad, fill=(*border_rgb, 235))
            d.rounded_rectangle(
                (bx0 + bw, by0 + bw, bx1 - bw, by1 - bw),
                radius=max(1, rad - bw),
                fill=(*self._FILL_RGB, 246),
            )

            rx0 = (shadow_pad + left_pad) * ss
            ry0 = by0 + ((by1 - by0 + 1 - rail_h * ss) // 2)
            d.rounded_rectangle(
                (rx0, ry0, rx0 + rail_w * ss, ry0 + rail_h * ss),
                radius=max(1, (rail_w * ss) // 2),
                fill=(*rail_rgb, 255),
            )

            tx = (shadow_pad + left_pad + rail_w + gap_rail_text) * ss
            micro_y = by0 + int(round(pill_h * ss * 0.20))
            d.text((tx, micro_y), "JARVIS", fill=(*self._MICRO_RGB, 255), font=micro_font_ss)

            cue_cx = shadow_pad + pill_w - right_pad - (cue_w // 2)
            if badge:
                m_box = d.textbbox((tx, micro_y), "JARVIS", font=micro_font_ss)
                chip_x1 = m_box[2] + _px(6) * ss
                chip_y1 = micro_y - _px(0.5) * ss
                chip_x2 = min((cue_cx - (cue_w // 2) - _px(6)) * ss, chip_x1 + badge_w * ss)
                chip_y2 = chip_y1 + (b_bbox[3] - b_bbox[1]) + _px(4) * ss
                if chip_x2 > chip_x1 + _px(12) * ss:
                    b_bg = self._AMBER_BG_RGB if badge == "FALLBACK" else self._RESTART_BG_RGB
                    b_fg = self._AMBER_TEXT_RGB if badge == "FALLBACK" else self._RESTART_TEXT_RGB
                    d.rounded_rectangle(
                        (chip_x1, chip_y1, chip_x2, chip_y2),
                        radius=_px(2.5) * ss,
                        fill=(*b_bg, 232),
                    )
                    d.text(
                        (chip_x1 + _px(3.5) * ss, chip_y1 + _px(1.5) * ss - b_bbox[1]),
                        badge,
                        fill=(*b_fg, 255),
                        font=badge_font_ss,
                    )

            max_label_ss = max(_px(40) * ss, (cue_cx - (cue_w // 2) - gap_text_cue) * ss - tx)
            fitted = _fit_text_ss(d, state_font_ss, label, max_label_ss)
            state_y = by0 + int(round(pill_h * ss * 0.45))
            d.text((tx, state_y), fitted, fill=(*self._TEXT_SAND_RGB, 255), font=state_font_ss)

            base_rgba = Image.alpha_composite(shadow, big.resize((win_w, win_h), resample=resample))

            # Patch bounding box for the right-side animated waveform/cue glyph.
            patch_half = _px(12)
            cy = shadow_pad + (pill_h // 2)
            px0 = max(0, cue_cx - patch_half)
            py0 = max(0, cy - patch_half)
            px1 = min(win_w, cue_cx + patch_half)
            py1 = min(win_h, cy + patch_half)

            entry = {
                "pill_w": pill_w,
                "win_w": win_w,
                "win_h": win_h,
                "base_rgba": base_rgba,
                "base_bgra": _rgba_to_premul_bgra(base_rgba),
                "patch_rect": (px0, py0, px1, py1),
                "cue_cx": cue_cx,
                "cue_cy": cy,
            }
            if len(base_cache) >= self._MAX_BASE_CACHE:
                base_cache.pop(next(iter(base_cache)), None)
            base_cache[key] = entry
            return entry

        def _render_cue_patch(
            entry: dict[str, Any],
            mode: str,
            badge: str,
            label: str,
            phase: float,
        ) -> Any:
            """Renders ONLY the tiny right-side waveform/cue patch at 2x supersample."""
            px0, py0, px1, py1 = entry["patch_rect"]
            pw, ph = px1 - px0, py1 - py0
            ss = 2
            patch = Image.new("RGBA", (pw * ss, ph * ss), (0, 0, 0, 0))
            d = ImageDraw.Draw(patch)
            cx = (entry["cue_cx"] - px0) * ss
            cy = (entry["cue_cy"] - py0) * ss
            sw = max(2, int(round(1.35 * scale * ss)))

            if badge == "FALLBACK":
                d.line((cx, cy - _px(4.5) * ss, cx, cy + _px(1) * ss), fill=(*self._AMBER_TEXT_RGB, 245), width=sw)
                r = max(2, _px(1.1) * ss)
                d.ellipse((cx - r, cy + _px(3.2) * ss - r, cx + r, cy + _px(3.2) * ss + r), fill=(*self._AMBER_TEXT_RGB, 245))
            elif badge == "RESTARTED":
                r = _px(4.4) * ss
                d.arc((cx - r, cy - r, cx + r, cy + r), start=45, end=315, fill=(*self._RESTART_TEXT_RGB, 240), width=sw)
                dr = max(2, int(round(1.15 * scale * ss)))
                dx, dy = cx + int(round(r * 0.65)), cy - int(round(r * 0.72))
                d.ellipse((dx - dr, dy - dr, dx + dr, dy + dr), fill=(*self._RESTART_TEXT_RGB, 240))
            elif mode in {"action", "sticky"}:
                low = label.lower()
                if low.startswith(("canceled", "couldn't", "failed", "blocked")) or "failed" in low:
                    arm = _px(3.6) * ss
                    d.line((cx - arm, cy - arm, cx + arm, cy + arm), fill=(*self._AMBER_TEXT_RGB, 240), width=sw)
                    d.line((cx - arm, cy + arm, cx + arm, cy - arm), fill=(*self._AMBER_TEXT_RGB, 240), width=sw)
                elif low.startswith(("done", "copied", "timer", "launched", "muted", "unmuted", "volume")) or "saved" in low:
                    pts = (
                        (cx - _px(4.2) * ss, cy),
                        (cx - _px(1.2) * ss, cy + _px(3.0) * ss),
                        (cx + _px(4.4) * ss, cy - _px(3.2) * ss),
                    )
                    d.line(pts, fill=(*self._TEXT_SAND_RGB, 240), width=sw, joint="curve")
                else:
                    step_x = _px(3.4) * ss
                    bar_w = max(2, int(round(1.6 * scale * ss)))
                    for idx, dx_i in enumerate((-1.5, -0.5, 0.5, 1.5)):
                        hh = int(round((2.6, 6.2, 4.3, 2.3)[idx] * 0.85 * scale * ss))
                        bx = int(round(cx + dx_i * step_x))
                        d.rounded_rectangle((bx - bar_w // 2, cy - hh, bx + (bar_w + 1) // 2, cy + hh), radius=max(1, bar_w // 2), fill=(*self._SAND_DIM_RGB, 230))
            else:
                step_x = _px(3.4) * ss
                bar_w = max(2, int(round(1.7 * scale * ss)))
                base_half = (2.6, 6.4, 4.4, 2.4)
                for idx, dx_i in enumerate((-1.5, -0.5, 0.5, 1.5)):
                    if mode == "listening":
                        wave = (math.sin(phase + idx * 0.9) + 1.0) * 0.5
                        hh = int(round(max(2.2, base_half[idx] * (0.68 + 0.45 * wave)) * scale * ss))
                        col = (*self._BLUE_BRIGHT_RGB, 255) if wave > 0.6 else (*self._RAIL_ACTIVE_RGB, 255)
                    elif mode == "speaking":
                        wave = (math.sin(phase * 1.45 + idx * 1.25) + 1.0) * 0.5
                        hh = int(round(max(2.2, base_half[idx] * (0.55 + 0.72 * wave)) * scale * ss))
                        col = (*self._BLUE_LIGHT_RGB, 255) if wave > 0.72 else ((*self._BLUE_BRIGHT_RGB, 255) if wave > 0.35 else (*self._RAIL_ACTIVE_RGB, 255))
                    elif mode == "thinking":
                        wave = (math.sin(phase * 1.15 - idx * 0.85) + 1.0) * 0.5
                        hh = int(round(max(2.2, base_half[idx] * (0.58 + 0.34 * wave)) * scale * ss))
                        col = (*self._BLUE_LIGHT_RGB, 255) if wave > 0.65 else ((*self._RAIL_ACTIVE_RGB, 255) if wave > 0.3 else (*self._BLUE_DIM_RGB, 255))
                    else:
                        hh = int(round(base_half[idx] * 0.82 * scale * ss))
                        col = (*self._SAND_DIM_RGB, 230)
                    bx = int(round(cx + dx_i * step_x))
                    d.rounded_rectangle(
                        (bx - bar_w // 2, cy - hh, bx + (bar_w + 1) // 2, cy + hh),
                        radius=max(1, bar_w // 2),
                        fill=col,
                    )

            patch_1x = patch.resize((pw, ph), resample=resample)
            base_crop = entry["base_rgba"].crop((px0, py0, px1, py1))
            composited = Image.alpha_composite(base_crop, patch_1x)
            return _rgba_to_premul_bgra(composited)

        # Runtime state on overlay owner thread
        visible = False
        alpha_byte = 255
        mode = "idle"
        label = "Listening..."
        badge = ""
        badge_only = False
        phase = 0.0
        hold_deadline: float | None = None
        badge_deadline: float | None = None
        fading = False
        next_anim_ts = 0.0
        next_fade_ts = 0.0
        cur_entry: dict[str, Any] | None = None
        frame_bgra: Any | None = None
        win_pos = (0, 0)

        def _push_layered(entry: dict[str, Any], pos: tuple[int, int], const_alpha: int) -> None:
            if frame_bgra is None or not hbmp:
                return
            _ensure_dib(entry["win_w"], entry["win_h"])
            ctypes.memmove(bits_ptr, frame_bgra.ctypes.data, frame_bgra.nbytes)
            pt_dst = _POINT(pos[0], pos[1])
            pt_src = _POINT(0, 0)
            sz = _SIZE(entry["win_w"], entry["win_h"])
            blend = _BLENDFUNCTION(ac_src_over, 0, max(0, min(255, int(const_alpha))), ac_src_alpha)
            user32.UpdateLayeredWindow(
                hwnd, screen_dc, ctypes.byref(pt_dst), ctypes.byref(sz),
                mem_dc, ctypes.byref(pt_src), 0, ctypes.byref(blend), ulw_alpha,
            )

        def _compose_full() -> None:
            nonlocal cur_entry, frame_bgra, win_pos
            entry = _build_base_layer(label, mode, badge)
            cur_entry = entry
            _ensure_dib(entry["win_w"], entry["win_h"])
            frame_bgra = entry["base_bgra"].copy()
            px0, py0, px1, py1 = entry["patch_rect"]
            frame_bgra[py0:py1, px0:px1] = _render_cue_patch(entry, mode, badge, label, phase)
            px, py = _get_overlay_position(entry["pill_w"], pill_h)
            win_pos = (px - shadow_pad, py - shadow_pad)
            _push_layered(entry, win_pos, alpha_byte)

        def _update_patch_only() -> None:
            if cur_entry is None or frame_bgra is None:
                return
            px0, py0, px1, py1 = cur_entry["patch_rect"]
            frame_bgra[py0:py1, px0:px1] = _render_cue_patch(cur_entry, mode, badge, label, phase)
            _push_layered(cur_entry, win_pos, alpha_byte)

        def _show_window_now() -> None:
            nonlocal visible, alpha_byte, fading
            fading = False
            alpha_byte = 255
            _compose_full()
            user32.ShowWindow(hwnd, sw_shownoactivate)
            visible = True

        def _hide_window_now() -> None:
            nonlocal visible, fading, mode, badge_only, hold_deadline
            user32.ShowWindow(hwnd, sw_hide)
            visible = False
            fading = False
            mode = "idle"
            badge_only = False
            hold_deadline = None

        msg = wintypes.MSG()
        last_loop_err_ts = 0.0
        try:
            running = True
            while running:
                try:
                    now = time.monotonic()
                    is_animating = visible and not fading and mode in {"listening", "speaking", "thinking"} and not badge

                    # Compute tightest sleep timeout so hidden state uses ~0% CPU.
                    wait_sec = 0.25
                    if fading:
                        wait_sec = min(wait_sec, max(0.0, next_fade_ts - now))
                    if is_animating:
                        wait_sec = min(wait_sec, max(0.0, next_anim_ts - now))
                    if hold_deadline is not None:
                        wait_sec = min(wait_sec, max(0.0, hold_deadline - now))
                    if badge_deadline is not None:
                        wait_sec = min(wait_sec, max(0.0, badge_deadline - now))

                    try:
                        cmd, payload = self._queue.get(timeout=wait_sec)
                        pending_cmds = [(cmd, payload)]
                    except queue.Empty:
                        pending_cmds = []

                    while True:
                        try:
                            pending_cmds.append(self._queue.get_nowait())
                        except queue.Empty:
                            break

                    for cmd, payload in pending_cmds:
                        if cmd == "shutdown":
                            running = False
                            break
                        if cmd == "show":
                            next_mode = str(payload.get("mode") or "static")
                            # Keep transient action confirmations (e.g. "Screenshot saved") visible
                            # during short concurrent TTS confirmations.
                            if (
                                next_mode == "speaking"
                                and mode == "action"
                                and hold_deadline is not None
                                and time.monotonic() < hold_deadline
                            ):
                                continue
                            mode = next_mode
                            label = str(payload.get("label") or "")
                            hold_ms = int(payload.get("hold_ms") or 0)
                            badge_only = False
                            hold_deadline = (time.monotonic() + hold_ms / 1000.0) if hold_ms > 0 else None
                            phase = 0.0
                            next_anim_ts = time.monotonic() + 0.06
                            _show_window_now()
                        elif cmd == "badge":
                            badge = str(payload.get("badge") or "")
                            ttl_ms = int(payload.get("ttl_ms") or _OVERLAY_BADGE_TTL_MS)
                            badge_deadline = time.monotonic() + ttl_ms / 1000.0
                            if not visible or mode in {"idle", "badge"}:
                                badge_only = True
                                mode = "badge"
                                label = "Ready" if badge == "RESTARTED" else "Local TTS"
                                hold_deadline = None
                                _show_window_now()
                            else:
                                badge_only = False
                                _compose_full()
                        elif cmd == "hide":
                            done_ev = payload.get("done")
                            if not visible:
                                if isinstance(done_ev, threading.Event):
                                    done_ev.set()
                                continue
                            force = bool(payload.get("force"))
                            immediate = bool(payload.get("immediate"))
                            only_modes = payload.get("only_modes")
                            if not force:
                                if only_modes is not None and mode not in only_modes:
                                    if isinstance(done_ev, threading.Event):
                                        done_ev.set()
                                    continue
                                if mode == "action" and hold_deadline is not None:
                                    if isinstance(done_ev, threading.Event):
                                        done_ev.set()
                                    continue
                                if mode == "badge" and badge_deadline is not None:
                                    if isinstance(done_ev, threading.Event):
                                        done_ev.set()
                                    continue
                            hold_deadline = None
                            if immediate:
                                _hide_window_now()
                                if isinstance(done_ev, threading.Event):
                                    done_ev.set()
                            else:
                                fading = True
                                next_fade_ts = time.monotonic()
                                if isinstance(done_ev, threading.Event):
                                    done_ev.set()

                    if not running:
                        break

                    # Pump Win32 messages safely (non-blocking)
                    while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, pm_remove):
                        user32.TranslateMessage(ctypes.byref(msg))
                        user32.DispatchMessageW(ctypes.byref(msg))

                    now = time.monotonic()
                    if badge_deadline is not None and now >= badge_deadline:
                        badge_deadline = None
                        badge = ""
                        if visible and badge_only and mode == "badge":
                            fading = True
                            next_fade_ts = now
                        elif visible:
                            _compose_full()
                            next_anim_ts = now + 0.06

                    if hold_deadline is not None and now >= hold_deadline:
                        hold_deadline = None
                        if visible:
                            fading = True
                            next_fade_ts = now

                    if fading and visible and now >= next_fade_ts:
                        alpha_byte = max(0, alpha_byte - 52)
                        if alpha_byte <= 4:
                            _hide_window_now()
                        else:
                            if cur_entry is not None:
                                _push_layered(cur_entry, win_pos, alpha_byte)
                            next_fade_ts = now + 0.025
                    elif visible and not fading and mode in {"listening", "speaking", "thinking"} and not badge and now >= next_anim_ts:
                        phase += 0.34 if mode == "speaking" else 0.26
                        _update_patch_only()
                        next_anim_ts = now + (0.055 if mode == "speaking" else 0.065)
                except Exception as loop_exc:
                    # Keep overlay thread alive across transient Win32/draw errors.
                    fading = False
                    now_err = time.monotonic()
                    if now_err - last_loop_err_ts >= 1.0:
                        last_loop_err_ts = now_err
                        logger.log_event(
                            "overlay_loop_error",
                            tier="TIER_1_AUTO",
                            detail=logger.redact_secrets(str(loop_exc)),
                            ok=False,
                        )
                    if not self._stopped:
                        time.sleep(0.05)
        except Exception as exc:
            logger.log_event("overlay_unavailable", detail=str(exc), ok=False)
        finally:
            base_cache.clear()
            if hbmp is not None:
                if old_bmp is not None:
                    try:
                        gdi32.SelectObject(mem_dc, old_bmp)
                    except Exception:
                        pass
                try:
                    gdi32.DeleteObject(hbmp)
                except Exception:
                    pass
            try:
                gdi32.DeleteDC(mem_dc)
            except Exception:
                pass
            try:
                user32.ReleaseDC(None, screen_dc)
            except Exception:
                pass
            try:
                user32.DestroyWindow(hwnd)
            except Exception:
                pass
            try:
                user32.UnregisterClassW(cls_name, hinst)
            except Exception:
                pass

class JarvisTrayController:
    """Coordinates system-tray UI, states, routing, speech, timers, and clean shutdown."""

    def __init__(
        self,
        *,
        hotkey: str = DEFAULT_HOTKEY,
        voice_name: str = DEFAULT_VOICE,
    ) -> None:
        self.hotkey = hotkey
        self.voice_name = voice_name

        self._state_lock = threading.Lock()
        self._state: JarvisState = JarvisState.IDLE
        self._turn_lock = threading.Lock()
        self._chat_lock = threading.Lock()
        self._shutdown_lock = threading.Lock()
        self._shutting_down = False
        self._exit_reason: str = "unexpected_exit"
        self._shutdown_logged = False
        self._atexit_logged = False

        self._shutdown_event = threading.Event()
        self._stop_listen_event = threading.Event()
        self._stop_speaking_event = threading.Event()
        self._speech_done_event = threading.Event()
        self._speech_done_event.set()
        self._is_speaking = False
        self._barge_in_lock = threading.Lock()
        self._barge_in_guard_until = 0.0
        self._barge_in_debounce_sec = 0.35
        self._barge_in_teardown_timeout_sec = 1.2

        self._instance_lock = _SingleInstanceLock()
        self._overlay = _CornerStatusOverlay()
        self._icon: Any | None = None
        self._icons_cache: dict[JarvisState, Any] = {}
        self._hotkey_mgr = _HotkeyManager(self.hotkey, self._on_hotkey)
        self._wake_word_enabled: bool = wakeword.get_wake_word_enabled()
        self._wake_word_reply: str = wakeword.get_wake_word_reply()
        self._wake_word_lock = threading.Lock()
        self._wake_word_ack_active = False
        self._pending_wake_timing: dict[str, float | int] | None = None
        self._wake_ack_cache: dict[tuple[str, str, int], Path] = {}
        self._wake_word_detector: wakeword.WakeWordDetector = wakeword.WakeWordDetector(
            on_detected=self._on_wake_word_detected
        )
        self._pending_power_action: tuple[str, str, str, str, str, bool] | None = None
        self._active_workers: set[threading.Thread] = set()
        self._workers_lock = threading.Lock()

        self._command_router = router.CommandRouter(
            on_sleep=self.enter_sleep,
            apps_config_path=APPS_PATH,
            scenes_config_path=SCENES_PATH,
            execute_urls=False,
            execute_power_actions=False,
        )
        self._gemini_client: Any | None = None
        self._gemini_chat: Any | None = None
        self._gemini_model: str = os.getenv("GEMINI_MODEL", DEFAULT_GEMINI_MODEL)
        self._max_memory_turns: int = _get_memory_turns()
        self._chat_history: deque[tuple[str, str]] = deque(
            maxlen=self._max_memory_turns * 2
        )

        # Lazy STT (Whisper) state — never imported or loaded at startup.
        self._whisper_lock = threading.Lock()
        self._whisper_model: Any | None = None
        self._whisper_model_size: str | None = None

    # ------------------------------------------------------------------
    # State management
    # ------------------------------------------------------------------

    @property
    def state(self) -> JarvisState:
        with self._state_lock:
            return self._state

    def _set_state(self, new_state: JarvisState, *, hide_overlay: bool = True) -> None:
        with self._state_lock:
            old_state = self._state
            self._state = new_state

        if old_state != new_state:
            logger.log_event(
                "state_change",
                detail=f"{old_state.value} -> {new_state.value}",
            )

        icon = self._icon
        if icon is not None:
            try:
                icon.icon = self._get_icon_image(new_state)
                icon.title = _STATE_TOOLTIPS.get(new_state, f"Jarvis — {new_state.value}")
                icon.update_menu()
            except Exception:
                pass

        if new_state == JarvisState.LISTENING:
            with self._wake_word_lock:
                wake_timing = self._pending_wake_timing
                self._pending_wake_timing = None
            if wake_timing is not None:
                pause_ms = int(wake_timing["pause_stream_ms"])
                ack_ms = int(wake_timing["ack_ms"])
                total_activation_ms = max(
                    0,
                    int((time.monotonic() - float(wake_timing["detected_ts"])) * 1000),
                )
                logger.log_event(
                    "wake_word_activation_timing",
                    tier="TIER_1_AUTO",
                    detail=(
                        f"pause_stream_ms={pause_ms} "
                        f"ack_ms={ack_ms} "
                        f"total_activation_ms={total_activation_ms}"
                    ),
                    extra={
                        "pause_stream_ms": pause_ms,
                        "ack_ms": ack_ms,
                        "total_activation_ms": total_activation_ms,
                    },
                )
            self._overlay.show("Listening...", _OVERLAY_ACCENT_BLUE, mode="listening")
        elif new_state == JarvisState.SPEAKING:
            if _get_pill_show_speaking():
                self._overlay.show("Speaking...", _OVERLAY_ACCENT_BLUE, mode="speaking")
            else:
                self._overlay.hide(only_modes={"listening", "thinking"})
        elif new_state == JarvisState.IDLE and hide_overlay:
            self._overlay.hide(only_modes={"listening", "thinking", "speaking"})
        elif new_state == JarvisState.SLEEPING and hide_overlay:
            self._overlay.hide(force=True)

        self._sync_wake_word_state()

    def _get_icon_image(self, state: JarvisState) -> Any:
        if state not in self._icons_cache:
            self._icons_cache[state] = _load_or_create_icon(state)
        return self._icons_cache[state]

    def enter_sleep(self, *, explicit: bool = True) -> None:
        """Transitions Jarvis to Sleeping when explicitly requested (lock screen or tray toggle)."""
        if self.state == JarvisState.LISTENING and not explicit:
            logger.log_event(
                "sleep_ignored",
                tier="TIER_1_AUTO",
                detail="Ignored non-explicit Listening -> Sleeping transition.",
            )
            return
        self._stop_listen_event.set()
        self.stop_speaking(log_request=False)
        self.reset_memory(reason="sleep")
        self._set_state(JarvisState.SLEEPING)
        logger.log_event("sleep_entered", tier="TIER_1_AUTO", detail="Jarvis sleeping.")

    def wake(self) -> None:
        """Transitions Jarvis from Sleeping back to Idle."""
        if self.state == JarvisState.SLEEPING:
            self._set_state(JarvisState.IDLE)
            logger.log_event("wake", tier="TIER_1_AUTO", detail="Jarvis awake.")

    def toggle_sleep(self) -> None:
        if self.state == JarvisState.SLEEPING:
            self.wake()
        else:
            self.enter_sleep()

    # ------------------------------------------------------------------
    # Worker thread tracking
    # ------------------------------------------------------------------

    def _spawn_worker(
        self, name: str, target: Any, *args: Any, **kwargs: Any
    ) -> threading.Thread | None:
        if self._shutdown_event.is_set():
            return None

        def _wrapped() -> None:
            try:
                target(*args, **kwargs)
            except Exception as exc:
                logger.log_event("worker_error", detail=f"{name}: {exc}", ok=False)
            finally:
                with self._workers_lock:
                    self._active_workers.discard(threading.current_thread())

        thread = threading.Thread(target=_wrapped, name=name, daemon=True)
        with self._workers_lock:
            self._active_workers.add(thread)
        thread.start()
        return thread

    # ------------------------------------------------------------------
    # Notifications & Speech
    # ------------------------------------------------------------------

    def _notify(self, title: str, message: str) -> None:
        icon = self._icon
        if icon is None:
            return
        short = " ".join((message or "").splitlines()).strip()
        if not short:
            return
        if len(short) > 100:
            short = short[:97].rstrip() + "..."
        try:
            icon.notify(short, title)
        except Exception:
            pass

    def stop_speaking(self, *, log_request: bool = True, hide_overlay: bool = True) -> None:
        """Immediately cancels active speech playback/synthesis and logs the cancellation."""
        was_speaking = self._is_speaking or self.state == JarvisState.SPEAKING
        self._stop_speaking_event.set()

        hook_called = False
        try:
            import voice

            for hook_name in ("request_stop", "stop", "cancel", "stop_speaking"):
                hook = getattr(voice, hook_name, None)
                if callable(hook):
                    try:
                        hook()
                        hook_called = True
                    except Exception:
                        pass
        except ImportError:
            pass

        if self.state == JarvisState.SPEAKING:
            self._set_state(JarvisState.IDLE, hide_overlay=False)
        if hide_overlay:
            self._overlay.hide(only_modes={"speaking", "thinking"})

        if log_request:
            logger.log_event(
                "stop_speaking",
                tier="TIER_1_AUTO",
                detail=f"cancelled active={was_speaking} voice_hook_called={hook_called}",
            )

    def _synthesize_chunk_cancellable(
        self,
        voice_mod: Any,
        chunk: str,
        mp3_path: Path,
    ) -> bool:
        """Runs single-chunk TTS synthesis off-thread so Stop Speaking returns immediately."""
        done = threading.Event()

        def _worker() -> None:
            try:
                voice_mod._synthesize_sync(chunk, mp3_path, self.voice_name)
            except Exception as exc:
                logger.log_event("speech_error", detail=f"synth_error={exc}", ok=False)
            finally:
                done.set()

        threading.Thread(target=_worker, name="jarvis-tts-synth", daemon=True).start()
        while not done.is_set():
            if self._stop_speaking_event.is_set() or self._shutdown_event.is_set():
                return False
            done.wait(timeout=0.025)
        return not (self._stop_speaking_event.is_set() or self._shutdown_event.is_set())

    def _speak_with_piper_cancellable(
        self,
        voice_mod: Any,
        text: str,
        *,
        on_start: Any | None = None,
        cancel_check: Any | None = None,
    ) -> bool:
        """Synthesizes via cached PiperVoice and plays WAV via MCI on active output device."""
        synth_fn = getattr(voice_mod, "synthesize_piper_wav", None)
        play_fn = getattr(voice_mod, "play_wav_mci", None)
        if not callable(synth_fn) or not callable(play_fn):
            return False

        wav_path = Path(tempfile.gettempdir()) / f"jarvis_tray_piper_{uuid.uuid4().hex}.wav"
        try:
            ok = bool(synth_fn(text, wav_path, cancel_check=cancel_check))
            if callable(cancel_check) and cancel_check():
                return True
            if not ok or not wav_path.exists() or wav_path.stat().st_size <= 44:
                return False
            played = bool(
                play_fn(
                    wav_path,
                    stop_event=self._stop_speaking_event,
                    on_start=on_start,
                )
            )
            return played or (callable(cancel_check) and bool(cancel_check()))
        except Exception as exc:
            logger.log_event(
                "tts_piper_error",
                tier="TIER_1_AUTO",
                detail=logger.redact_secrets(str(exc)),
                ok=False,
            )
            return False
        finally:
            logger.remove_file_quietly(wav_path)

    def speak_text(self, text: str, *, local: bool = False) -> None:
        """Speaks text with hybrid routing: Piper for local commands, pipelined Edge TTS for Gemini.

        Falls back cleanly between engines and degrades to silent/capsule-only if unavailable.
        """
        cleaned_input = (text or "").strip()
        if not cleaned_input or self._shutdown_event.is_set():
            return

        tts_t0 = time.monotonic()
        self._stop_speaking_event.clear()
        self._speech_done_event.clear()
        self._is_speaking = True
        prev_state = self.state
        speaking_started = False

        cancelled = False
        paths: list[Path] = []
        abort_prefetch = threading.Event()
        try:
            import voice

            clear_fn = getattr(voice, "clear_stop", None)
            if callable(clear_fn):
                clear_fn()

            spoken = voice._clean_for_speech(cleaned_input)
            if not spoken:
                return

            def _is_cancelled() -> bool:
                return (
                    self._stop_speaking_event.is_set()
                    or self._shutdown_event.is_set()
                    or bool(getattr(voice, "is_stop_requested", lambda: False)())
                )

            def _prefetch_cancelled() -> bool:
                return _is_cancelled() or abort_prefetch.is_set()

            def _mark_speaking_started() -> None:
                nonlocal speaking_started
                if speaking_started or _is_cancelled():
                    return
                speaking_started = True
                logger.log_event(
                    "tts_first_chunk_timing",
                    tier="TIER_1_AUTO",
                    detail=f"elapsed_ms={int((time.monotonic() - tts_t0) * 1000)}",
                )
                if prev_state != JarvisState.SLEEPING:
                    self._set_state(JarvisState.SPEAKING)

            engine_getter = (
                getattr(voice, "get_local_engine", None)
                if local
                else getattr(voice, "get_gemini_engine", None)
            )
            selected_engine = (
                str(engine_getter()).strip().lower() if callable(engine_getter) else "piper"
            )
            if selected_engine == "off":
                return
            if selected_engine == "piper":
                if self._speak_with_piper_cancellable(
                    voice,
                    spoken,
                    on_start=_mark_speaking_started,
                    cancel_check=_is_cancelled,
                ):
                    return
                piper_err = ""
                err_fn = getattr(voice, "get_piper_last_error", None)
                if callable(err_fn):
                    piper_err = str(err_fn() or "")
                logger.log_event(
                    "tts_fallback",
                    tier="TIER_1_AUTO",
                    detail=(
                        f"from=piper to=edge target={'local' if local else 'gemini'} "
                        f"reason={piper_err or 'unavailable'}"
                    ),
                    ok=False,
                )
                self._overlay.show_badge("FALLBACK", _OVERLAY_BADGE_TTL_MS)

            chunks = voice._split_chunks(spoken)
            if not chunks:
                return

            tmp_dir = Path(tempfile.gettempdir())
            paths = [tmp_dir / f"jarvis_tray_{uuid.uuid4().hex}.mp3" for _ in chunks]
            ready_events = [threading.Event() for _ in chunks]
            played_any = False
            failed_chunks: list[str] = []

            batch_fn = getattr(voice, "_synthesize_many", None)
            if callable(batch_fn):
                # Single event loop with bounded concurrency=2 prefetches chunk N+1 while N plays.
                def _on_ready(idx: int, _ok: bool) -> None:
                    ready_events[idx].set()

                def _batch_worker() -> None:
                    try:
                        batch_fn(
                            chunks,
                            paths,
                            voice=self.voice_name,
                            concurrency=2,
                            on_chunk_ready=_on_ready,
                            cancel_check=_prefetch_cancelled,
                        )
                    except Exception as exc:
                        if not _prefetch_cancelled():
                            logger.log_event("speech_error", detail=f"synth_error={exc}", ok=False)
                    finally:
                        for ev in ready_events:
                            ev.set()

                threading.Thread(
                    target=_batch_worker,
                    name="jarvis-tts-prefetch",
                    daemon=True,
                ).start()

                for i, chunk in enumerate(chunks):
                    if _is_cancelled():
                        cancelled = True
                        break
                    ev = ready_events[i]
                    while not ev.is_set():
                        if _is_cancelled():
                            cancelled = True
                            break
                        ev.wait(timeout=0.025)
                    if cancelled or _is_cancelled():
                        cancelled = True
                        break
                    mp3_path = paths[i]
                    if mp3_path.exists() and mp3_path.stat().st_size > 0:
                        if not voice._play_mp3_mci(
                            mp3_path,
                            stop_event=self._stop_speaking_event,
                            on_start=_mark_speaking_started,
                        ):
                            if not _is_cancelled():
                                _mark_speaking_started()
                                voice.speak(chunk, voice=self.voice_name)
                        played_any = True
                        logger.remove_file_quietly(mp3_path)
                    else:
                        failed_chunks.append(chunk)
                        if not played_any:
                            abort_prefetch.set()
                            failed_chunks.extend(chunks[i + 1 :])
                            break
                    if _is_cancelled():
                        cancelled = True
                        break
            else:
                for i, chunk in enumerate(chunks):
                    if _is_cancelled():
                        cancelled = True
                        break
                    ready = self._synthesize_chunk_cancellable(voice, chunk, paths[i])
                    if not ready:
                        cancelled = True
                        break
                    if paths[i].exists() and paths[i].stat().st_size > 0:
                        if not voice._play_mp3_mci(
                            paths[i],
                            stop_event=self._stop_speaking_event,
                            on_start=_mark_speaking_started,
                        ):
                            if not _is_cancelled():
                                _mark_speaking_started()
                                voice.speak(chunk, voice=self.voice_name)
                        played_any = True
                        logger.remove_file_quietly(paths[i])
                    else:
                        failed_chunks.append(chunk)
                        if not played_any:
                            failed_chunks.extend(chunks[i + 1 :])
                            break
                    if _is_cancelled():
                        cancelled = True
                        break

            if cancelled:
                abort_prefetch.set()
                req_stop = getattr(voice, "request_stop", None)
                if callable(req_stop):
                    req_stop()
                logger.log_event(
                    "speech_cancelled",
                    tier="TIER_1_AUTO",
                    detail="Active speech playback cancelled immediately.",
                )
            elif failed_chunks:
                abort_prefetch.set()
                # Edge TTS timed out or failed offline; fall back cleanly to Piper (skip if already tried).
                if selected_engine != "piper":
                    edge_err = ""
                    edge_err_fn = getattr(voice, "get_edge_last_error", None)
                    if callable(edge_err_fn):
                        edge_err = logger.redact_secrets(str(edge_err_fn() or ""))
                    logger.log_event(
                        "tts_fallback",
                        tier="TIER_1_AUTO",
                        detail=(
                            f"from=edge to=piper failed_chunks={len(failed_chunks)}"
                            + (f" reason={edge_err}" if edge_err else "")
                        ),
                        ok=False,
                    )
                    self._overlay.show_badge("FALLBACK", _OVERLAY_BADGE_TTL_MS)
                    fallback_ok = self._speak_with_piper_cancellable(
                        voice,
                        " ".join(failed_chunks),
                        on_start=_mark_speaking_started,
                        cancel_check=_is_cancelled,
                    )
                    if not fallback_ok and not _is_cancelled():
                        piper_err = ""
                        err_fn = getattr(voice, "get_piper_last_error", None)
                        if callable(err_fn):
                            piper_err = str(err_fn() or "")
                        logger.log_event(
                            "tts_silent",
                            tier="TIER_1_AUTO",
                            detail=f"edge_failed_and_piper_unavailable reason={piper_err or 'unavailable'}",
                            ok=False,
                        )
                else:
                    logger.log_event(
                        "tts_silent",
                        tier="TIER_1_AUTO",
                        detail="piper_and_edge_unavailable",
                        ok=False,
                    )
        except Exception as exc:
            logger.log_event("speech_error", detail=str(exc), ok=False)
        finally:
            abort_prefetch.set()
            for mp3_path in paths:
                logger.remove_file_quietly(mp3_path)
            self._is_speaking = False
            if self.state == JarvisState.SPEAKING:
                self._set_state(
                    JarvisState.SLEEPING if prev_state == JarvisState.SLEEPING else JarvisState.IDLE,
                    hide_overlay=False,
                )
            self._overlay.hide(only_modes={"speaking", "thinking"})
            self._speech_done_event.set()
            self._sync_wake_word_state()

    # ------------------------------------------------------------------
    # Microphone capture & lazy Whisper STT (no startup import/load)
    # ------------------------------------------------------------------

    def _get_or_load_whisper_model(self, *, notify: bool = True) -> Any | None:
        """Lazily imports faster-whisper and caches the model on first voice turn or warmup."""
        if self._shutdown_event.is_set():
            return None
        model_size = _get_whisper_model_name()
        with self._whisper_lock:
            if self._shutdown_event.is_set():
                return None
            if self._whisper_model is not None and self._whisper_model_size == model_size:
                return self._whisper_model

            logger.log_event(
                "stt_loading",
                tier="TIER_1_AUTO",
                detail=f"model={model_size} device=cpu compute_type=int8",
            )
            if notify:
                self._notify("Jarvis", f"Loading Whisper '{model_size}' model...")
            t0 = time.monotonic()
            try:
                from faster_whisper import WhisperModel

                model = WhisperModel(
                    model_size,
                    device="cpu",
                    compute_type="int8",
                )
            except Exception as exc:
                logger.log_event(
                    "stt_error",
                    tier="TIER_1_AUTO",
                    detail=f"model={model_size} error={exc}",
                    ok=False,
                )
                if notify:
                    self._notify("Jarvis", f"STT load failed ({model_size}): {exc}")
                return None

            elapsed = time.monotonic() - t0
            self._whisper_model = model
            self._whisper_model_size = model_size
            logger.log_event(
                "stt_ready",
                tier="TIER_1_AUTO",
                detail=f"model={model_size} elapsed={elapsed:.2f}s",
            )
            return model

    def _preload_whisper_worker(self) -> None:
        """Background warmup worker so the first voice turn has no model-load delay."""
        if self._shutdown_event.is_set():
            return
        try:
            self._get_or_load_whisper_model(notify=False)
        except Exception as exc:
            logger.log_event(
                "stt_error",
                tier="TIER_1_AUTO",
                detail=f"warmup_error={exc}",
                ok=False,
            )

    def _preload_piper_worker(self) -> None:
        """Background warmup worker so Piper fallback avoids cold ONNX load mid-turn."""
        if self._shutdown_event.is_set():
            return
        try:
            import voice

            warmup_fn = getattr(voice, "warmup_piper", None)
            if callable(warmup_fn):
                t0 = time.monotonic()
                ok = bool(warmup_fn())
                elapsed = time.monotonic() - t0
                if ok:
                    logger.log_event(
                        "tts_piper_ready",
                        tier="TIER_1_AUTO",
                        detail=f"elapsed={elapsed:.2f}s",
                    )
                else:
                    err_fn = getattr(voice, "get_piper_last_error", None)
                    reason = str(err_fn() or "") if callable(err_fn) else ""
                    logger.log_event(
                        "tts_piper_warmup_skipped",
                        tier="TIER_1_AUTO",
                        detail=f"reason={reason or 'unavailable'}",
                        ok=False,
                    )
        except Exception as exc:
            logger.log_event(
                "tts_piper_error",
                tier="TIER_1_AUTO",
                detail=f"warmup_error={logger.redact_secrets(str(exc))}",
                ok=False,
            )

    def _listen_once_non_interactive(
        self,
        max_seconds: int = 12,
        no_speech_timeout_sec: float = _NO_SPEECH_TIMEOUT_SEC,
        *,
        skip_start_chime: bool = False,
    ) -> str:
        """Captures mic audio without stdin and transcribes lazily with faster-whisper."""
        try:
            import numpy as np
            import sounddevice as sd
        except ImportError as exc:
            logger.log_event("stt_error", tier="TIER_1_AUTO", detail=f"missing_dep={exc}", ok=False)
            self._notify("Jarvis", f"Voice input unavailable: {exc}")
            return ""

        sample_rate = 16000
        channels = 1
        frames: list[Any] = []
        speech_started = False
        last_voice_ts = 0.0
        start_ts = 0.0
        silence_threshold = 450.0  # int16 RMS threshold for basic trailing-silence stop
        try:
            trailing_silence_sec = float(os.getenv("JARVIS_TRAILING_SILENCE_SEC", "1.05"))
        except ValueError:
            trailing_silence_sec = 1.05
        trailing_silence_sec = max(0.3, min(5.0, trailing_silence_sec))

        try:
            no_speech_limit = float(
                os.getenv("JARVIS_NO_SPEECH_TIMEOUT_SEC", str(no_speech_timeout_sec))
            )
        except ValueError:
            no_speech_limit = no_speech_timeout_sec
        no_speech_limit = max(0.8, min(10.0, no_speech_limit))

        def _callback(indata: Any, _frames: int, _time: object, _status: object) -> None:
            nonlocal speech_started, last_voice_ts
            chunk = indata.copy()
            frames.append(chunk)
            rms = float(np.sqrt(np.mean(chunk.astype(np.float32) ** 2))) if chunk.size else 0.0
            now = time.monotonic()
            if rms >= silence_threshold:
                speech_started = True
                last_voice_ts = now

        self._stop_listen_event.clear()
        with self._wake_word_lock:
            is_wake_turn = self._pending_wake_timing is not None
        if not (skip_start_chime or is_wake_turn):
            # Play ascending two-tone chime before opening mic so Whisper doesn't capture it.
            _play_chime(_LISTEN_START_CHIME, background=False)
        input_spec = wakeword.get_wake_word_device()
        input_device = wakeword._resolve_input_device(input_spec, sd)
        input_desc = wakeword.describe_audio_device(input_device, sd)

        def _capture_with_device(dev: int | str | None, *, fallback: bool) -> None:
            nonlocal start_ts, last_voice_ts
            desc = wakeword.describe_audio_device(dev, sd)
            logger.log_event(
                "stt_stream_open",
                tier="TIER_1_AUTO",
                detail=f"device={desc} rate={sample_rate} fallback={fallback}",
            )
            stream_kwargs: dict[str, Any] = {
                "samplerate": sample_rate,
                "channels": channels,
                "dtype": "int16",
                "callback": _callback,
            }
            if dev is not None:
                stream_kwargs["device"] = dev
            with sd.InputStream(**stream_kwargs):
                # Enter Listening right when mic capture actually begins.
                self._set_state(JarvisState.LISTENING)
                start_ts = time.monotonic()
                last_voice_ts = start_ts
                while not self._shutdown_event.is_set() and not self._stop_listen_event.is_set():
                    now = time.monotonic()
                    elapsed = now - start_ts
                    if elapsed >= max_seconds:
                        break
                    if not speech_started and elapsed >= no_speech_limit:
                        break
                    if speech_started and (now - last_voice_ts) >= trailing_silence_sec:
                        break
                    self._stop_listen_event.wait(timeout=0.05)

        try:
            _capture_with_device(input_device, fallback=False)
        except Exception as exc:
            if input_device is not None and not frames and not self._shutdown_event.is_set():
                logger.log_event(
                    "stt_input_fallback",
                    tier="TIER_1_AUTO",
                    detail=(
                        f"failed_device={input_desc} "
                        f"error={logger.redact_secrets(str(exc))} fallback=default_mic"
                    ),
                    ok=False,
                )
                try:
                    _capture_with_device(None, fallback=True)
                except Exception as fallback_exc:
                    logger.log_event(
                        "audio_device_error",
                        tier="TIER_1_AUTO",
                        detail=f"mic_capture_error={logger.redact_secrets(str(fallback_exc))}",
                        ok=False,
                    )
                    self._notify("Jarvis", "Microphone unavailable. Check audio device.")
                    return ""
            else:
                logger.log_event(
                    "audio_device_error",
                    tier="TIER_1_AUTO",
                    detail=f"mic_capture_error={logger.redact_secrets(str(exc))}",
                    ok=False,
                )
                self._notify("Jarvis", "Microphone unavailable. Check audio device.")
                return ""

        # Play descending two-tone chime right when recording stops (non-blocking).
        _play_chime(_LISTEN_STOP_CHIME, background=True)

        if not frames or self._shutdown_event.is_set():
            self._overlay.hide(only_modes={"listening", "thinking"})
            return ""

        audio = np.concatenate(frames, axis=0)
        if audio.size == 0 or len(audio) < sample_rate // 3:
            self._overlay.hide(only_modes={"listening", "thinking"})
            return ""

        audio_f32 = audio.astype(np.float32)
        clip_rms = float(np.sqrt(np.mean(audio_f32 ** 2)))
        clip_peak = float(np.max(np.abs(audio_f32)))
        if (
            not speech_started
            or (clip_rms < _SILENCE_CLIP_RMS_MIN and clip_peak < _SILENCE_CLIP_PEAK_MIN)
        ):
            logger.log_event(
                "stt_silence_skipped",
                tier="TIER_1_AUTO",
                detail=(
                    f"reason=silent_clip rms={clip_rms:.1f} peak={clip_peak:.1f} "
                    f"speech_started={speech_started}"
                ),
            )
            self._overlay.hide(only_modes={"listening", "thinking"})
            return ""

        # Transition smoothly from Listening to Thinking right after capture returns.
        if self.state == JarvisState.LISTENING:
            self._set_state(JarvisState.IDLE, hide_overlay=False)
        self._overlay.show("Thinking...", _OVERLAY_ACCENT_BLUE, mode="thinking")

        model = self._get_or_load_whisper_model(notify=True)
        if model is None:
            return ""

        try:
            pcm_f32 = (audio_f32.reshape(-1) / 32768.0).astype(np.float32, copy=False)
            try:
                beam_size = int(os.getenv("JARVIS_WHISPER_BEAM_SIZE", "2"))
            except ValueError:
                beam_size = 2
            beam_size = max(1, min(5, beam_size))
            lang = _get_whisper_language()
            transcribe_kwargs: dict[str, Any] = {
                "beam_size": beam_size,
                "vad_filter": True,
            }
            if lang is not None:
                transcribe_kwargs["language"] = lang
            segments, _info = model.transcribe(pcm_f32, **transcribe_kwargs)
            transcript = " ".join(seg.text.strip() for seg in segments).strip()
            clean_hall = re.sub(r"[^\w\s]+", "", transcript.lower()).strip()
            if clip_rms < _LOW_ENERGY_HALLUCINATION_RMS and clean_hall in _LOW_ENERGY_HALLUCINATIONS:
                logger.log_event(
                    "stt_silence_skipped",
                    tier="TIER_1_AUTO",
                    detail=(
                        f"reason=low_energy_hallucination rms={clip_rms:.1f} "
                        f"text={logger.redact_secrets(transcript)!r}"
                    ),
                )
                return ""
            return transcript
        except Exception as exc:
            logger.log_event(
                "stt_error",
                tier="TIER_1_AUTO",
                detail=f"transcribe_error={exc}",
                ok=False,
            )
            return ""

    # ------------------------------------------------------------------
    # Command handling & Gemini cloud fallback
    # ------------------------------------------------------------------

    def _close_gemini_client_locked(self) -> None:
        client = self._gemini_client
        self._gemini_chat = None
        self._gemini_client = None
        if client is not None:
            close_fn = getattr(client, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass

    def reset_memory(self, *, reason: str = "manual") -> None:
        """Clears bounded conversation history and closes the active Gemini chat session."""
        with self._chat_lock:
            cleared = len(self._chat_history)
            self._chat_history.clear()
            self._close_gemini_client_locked()
        logger.log_event(
            "memory_reset",
            tier="TIER_1_AUTO",
            detail=f"reason={reason} cleared_messages={cleared}",
        )

    def _build_system_instruction_with_memory_locked(self) -> str:
        """Builds system instruction seeded only with bounded recent turns (if any)."""
        base = _SYSTEM_INSTRUCTION.strip()
        if not self._chat_history:
            return base
        lines = [base, "", "Recent conversation context (oldest to newest):"]
        for role, content in self._chat_history:
            compact = " ".join(content.splitlines()).strip()
            if len(compact) > 240:
                compact = compact[:237].rstrip() + "..."
            label = "User" if role == "user" else "Jarvis"
            lines.append(f"{label}: {compact}")
        return "\n".join(lines)

    def _build_structured_history_locked(self, types_mod: Any) -> list[Any] | None:
        """Builds structured google-genai types.Content/types.Part history turns if supported."""
        if not self._chat_history:
            return []
        content_cls = getattr(types_mod, "Content", None)
        part_cls = getattr(types_mod, "Part", None)
        if content_cls is None or part_cls is None:
            return None

        history: list[Any] = []
        try:
            for role, text in self._chat_history:
                compact = " ".join(text.splitlines()).strip()
                if len(compact) > 600:
                    compact = compact[:597].rstrip() + "..."
                gemini_role = "user" if role == "user" else "model"
                if hasattr(part_cls, "from_text"):
                    part = part_cls.from_text(text=compact)
                else:
                    part = part_cls(text=compact)
                history.append(content_cls(role=gemini_role, parts=[part]))
            return history
        except Exception:
            return None

    def _create_gemini_session_locked(self, model: str) -> None:
        from google import genai
        from google.genai import types

        self._close_gemini_client_locked()
        # Keep a strong reference to Client on self so httpx isn't closed/GC'd mid-session.
        client = genai.Client()
        self._gemini_client = client
        self._gemini_model = model

        structured_history = self._build_structured_history_locked(types)
        if structured_history is not None:
            try:
                config = types.GenerateContentConfig(
                    system_instruction=_SYSTEM_INSTRUCTION.strip(),
                    tools=tools.TOOLS,
                    temperature=0.3,
                )
                if structured_history:
                    self._gemini_chat = client.chats.create(
                        model=model,
                        config=config,
                        history=structured_history,
                    )
                else:
                    self._gemini_chat = client.chats.create(
                        model=model,
                        config=config,
                    )
                return
            except (TypeError, AttributeError):
                # Fallback cleanly if SDK signature/shape differs.
                pass

        self._gemini_chat = client.chats.create(
            model=model,
            config=types.GenerateContentConfig(
                system_instruction=self._build_system_instruction_with_memory_locked(),
                tools=tools.TOOLS,
                temperature=0.3,
            ),
        )

    def _ask_gemini(self, text: str, model_name: str | None = None) -> str:
        model = model_name or os.getenv("GEMINI_MODEL", DEFAULT_GEMINI_MODEL)
        api_key = os.getenv("GEMINI_API_KEY")
        if not api_key:
            logger.log_event(
                "gemini_missing_key",
                tier="TIER_1_AUTO",
                detail=f"model={model} GEMINI_API_KEY not set",
                ok=False,
            )
            return _ERR_MISSING_KEY

        with self._chat_lock:
            if (
                self._gemini_client is None
                or self._gemini_chat is None
                or self._gemini_model != model
            ):
                self._create_gemini_session_locked(model)

            try:
                response = self._gemini_chat.send_message(text)
            except Exception as exc:
                err_lower = str(exc).lower()
                if "client has been closed" in err_lower or "closed" in err_lower:
                    logger.log_event(
                        "gemini_client_recreate",
                        detail=f"model={model} seeded_messages={len(self._chat_history)} reason={exc}",
                        ok=False,
                    )
                    self._create_gemini_session_locked(model)
                    response = self._gemini_chat.send_message(text)
                else:
                    raise
            clean_user = text.strip()
            reply = (response.text or "").strip()
            if clean_user and reply and reply not in _VOICE_ERROR_REPLIES:
                self._chat_history.append(("user", clean_user))
                self._chat_history.append(("assistant", reply))
            return reply

    def _run_power_command(
        self,
        action: str,
        confirmation: str,
        matched_phrase: str,
        *,
        tier: str,
        transcript_diag: str,
        speak_reply: bool = True,
    ) -> None:
        """Executes: speak confirmation via Piper -> Idle/reset overlay -> grace delay -> OS power action."""
        logger.log_event(
            "power_command_matched",
            tier=tier,
            detail=f"action={action!r} matched_phrase={matched_phrase!r} {transcript_diag}",
            ok=True,
            extra={"action": action, "matched_phrase": matched_phrase},
        )

        # 1. Speak confirmation via Piper and wait for playback to finish.
        if speak_reply and confirmation and self.state != JarvisState.SLEEPING:
            self.speak_text(confirmation, local=True)

        # 2. Stop any active speech, transition cleanly back to Idle, and hide/reset overlay.
        self._stop_listen_event.set()
        self.stop_speaking(log_request=False, hide_overlay=False)
        self._set_state(JarvisState.IDLE, hide_overlay=True)
        try:
            self._overlay.hide_immediate()
        except Exception:
            pass

        # 3. Short grace delay (400 ms) after returning to Idle.
        time.sleep(0.4)

        # 4. Execute OS power command and log outcome / any error.
        ok, detail = router.execute_power_action(action)
        logger.log_event(
            "power_command_executed",
            tier=tier,
            detail=(
                f"action={action!r} matched_phrase={matched_phrase!r} "
                f"detail={logger.redact_secrets(str(detail))}"
            ),
            ok=ok,
            extra={
                "action": action,
                "matched_phrase": matched_phrase,
                "detail": logger.redact_secrets(str(detail)),
            },
        )

    def handle_command(
        self,
        text: str,
        *,
        speak_reply: bool = True,
        from_voice: bool = False,
    ) -> str:
        """Routes a single text command through router.py, Tier 3 confirm, or Gemini."""
        raw = (text or "").strip()
        if not raw:
            return ""

        result = self._command_router.route(
            raw,
            on_sleep=lambda: self.enter_sleep(explicit=True),
        )
        raw_transcript = logger.redact_secrets(
            str(result.metadata.get("raw_transcript") or raw).strip()
        )[:200]
        normalized_transcript = logger.redact_secrets(
            str(result.metadata.get("normalized_transcript") or router.normalize_transcript(raw)).strip()
        )[:200]
        transcript_diag = (
            f"raw_transcript={raw_transcript!r} normalized_transcript={normalized_transcript!r}"
        )

        toast_text = ""
        action_shown = False
        use_local_tts = True
        if result.route == "blocked":
            logger.log_event(
                "command_blocked",
                tier=result.decision.tier.value,
                detail=f"{transcript_diag} reason={result.decision.reason}",
                ok=False,
            )
            reply = result.response or "That action is blocked by safety policy."
            toast_text = _short_notification_text(reply, intent=result.intent, route=result.route)
        elif result.route == "cloud_gemini":
            if from_voice:
                is_low_conf, skip_reason = _looks_like_low_confidence_stt(normalized_transcript)
                if is_low_conf:
                    logger.log_event(
                        "stt_low_confidence_skipped",
                        tier=result.decision.tier.value,
                        detail=f"{transcript_diag} reason={skip_reason}",
                        ok=False,
                    )
                    self._overlay.hide(only_modes={"listening", "thinking"})
                    return ""
            model = result.model or os.getenv("GEMINI_MODEL", DEFAULT_GEMINI_MODEL)
            self._overlay.show("Thinking...", _OVERLAY_ACCENT_BLUE, mode="thinking")
            logger.log_event(
                "route_cloud_gemini",
                tier=result.decision.tier.value,
                detail=f"{transcript_diag} model={model}",
            )
            gemini_input = str(result.metadata.get("prompt") or raw)
            gemini_t0 = time.monotonic()
            try:
                reply = self._ask_gemini(gemini_input, model_name=model)
                logger.log_event(
                    "gemini_timing",
                    tier=result.decision.tier.value,
                    detail=f"elapsed_ms={int((time.monotonic() - gemini_t0) * 1000)} model={model}",
                )
                use_local_tts = reply in _VOICE_ERROR_REPLIES
                toast_text = _short_notification_text(reply, intent=result.intent, route=result.route)
            except Exception as exc:
                logger.log_event(
                    "gemini_timing",
                    tier=result.decision.tier.value,
                    detail=f"elapsed_ms={int((time.monotonic() - gemini_t0) * 1000)} model={model}",
                    ok=False,
                )
                safe_err = logger.redact_secrets(str(exc))
                safe_tb = logger.redact_secrets(traceback.format_exc(limit=5))
                logger.log_event(
                    "gemini_error",
                    tier=result.decision.tier.value,
                    detail=f"model={model} error={safe_err} | {safe_tb}",
                    ok=False,
                )
                reply = _format_voice_friendly_error(exc)
                use_local_tts = True
                toast_text = _short_notification_text(reply, intent="gemini_error", route=result.route)
        else:
            if result.metadata.get("defer_to_tray") and result.metadata.get("power_action"):
                action = str(result.metadata["power_action"])
                confirmation = str(result.metadata.get("confirmation") or result.response)
                matched_phrase = str(result.metadata.get("matched_phrase") or "")
                power_args = (
                    action,
                    confirmation,
                    matched_phrase,
                    result.decision.tier.value,
                    transcript_diag,
                    speak_reply,
                )
                if self._turn_lock.locked():
                    # Defer until _run_voice_turn releases _turn_lock.
                    self._pending_power_action = power_args
                else:
                    self._run_power_command(
                        action,
                        confirmation,
                        matched_phrase,
                        tier=result.decision.tier.value,
                        transcript_diag=transcript_diag,
                        speak_reply=speak_reply,
                    )
                return confirmation
            if result.intent == "screenshot":
                logger.log_event(
                    "route_local",
                    tier=result.decision.tier.value,
                    detail=f"intent=screenshot {transcript_diag}",
                    ok=True,
                )
                self._spawn_worker(
                    "jarvis-screenshot",
                    self._run_screenshot_capture,
                    result.decision.tier.value,
                    transcript_diag,
                )
                return ""
            if result.intent in {"web_search", "youtube_search"} and result.metadata.get("url"):
                url = str(result.metadata["url"])
                chrome_profile = str(
                    router.get_chrome_profile(APPS_PATH) or "Default"
                )
                profile = str(
                    result.metadata.get("profile") or chrome_profile or "Default"
                )
                chrome_exe = str(
                    result.metadata.get("chrome_exe")
                    or r"C:\Program Files\Google\Chrome\Application\chrome.exe"
                )
                raw_argv = result.metadata.get("argv")
                is_pwa_launch = (
                    result.intent == "youtube_search"
                    and bool(result.metadata.get("is_pwa"))
                    and isinstance(raw_argv, list)
                    and len(raw_argv) > 0
                )
                launch_argv = (
                    [str(a) for a in raw_argv]
                    if is_pwa_launch
                    else [chrome_exe, f"--profile-directory={profile}", url]
                )
                try:
                    subprocess.Popen(launch_argv, shell=False)
                    reply = result.response
                except OSError as exc:
                    if is_pwa_launch:
                        safe_err = logger.redact_secrets(str(exc))
                        logger.log_event(
                            "youtube_pwa_fallback",
                            tier=result.decision.tier.value,
                            detail=f"reason=PWA launch failed: {safe_err}; falling back to browser launch",
                            ok=False,
                        )
                        try:
                            subprocess.Popen(
                                [chrome_exe, f"--profile-directory={chrome_profile}", url],
                                shell=False,
                            )
                            reply = result.response
                        except OSError as fb_exc:
                            safe_fb_err = logger.redact_secrets(str(fb_exc))
                            logger.log_event(
                                "url_launch_error",
                                tier=result.decision.tier.value,
                                detail=f"intent={result.intent} error={safe_fb_err}",
                                ok=False,
                            )
                            reply = "Couldn't open Chrome right now."
                    else:
                        safe_err = logger.redact_secrets(str(exc))
                        logger.log_event(
                            "url_launch_error",
                            tier=result.decision.tier.value,
                            detail=f"intent={result.intent} error={safe_err}",
                            ok=False,
                        )
                        reply = "Couldn't open Chrome right now."
            else:
                reply = result.response

            logger.log_event(
                "route_local",
                tier=result.decision.tier.value,
                detail=f"intent={result.intent} {transcript_diag}",
                ok=True,
            )
            action_label = _format_action_pill_label(result)
            if action_label and not result.should_sleep:
                self._overlay.show(
                    action_label,
                    _OVERLAY_ACCENT_BLUE,
                    mode="action",
                    hold_ms=_get_pill_done_ms(),
                )
                action_shown = True
            toast_text = _short_notification_text(reply, intent=result.intent, route=result.route)

        if result.should_sleep:
            # Guard against accidental Listening -> Sleeping transitions from non-explicit transcripts.
            allow_sleep = not from_voice
            if allow_sleep:
                self.enter_sleep(explicit=True)
                if toast_text:
                    self._notify("Jarvis", toast_text)
                return reply
            logger.log_event(
                "sleep_ignored",
                tier="TIER_1_AUTO",
                detail=f"Blocked accidental sleep from voice transcript: intent={result.intent}",
            )

        will_speak = bool(reply and speak_reply and self.state != JarvisState.SLEEPING)
        if toast_text and (not will_speak or _get_toast_on_speak()):
            self._notify("Jarvis", toast_text)
        if will_speak:
            self.speak_text(reply, local=use_local_tts)
        elif not action_shown:
            self._overlay.hide(only_modes={"listening", "thinking"})
        return reply

    # ------------------------------------------------------------------
    # Push-to-talk / Voice turn
    # ------------------------------------------------------------------

    def trigger_voice_turn(self) -> None:
        """Starts a single listen -> route -> speak cycle off the tray thread.

        If Piper/Edge is currently speaking, immediately barges in: cancels playback,
        shows Listening... without flicker, debounces accidental repeat presses, waits
        briefly for playback teardown, and starts the new voice turn.
        If already listening, signals the active capture to stop early and transcribe.
        """
        if self._shutdown_event.is_set():
            return

        now = time.monotonic()
        with self._barge_in_lock:
            if now < self._barge_in_guard_until:
                remaining_ms = int((self._barge_in_guard_until - now) * 1000)
                logger.log_event(
                    "barge_in_debounced",
                    tier="TIER_1_AUTO",
                    detail=f"Ignored repeat hotkey during teardown guard ({remaining_ms}ms left).",
                    ok=True,
                )
                return

        if self.state == JarvisState.LISTENING:
            self._stop_listen_event.set()
            return

        if self.state == JarvisState.SLEEPING:
            self.wake()

        cur_state = self.state
        is_speaking = self._is_speaking or cur_state == JarvisState.SPEAKING
        if is_speaking:
            with self._barge_in_lock:
                self._barge_in_guard_until = now + self._barge_in_debounce_sec
            logger.log_event(
                "barge_in_triggered",
                tier="TIER_1_AUTO",
                detail=(
                    f"state={cur_state.value} is_speaking={self._is_speaking} "
                    f"debounce_ms={int(self._barge_in_debounce_sec * 1000)}"
                ),
                ok=True,
            )
            # Transition UI straight to Listening... and stop playback immediately off-thread.
            self._stop_listen_event.clear()
            self._overlay.show("Listening...", _OVERLAY_ACCENT_BLUE, mode="listening")
            self.stop_speaking(log_request=False, hide_overlay=False)
            self._spawn_worker("jarvis-barge-in", self._run_barge_in_turn)
            return

        if not self._turn_lock.acquire(blocking=False):
            logger.log_event("voice_turn_busy", detail="Voice turn already in progress.", ok=False)
            return

        if self._wake_word_detector.is_running:
            self._wake_word_detector.pause(wait_timeout=1.0)

        worker = self._spawn_worker("jarvis-voice-turn", self._run_voice_turn)
        if worker is None:
            self._turn_lock.release()
            self._sync_wake_word_state()

    def _run_barge_in_turn(self) -> None:
        """Waits briefly for active playback teardown before starting a new Listening... turn."""
        t0 = time.monotonic()
        timeout_sec = max(0.2, float(self._barge_in_teardown_timeout_sec))
        timeout_ms = int(timeout_sec * 1000)

        speech_stopped = self._speech_done_event.wait(timeout=timeout_sec)
        if not speech_stopped:
            logger.log_event(
                "barge_in_teardown_timeout",
                tier="TIER_1_AUTO",
                detail=f"phase=speech_teardown timeout_ms={timeout_ms}",
                ok=False,
            )

        remaining = max(0.1, timeout_sec - (time.monotonic() - t0))
        acquired = self._turn_lock.acquire(timeout=remaining)
        if not acquired:
            logger.log_event(
                "barge_in_teardown_timeout",
                tier="TIER_1_AUTO",
                detail=f"phase=turn_lock timeout_ms={timeout_ms}",
                ok=False,
            )
            if self.state != JarvisState.SLEEPING:
                self._overlay.hide(only_modes={"listening", "thinking"})
            return

        if self._shutdown_event.is_set():
            self._turn_lock.release()
            return

        elapsed_ms = int((time.monotonic() - t0) * 1000)
        logger.log_event(
            "barge_in_teardown_done",
            tier="TIER_1_AUTO",
            detail=f"elapsed_ms={elapsed_ms} speech_stopped={speech_stopped}",
            ok=bool(speech_stopped),
        )
        self._run_voice_turn(from_barge_in=True)

    def _run_voice_turn(self, *, from_barge_in: bool = False) -> None:
        pending_power: tuple[str, str, str, str, str, bool] | None = None
        try:
            if not from_barge_in:
                self.stop_speaking(log_request=False)
            else:
                self._overlay.show("Listening...", _OVERLAY_ACCENT_BLUE, mode="listening")
            logger.log_event("voice_turn_start", tier="TIER_1_AUTO")

            transcript = self._listen_once_non_interactive()
            if not transcript or not re.search(r"\w", transcript):
                logger.log_event("voice_turn_empty", tier="TIER_1_AUTO")
                if self.state == JarvisState.LISTENING:
                    self._set_state(JarvisState.IDLE, hide_overlay=False)
                self._overlay.hide(only_modes={"listening", "thinking"})
                return

            raw_heard = logger.redact_secrets(transcript.strip())[:200]
            norm_heard = logger.redact_secrets(router.normalize_transcript(transcript))[:200]
            logger.log_event(
                "voice_turn_heard",
                tier="TIER_1_AUTO",
                detail=(
                    f"chars={len(transcript)} "
                    f"raw_transcript={raw_heard!r} "
                    f"normalized_transcript={norm_heard!r}"
                ),
            )
            if self.state == JarvisState.LISTENING:
                self._set_state(JarvisState.IDLE, hide_overlay=False)

            self.handle_command(transcript, speak_reply=True, from_voice=True)
            pending_power = self._pending_power_action
            self._pending_power_action = None
        except Exception as exc:
            safe_err = logger.redact_secrets(str(exc))
            safe_tb = logger.redact_secrets(traceback.format_exc(limit=5))
            logger.log_event(
                "voice_turn_error",
                tier="TIER_1_AUTO",
                detail=f"error={safe_err} | {safe_tb}",
                ok=False,
            )
            self._overlay.hide(only_modes={"listening", "thinking", "speaking"})
            if self.state != JarvisState.SLEEPING:
                self._set_state(JarvisState.IDLE, hide_overlay=False)
        finally:
            if self.state == JarvisState.LISTENING:
                self._set_state(JarvisState.IDLE, hide_overlay=False)
            if self.state != JarvisState.SPEAKING:
                self._overlay.hide(only_modes={"listening", "thinking"})
            with self._wake_word_lock:
                self._pending_wake_timing = None
            self._turn_lock.release()
            self._sync_wake_word_state()

        if pending_power is not None:
            action, confirmation, matched_phrase, tier, transcript_diag, speak_reply = pending_power
            self._run_power_command(
                action,
                confirmation,
                matched_phrase,
                tier=tier,
                transcript_diag=transcript_diag,
                speak_reply=speak_reply,
            )

    def _run_screenshot_capture(self, tier_value: str, transcript_diag: str) -> None:
        """Captures the primary monitor off the audio/STT thread after hiding the capsule."""
        try:
            self._overlay.hide_immediate(wait_timeout=0.5)
            time.sleep(0.14)
            folder = router.resolve_screenshots_dir()
            out_path = router.build_screenshot_path(folder)
            saved_path = router.capture_primary_monitor_png(out_path)
            logger.log_event(
                "screenshot_saved",
                tier=tier_value,
                detail=f"{transcript_diag} path={saved_path}",
                ok=True,
            )
            self._overlay.show("Screenshot saved", _OVERLAY_ACCENT_BLUE, mode="action", hold_ms=1400)
            self._spawn_worker(
                "jarvis-screenshot-tts",
                self.speak_text,
                "Screenshot saved.",
                local=True,
            )
        except Exception as exc:
            safe_err = logger.redact_secrets(str(exc))
            safe_tb = logger.redact_secrets(traceback.format_exc(limit=8))
            logger.log_event(
                "screenshot_failed",
                tier=tier_value,
                detail=f"{transcript_diag} error={safe_err} | {safe_tb}",
                ok=False,
            )
            self._overlay.show("Screenshot failed", _OVERLAY_ACCENT_BLUE, mode="action", hold_ms=1400)
            self._spawn_worker(
                "jarvis-screenshot-tts",
                self.speak_text,
                "Screenshot failed.",
                local=True,
            )

    def _on_hotkey(self) -> None:
        try:
            logger.log_event("hotkey_pressed", tier="TIER_1_AUTO", detail=f"hotkey={self.hotkey}")
            self.trigger_voice_turn()
        except Exception as exc:
            logger.log_event(
                "hotkey_callback_error",
                tier="TIER_1_AUTO",
                detail=(
                    f"pid={os.getpid()} "
                    f"error={logger.redact_secrets(str(exc))} | "
                    f"{logger.redact_secrets(traceback.format_exc(limit=5))}"
                ),
                ok=False,
            )

    # ------------------------------------------------------------------
    # Wake word ("Hey Jarvis") integration
    # ------------------------------------------------------------------

    def _sync_wake_word_state(self) -> None:
        """Keeps wake-word mic open only while enabled, IDLE, and not speaking/turning."""
        detector = self._wake_word_detector
        with self._wake_word_lock:
            ack_active = self._wake_word_ack_active
        should_listen = (
            self._wake_word_enabled
            and not self._shutdown_event.is_set()
            and self.state == JarvisState.IDLE
            and not self._is_speaking
            and not ack_active
            and not self._turn_lock.locked()
        )
        if not detector.is_running:
            return
        if should_listen:
            detector.resume()
        else:
            detector.pause(wait_timeout=0.0)

    def _start_wake_word_worker(self) -> None:
        """Starts the wake-word detector off the tray thread; fails gracefully if missing."""
        if self._shutdown_event.is_set() or not self._wake_word_enabled:
            return
        start_paused = (
            self.state != JarvisState.IDLE
            or self._is_speaking
            or self._turn_lock.locked()
        )
        ok = self._wake_word_detector.start(paused=start_paused)
        if not ok:
            self._wake_word_enabled = False
            self._notify("Jarvis", "Wake word unavailable (check logs/openwakeword).")
            if self._icon is not None:
                try:
                    self._icon.update_menu()
                except Exception:
                    pass
            return
        self._sync_wake_word_state()

    def _wake_word_menu_title(self, _item: Any) -> str:
        return "Wake Word: On" if self._wake_word_enabled else "Wake Word: Off"

    def toggle_wake_word(self) -> None:
        """Live tray menu toggle for hands-free wake-word detection."""
        if self._wake_word_enabled:
            self._wake_word_enabled = False
            self._wake_word_detector.pause(wait_timeout=0.5)
            logger.log_event("wake_word_toggled", tier="TIER_1_AUTO", detail="enabled=False")
        else:
            self._wake_word_enabled = True
            logger.log_event("wake_word_toggled", tier="TIER_1_AUTO", detail="enabled=True")
            if self._wake_word_detector.is_running:
                self._sync_wake_word_state()
            else:
                self._spawn_worker("jarvis-wake-word-start", self._start_wake_word_worker)

        if self._icon is not None:
            try:
                self._icon.update_menu()
            except Exception:
                pass

    def _get_or_create_wake_ack_wav(
        self,
        voice_mod: Any,
        reply: str,
        *,
        cancel_check: Any | None = None,
    ) -> tuple[Path | None, bool]:
        """Returns a cached, silence-trimmed Piper WAV for the wake-word acknowledgment."""
        import hashlib

        model_path_fn = getattr(voice_mod, "get_piper_model_path", None)
        model_key = str(model_path_fn()) if callable(model_path_fn) else "default"
        lead_ms = _get_wake_ack_lead_ms()
        cache_key = (reply, model_key, lead_ms)

        with self._wake_word_lock:
            cached = self._wake_ack_cache.get(cache_key)
        if cached is not None and cached.exists() and cached.stat().st_size > 44:
            return cached, True

        synth_fn = getattr(voice_mod, "synthesize_piper_wav", None)
        if not callable(synth_fn):
            return None, False

        _WAKE_ACK_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(f"{model_key}|{lead_ms}|{reply}".encode("utf-8")).hexdigest()[:16]
        wav_path = _WAKE_ACK_CACHE_DIR / f"wake_ack_{digest}.wav"
        tmp_path = wav_path.with_suffix(".wav.tmp")

        ok = bool(synth_fn(reply, tmp_path, cancel_check=cancel_check))
        if callable(cancel_check) and cancel_check():
            logger.remove_file_quietly(tmp_path)
            return None, False
        if not ok or not tmp_path.exists() or tmp_path.stat().st_size <= 44:
            logger.remove_file_quietly(tmp_path)
            return None, False

        try:
            _trim_wav_silence(
                tmp_path,
                lead_ms=lead_ms,
                trail_ms=DEFAULT_WAKE_ACK_TRAIL_MS,
                threshold=_WAKE_ACK_SILENCE_THRESHOLD,
            )
        except Exception:
            pass
        os.replace(tmp_path, wav_path)

        with self._wake_word_lock:
            self._wake_ack_cache[cache_key] = wav_path
        return wav_path, False

    def _speak_wake_word_ack(self, reply: str) -> None:
        """Speaks the short wake-word acknowledgment via cached Piper WAV and waits."""
        cleaned = (reply or "").strip()
        if not cleaned or self._shutdown_event.is_set() or self._turn_lock.locked():
            return

        ack_t0 = time.monotonic()
        ok = False
        cancelled = False
        cache_hit = False
        self._stop_speaking_event.clear()
        self._speech_done_event.clear()
        self._is_speaking = True
        logger.log_event(
            "wake_word_ack_start",
            tier="TIER_1_AUTO",
            detail=f"chars={len(cleaned)}",
        )
        try:
            import voice

            clear_fn = getattr(voice, "clear_stop", None)
            if callable(clear_fn):
                clear_fn()

            def _is_cancelled() -> bool:
                return (
                    self._stop_speaking_event.is_set()
                    or self._shutdown_event.is_set()
                    or not self._wake_word_enabled
                    or self._turn_lock.locked()
                    or bool(getattr(voice, "is_stop_requested", lambda: False)())
                )

            wav_path, cache_hit = self._get_or_create_wake_ack_wav(
                voice,
                cleaned,
                cancel_check=_is_cancelled,
            )
            cancelled = _is_cancelled()
            if wav_path is not None and not cancelled:
                play_fn = getattr(voice, "play_wav_mci", None)
                if callable(play_fn):
                    played = bool(
                        play_fn(
                            wav_path,
                            stop_event=self._stop_speaking_event,
                            on_start=None,
                        )
                    )
                    cancelled = _is_cancelled()
                    ok = played or cancelled
            if not ok and not cancelled:
                piper_err = ""
                err_fn = getattr(voice, "get_piper_last_error", None)
                if callable(err_fn):
                    piper_err = str(err_fn() or "")
                logger.log_event(
                    "wake_word_ack_skipped",
                    tier="TIER_1_AUTO",
                    detail=f"piper_unavailable={piper_err or 'unknown'}",
                    ok=False,
                )
        except Exception as exc:
            logger.log_event(
                "wake_word_ack_error",
                tier="TIER_1_AUTO",
                detail=logger.redact_secrets(str(exc)),
                ok=False,
            )
        finally:
            elapsed_ms = max(0, int((time.monotonic() - ack_t0) * 1000))
            logger.log_event(
                "wake_word_ack_done",
                tier="TIER_1_AUTO",
                detail=f"elapsed_ms={elapsed_ms} cache_hit={cache_hit} ok={ok} cancelled={cancelled}",
                ok=bool(ok or cancelled),
                extra={
                    "elapsed_ms": elapsed_ms,
                    "cache_hit": bool(cache_hit),
                    "ok": bool(ok),
                    "cancelled": bool(cancelled),
                },
            )
            self._is_speaking = False
            self._speech_done_event.set()

    def _on_wake_word_detected(self, label: str, score: float) -> None:
        """Handles a wake-word detection only while IDLE and enabled."""
        if self._shutdown_event.is_set() or not self._wake_word_enabled:
            return
        if self.state != JarvisState.IDLE or self._is_speaking or self._turn_lock.locked():
            return
        with self._wake_word_lock:
            if self._wake_word_ack_active:
                return
            self._wake_word_ack_active = True

        detected_ts = time.monotonic()
        logger.log_event(
            "wake_word_detected",
            tier="TIER_1_AUTO",
            detail=f"label={label} score={score:.3f}",
        )
        worker = self._spawn_worker(
            "jarvis-wake-ack",
            self._run_wake_word_sequence,
            detected_ts=detected_ts,
        )
        if worker is None:
            with self._wake_word_lock:
                self._wake_word_ack_active = False

    def _run_wake_word_sequence(self, detected_ts: float | None = None) -> None:
        """Releases wake-word mic, speaks 'Yes?' via Piper, then triggers voice turn."""
        t_detected = time.monotonic() if detected_ts is None else detected_ts
        try:
            t_pause = time.monotonic()
            self._wake_word_detector.pause(wait_timeout=1.0)
            pause_stream_ms = max(0, int((time.monotonic() - t_pause) * 1000))
            if (
                self._shutdown_event.is_set()
                or not self._wake_word_enabled
                or self.state != JarvisState.IDLE
                or self._turn_lock.locked()
            ):
                return

            ack_ms = 0
            if self._wake_word_reply:
                t_ack = time.monotonic()
                self._speak_wake_word_ack(self._wake_word_reply)
                ack_ms = max(0, int((time.monotonic() - t_ack) * 1000))

            if (
                self._shutdown_event.is_set()
                or not self._wake_word_enabled
                or self.state != JarvisState.IDLE
                or self._turn_lock.locked()
                or self._stop_speaking_event.is_set()
            ):
                return

            with self._wake_word_lock:
                self._pending_wake_timing = {
                    "detected_ts": t_detected,
                    "pause_stream_ms": pause_stream_ms,
                    "ack_ms": ack_ms,
                }
            self.trigger_voice_turn()
        finally:
            with self._wake_word_lock:
                self._wake_word_ack_active = False
            self._sync_wake_word_state()

    # ------------------------------------------------------------------
    # Background timer watcher
    # ------------------------------------------------------------------

    def _sleep_menu_title(self, _item: Any) -> str:
        return "Wake Jarvis" if self.state == JarvisState.SLEEPING else "Sleep Jarvis"

    def _state_menu_title(self, _item: Any) -> str:
        return f"Jarvis — {self.state.value}"

    def _on_reset_memory(self) -> None:
        self.reset_memory(reason="tray_menu")
        self._notify("Jarvis", "Conversation memory cleared.")

    def _build_menu(self) -> Any:
        import pystray

        return pystray.Menu(
            pystray.MenuItem(self._state_menu_title, None, enabled=False),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                self._sleep_menu_title,
                lambda _icon, _item: self.toggle_sleep(),
            ),
            pystray.MenuItem(
                "Push-to-Talk / Voice Turn",
                lambda _icon, _item: self.trigger_voice_turn(),
                default=True,
            ),
            pystray.MenuItem(
                self._wake_word_menu_title,
                lambda _icon, _item: self.toggle_wake_word(),
            ),
            pystray.MenuItem(
                "Stop Speaking",
                lambda _icon, _item: self.stop_speaking(log_request=True),
            ),
            pystray.MenuItem(
                "Reset Memory",
                lambda _icon, _item: self._on_reset_memory(),
            ),
            pystray.MenuItem(
                "Open Logs",
                lambda _icon, _item: _open_logs_file(),
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "Restart Jarvis",
                lambda _icon, _item: self.restart(),
            ),
            pystray.MenuItem(
                "Exit",
                lambda _icon, _item: self.request_manual_exit(),
            ),
        )

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def _on_process_exit(self) -> None:
        """Logs final process exit PID and reason on atexit (manual vs unexpected)."""
        if self._atexit_logged:
            return
        self._atexit_logged = True
        reason = self._exit_reason
        is_clean = reason in {"manual_exit", "restart"}
        try:
            logger.log_event(
                "process_exit",
                tier="TIER_1_AUTO",
                detail=(
                    f"pid={os.getpid()} reason={reason} "
                    f"shutdown_logged={self._shutdown_logged}"
                ),
                ok=is_clean,
            )
        except Exception:
            pass
        _flush_faulthandler()

    def request_manual_exit(self) -> None:
        """Marks an intentional user exit (stops watchdog restart) and shuts down cleanly."""
        self._exit_reason = "manual_exit"
        _write_manual_exit_sentinel()
        self.shutdown(reason="manual_exit")

    def restart(self) -> None:
        """Restarts Jarvis cleanly (via watchdog if active, else detached relaunch)."""
        self._exit_reason = "restart"
        under_watchdog = (os.getenv("JARVIS_WATCHDOG") or "").strip() == "1"
        logger.log_event(
            "tray_restart",
            tier="TIER_1_AUTO",
            detail=f"pid={os.getpid()} watchdog={under_watchdog} Restarting Jarvis tray.",
        )
        if under_watchdog:
            _clear_manual_exit_sentinel()
            self.shutdown(reason="restart")
            return
        script_path = PROJECT_DIR / "tray.py"
        creationflags = 0
        if sys.platform == "win32":
            creationflags = (
                getattr(subprocess, "DETACHED_PROCESS", 0)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                | getattr(subprocess, "CREATE_NO_WINDOW", 0)
            )
        # Release the single-instance mutex right before spawning so the new process acquires it cleanly.
        self._instance_lock.release()
        try:
            env = dict(os.environ)
            env["JARVIS_RESTARTED"] = "1"
            subprocess.Popen(
                [sys.executable, str(script_path)],
                cwd=str(PROJECT_DIR),
                env=env,
                creationflags=creationflags,
                close_fds=True,
                shell=False,
            )
        except Exception as exc:
            logger.log_event(
                "tray_restart_error",
                tier="TIER_1_AUTO",
                detail=f"pid={os.getpid()} {logger.redact_secrets(str(exc))}",
                ok=False,
            )
            self._notify("Jarvis", "Couldn't restart Jarvis.")
            return
        self.shutdown(reason="restart")

    def shutdown(self, *, reason: str | None = None) -> None:
        """Cleanly stops listeners, timer watcher, speech, workers, and the tray icon."""
        if reason and self._exit_reason != "manual_exit":
            self._exit_reason = reason
        with self._shutdown_lock:
            if self._shutting_down:
                return
            self._shutting_down = True

        self._shutdown_event.set()
        self._stop_listen_event.set()
        self.stop_speaking(log_request=False)
        self._hotkey_mgr.stop()
        self._wake_word_detector.stop()

        with self._workers_lock:
            workers = list(self._active_workers)
        for thread in workers:
            if thread is not threading.current_thread() and thread.is_alive():
                thread.join(timeout=1.5)

        self.reset_memory(reason="shutdown")
        self._overlay.shutdown()

        icon = self._icon
        self._icon = None
        if icon is not None:
            try:
                icon.visible = False
            except Exception:
                pass
            try:
                icon.stop()
            except Exception:
                pass

        self._instance_lock.release()
        self._shutdown_logged = True
        logger.log_event(
            "tray_shutdown",
            tier="TIER_1_AUTO",
            detail=f"pid={os.getpid()} reason={self._exit_reason} Clean shutdown complete.",
        )
        _flush_faulthandler()

    def run(self) -> None:
        """Starts background services and blocks in the pystray event loop."""
        _ensure_safe_stdio()
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        _enable_faulthandler()
        _install_crash_hooks()
        try:
            os.chdir(PROJECT_DIR)
        except OSError:
            pass

        if not self._instance_lock.acquire():
            msg = "Jarvis tray is already running; refusing to start a duplicate instance."
            logger.log_event("tray_duplicate_instance", tier="TIER_1_AUTO", detail=msg, ok=False)
            _safe_print(msg)
            return

        _clear_manual_exit_sentinel()
        try:
            import pystray
            from PIL import Image  # noqa: F401
        except ImportError as exc:
            self._instance_lock.release()
            msg = (
                "Missing tray dependencies. Install with: "
                "pip install pystray Pillow"
            )
            logger.log_event("tray_missing_dep", detail=f"{msg} ({exc})", ok=False)
            raise RuntimeError(msg) from exc

        logger.log_event(
            "tray_start",
            tier="TIER_1_AUTO",
            detail=f"pid={os.getpid()} model={self._gemini_model} hotkey={self.hotkey}",
        )

        atexit.register(self._on_process_exit)
        atexit.register(self.shutdown)
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(
                    sig,
                    lambda signum, _frame: self.shutdown(reason=f"signal_{signum}"),
                )
            except (ValueError, OSError):
                pass

        self._overlay.start()
        if _did_watchdog_auto_restart():
            self._overlay.show_badge("RESTARTED", _OVERLAY_BADGE_TTL_MS)
        self._hotkey_mgr.start()

        # Preload Whisper in the background without blocking tray icon creation or holding _turn_lock.
        threading.Thread(
            target=self._preload_whisper_worker,
            name="jarvis-whisper-warmup",
            daemon=True,
        ).start()

        # Preload Piper in the background so Edge TTS fallback avoids cold ONNX load mid-turn.
        threading.Thread(
            target=self._preload_piper_worker,
            name="jarvis-piper-warmup",
            daemon=True,
        ).start()

        # Start optional hands-free wake-word listener off the tray thread when enabled.
        if self._wake_word_enabled:
            self._spawn_worker("jarvis-wake-word-start", self._start_wake_word_worker)

        self._icon = pystray.Icon(
            name="jarvis",
            icon=self._get_icon_image(self.state),
            title=_STATE_TOOLTIPS.get(self.state, f"Jarvis — {self.state.value}"),
            menu=self._build_menu(),
        )
        try:
            self._icon.run()
        except KeyboardInterrupt:
            pass
        finally:
            self.shutdown()


def main() -> None:
    _ensure_safe_stdio()
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    _enable_faulthandler()
    _install_crash_hooks()
    try:
        os.chdir(PROJECT_DIR)
    except OSError:
        pass
    try:
        controller = JarvisTrayController()
        controller.run()
    except Exception as exc:
        import traceback

        try:
            logger.log_event(
                "tray_fatal_error",
                tier="TIER_1_AUTO",
                detail=(
                    f"pid={os.getpid()} "
                    f"{logger.redact_secrets(str(exc))} | "
                    f"{logger.redact_secrets(traceback.format_exc(limit=5))}"
                ),
                ok=False,
            )
        except Exception:
            pass
        _flush_faulthandler()
        _safe_print(f"Jarvis tray fatal error: {exc}")
        raise


if __name__ == "__main__":
    main()
