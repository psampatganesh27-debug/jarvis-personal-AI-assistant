from __future__ import annotations

import asyncio
import ctypes
import inspect
import os
import re
import subprocess
import tempfile
import threading
import time
import uuid
import wave
from collections.abc import Callable
from pathlib import Path
from typing import Any

import edge_tts
import logger
from logger import remove_file_quietly

DEFAULT_VOICE = "en-GB-RyanNeural"
PROJECT_DIR = Path(__file__).resolve().parent
DEFAULT_PIPER_MODEL_PATH = PROJECT_DIR / "models" / "piper" / "en_US-hfc_male-medium.onnx"
DEFAULT_LOCAL_ENGINE = "piper"
DEFAULT_EDGE_TTS_TIMEOUT_SEC = 6.0
DEFAULT_EDGE_TTS_CONNECT_TIMEOUT_SEC = 4.0
DEFAULT_EDGE_TTS_RECEIVE_TIMEOUT_SEC = 6.0
DEFAULT_EDGE_TTS_MAX_RETRIES = 1
DEFAULT_EDGE_TTS_RETRY_DELAY_SEC = 0.3
_VALID_LOCAL_ENGINES: frozenset[str] = frozenset({"piper", "edge", "off"})
_HOSTAPI_PREFERENCE: tuple[str, ...] = ("mme", "directsound", "wasapi")
_UNSET = object()

_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")
_NUMBER_MARKER_RE = re.compile(r"(?m)^\s*(\d+)[.)]\s+")
_BULLET_MARKER_RE = re.compile(r"(?m)^\s*[-*•–—]+\s+")
_STANDALONE_NUMBER_RE = re.compile(r"^\d+\.$")

_stop_event = threading.Event()

# Process-wide PiperVoice cache guarded by locks so concurrent callers never collide.
_piper_cache_lock = threading.Lock()
_piper_synth_lock = threading.Lock()
_piper_voice: Any | None = None
_piper_model_key: str | None = None
_piper_failed_key: str | None = None
_piper_last_error: str = ""
_edge_last_error: str = ""
_edge_comm_params: frozenset[str] | None = None


def _normalize_engine(raw: str | None, default: str = DEFAULT_LOCAL_ENGINE) -> str:
    val = (raw or "").strip().lower()
    if not val:
        return default
    if val in {"none", "disabled", "0", "false", "silent"}:
        return "off"
    return val if val in _VALID_LOCAL_ENGINES else default


def get_local_engine() -> str:
    """Returns configured local TTS backend (JARVIS_TTS_LOCAL_ENGINE -> JARVIS_TTS_ENGINE -> piper)."""
    raw = os.getenv("JARVIS_TTS_LOCAL_ENGINE")
    if raw is None or not raw.strip():
        raw = os.getenv("JARVIS_TTS_ENGINE")
    return _normalize_engine(raw, DEFAULT_LOCAL_ENGINE)


def get_gemini_engine() -> str:
    """Returns configured Gemini TTS backend (JARVIS_GEMINI_TTS_ENGINE -> JARVIS_TTS_ENGINE -> piper)."""
    raw = os.getenv("JARVIS_GEMINI_TTS_ENGINE")
    if raw is None or not raw.strip():
        raw = os.getenv("JARVIS_TTS_ENGINE")
    return _normalize_engine(raw, DEFAULT_LOCAL_ENGINE)


def get_piper_model_path() -> Path:
    """Resolves JARVIS_PIPER_MODEL_PATH (default: models/piper/en_US-hfc_male-medium.onnx)."""
    raw = (os.getenv("JARVIS_PIPER_MODEL_PATH") or "").strip()
    if not raw:
        return DEFAULT_PIPER_MODEL_PATH
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        return (PROJECT_DIR / candidate).resolve()
    return candidate


def get_edge_timeout_sec() -> float:
    """Reads per-chunk Edge TTS timeout from JARVIS_EDGE_TTS_TIMEOUT_SEC (default: 6.0s)."""
    raw = (os.getenv("JARVIS_EDGE_TTS_TIMEOUT_SEC") or str(DEFAULT_EDGE_TTS_TIMEOUT_SEC)).strip()
    try:
        val = float(raw)
    except ValueError:
        val = DEFAULT_EDGE_TTS_TIMEOUT_SEC
    return max(1.0, min(60.0, val))


def _get_edge_int_timeout(env_name: str, default: float) -> int:
    raw = (os.getenv(env_name) or str(default)).strip()
    try:
        val = float(raw)
    except ValueError:
        val = default
    return max(1, min(60, int(round(val))))


def get_edge_connect_timeout_sec() -> int:
    """Reads Edge TTS connect_timeout (int, default: 4s) from JARVIS_EDGE_TTS_CONNECT_TIMEOUT_SEC."""
    return _get_edge_int_timeout(
        "JARVIS_EDGE_TTS_CONNECT_TIMEOUT_SEC", DEFAULT_EDGE_TTS_CONNECT_TIMEOUT_SEC
    )


def get_edge_receive_timeout_sec() -> int:
    """Reads Edge TTS receive_timeout (int, default: 6s) from JARVIS_EDGE_TTS_RECEIVE_TIMEOUT_SEC."""
    return _get_edge_int_timeout(
        "JARVIS_EDGE_TTS_RECEIVE_TIMEOUT_SEC", DEFAULT_EDGE_TTS_RECEIVE_TIMEOUT_SEC
    )


def get_edge_max_retries() -> int:
    """Reads Edge TTS max_retries (default: 1) from JARVIS_EDGE_TTS_MAX_RETRIES."""
    raw = (os.getenv("JARVIS_EDGE_TTS_MAX_RETRIES") or str(DEFAULT_EDGE_TTS_MAX_RETRIES)).strip()
    try:
        val = int(raw)
    except ValueError:
        val = DEFAULT_EDGE_TTS_MAX_RETRIES
    return max(0, min(5, val))


def get_edge_retry_delay_sec() -> float:
    """Reads Edge TTS retry_delay (default: 0.3s) from JARVIS_EDGE_TTS_RETRY_DELAY_SEC."""
    raw = (
        os.getenv("JARVIS_EDGE_TTS_RETRY_DELAY_SEC") or str(DEFAULT_EDGE_TTS_RETRY_DELAY_SEC)
    ).strip()
    try:
        val = float(raw)
    except ValueError:
        val = DEFAULT_EDGE_TTS_RETRY_DELAY_SEC
    return max(0.0, min(5.0, val))


def get_edge_last_error() -> str:
    """Returns the last Edge TTS synthesis error string (empty if none)."""
    return _edge_last_error


def get_tts_output_device_spec() -> int | str | None:
    """Returns configured TTS output device from JARVIS_TTS_OUTPUT_DEVICE or JARVIS_TTS_LAPTOP_SPEAKER."""
    raw = (os.getenv("JARVIS_TTS_OUTPUT_DEVICE") or "").strip()
    if raw:
        return int(raw) if raw.isdigit() else raw
    laptop_flag = (os.getenv("JARVIS_TTS_LAPTOP_SPEAKER") or "").strip().lower()
    if laptop_flag in {"1", "true", "yes", "on"}:
        return "Speakers (Realtek"
    return None


def _out_hostapi_name(info: dict[str, Any], hostapis: list[dict[str, Any]]) -> str:
    try:
        idx = int(info.get("hostapi", -1))
        if 0 <= idx < len(hostapis):
            return str(hostapis[idx].get("name", ""))
    except Exception:
        pass
    return ""


def _out_hostapi_rank(api_name: str) -> int:
    lower = (api_name or "").lower()
    for rank, token in enumerate(_HOSTAPI_PREFERENCE):
        if token in lower:
            return rank
    return len(_HOSTAPI_PREFERENCE)


def resolve_output_device(
    spec: Any = _UNSET,
    sd: Any | None = None,
) -> tuple[int | None, str]:
    """Resolves a non-WDM-KS output device index and description for TTS/ack playback.

    Returns (None, 'default') when no explicit output device is configured, or
    (None, reason) if the requested device cannot be resolved safely.
    """
    target = get_tts_output_device_spec() if spec is _UNSET else spec
    if target is None:
        return None, "default"

    if sd is None:
        try:
            import sounddevice as sd_mod

            sd = sd_mod
        except Exception as exc:
            return None, f"sounddevice_unavailable:{exc}"

    try:
        devices = list(sd.query_devices())
    except Exception as exc:
        if isinstance(target, int):
            return target, f"index={target}"
        return None, f"query_devices_failed:{exc}"
    try:
        hostapis = list(sd.query_hostapis())
    except Exception:
        hostapis = []

    if isinstance(target, int):
        if 0 <= target < len(devices):
            info = devices[target]
            api = _out_hostapi_name(info, hostapis)
            try:
                max_out = int(info.get("max_output_channels", 0))
            except Exception:
                max_out = 0
            if max_out > 0 and "wdm-ks" not in api.lower():
                name = str(info.get("name", "unknown"))
                return target, f"index={target} name={name!r} api={api or 'unknown'!r}"
            return None, f"rejected_output_index={target} api={api or 'unknown'!r}"
        return None, f"invalid_output_index={target}"

    cleaned = str(target).strip()
    if not cleaned:
        return None, "default"
    if cleaned.isdigit():
        return resolve_output_device(int(cleaned), sd=sd)

    needle = cleaned.lower()
    exact: list[tuple[int, int]] = []
    partial: list[tuple[int, int]] = []
    for idx, info in enumerate(devices):
        try:
            max_out = int(info.get("max_output_channels", 0))
            name = str(info.get("name", ""))
        except Exception:
            continue
        if max_out <= 0:
            continue
        api = _out_hostapi_name(info, hostapis)
        if "wdm-ks" in api.lower():
            continue
        lower_name = name.lower()
        rank = _out_hostapi_rank(api)
        if lower_name == needle:
            exact.append((rank, idx))
        elif needle in lower_name:
            partial.append((rank, idx))

    chosen_list = exact or partial
    if not chosen_list:
        return None, f"output_device_not_found:{cleaned!r}"
    chosen_list.sort()
    chosen_idx = chosen_list[0][1]
    info = devices[chosen_idx]
    name = str(info.get("name", "unknown"))
    api = _out_hostapi_name(info, hostapis) or "unknown"
    return chosen_idx, f"index={chosen_idx} name={name!r} api={api!r}"


def _get_edge_communicate_params() -> frozenset[str]:
    global _edge_comm_params
    if _edge_comm_params is None:
        try:
            _edge_comm_params = frozenset(inspect.signature(edge_tts.Communicate.__init__).parameters)
        except Exception:
            _edge_comm_params = frozenset()
    return _edge_comm_params


def _format_edge_error(exc: Exception) -> str:
    msg = str(exc).strip()
    return f"{type(exc).__name__}: {msg}" if msg else type(exc).__name__


def warmup_piper(model_path: Path | None = None) -> bool:
    """Loads and caches PiperVoice once if available; safe for background startup warmup."""
    return _get_or_load_piper_voice(model_path) is not None


def get_piper_last_error() -> str:
    """Returns the last Piper load/synthesis error message (empty if none)."""
    return _piper_last_error


def reset_piper_cache() -> None:
    """Clears the cached PiperVoice instance and error state."""
    global _piper_voice, _piper_model_key, _piper_failed_key, _piper_last_error
    with _piper_cache_lock:
        _piper_voice = None
        _piper_model_key = None
        _piper_failed_key = None
        _piper_last_error = ""


def _get_or_load_piper_voice(model_path: Path | None = None) -> Any | None:
    """Loads and caches a single PiperVoice instance per process (thread-safe)."""
    global _piper_voice, _piper_model_key, _piper_failed_key, _piper_last_error
    resolved = model_path if model_path is not None else get_piper_model_path()
    key = str(resolved)

    with _piper_cache_lock:
        if _piper_voice is not None and _piper_model_key == key:
            return _piper_voice
        if _piper_failed_key == key:
            return None

        if not resolved.exists():
            _piper_last_error = f"piper_model_missing: {resolved}"
            _piper_failed_key = key
            return None

        try:
            from piper.voice import PiperVoice  # type: ignore[import-not-found]
        except Exception as exc:
            _piper_last_error = f"piper_import_error: {exc}"
            _piper_failed_key = key
            return None

        try:
            json_config = resolved.with_name(resolved.name + ".json")
            sig = inspect.signature(PiperVoice.load)
            if "config_path" in sig.parameters and json_config.exists():
                loaded = PiperVoice.load(str(resolved), config_path=str(json_config))
            else:
                loaded = PiperVoice.load(str(resolved))
            _piper_voice = loaded
            _piper_model_key = key
            _piper_failed_key = None
            _piper_last_error = ""
            return loaded
        except Exception as exc:
            _piper_last_error = f"piper_load_error: {exc}"
            _piper_failed_key = key
            return None


def synthesize_piper_wav(
    text: str,
    output_path: Path,
    *,
    model_path: Path | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> bool:
    """Synthesizes speech to a PCM WAV file using the cached PiperVoice instance."""
    global _piper_last_error

    def _cancelled() -> bool:
        return is_stop_requested() or bool(cancel_check and cancel_check())

    cleaned = _clean_for_speech(text)
    if not cleaned or _cancelled():
        return False

    piper_voice = _get_or_load_piper_voice(model_path)
    if piper_voice is None or _cancelled():
        return False

    try:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with _piper_synth_lock:
            if _cancelled():
                return False
            with wave.open(str(output_path), "wb") as wf:
                if callable(getattr(piper_voice, "synthesize_wav", None)):
                    # piper-tts >= 1.3 API
                    piper_voice.synthesize_wav(cleaned, wf)
                elif callable(getattr(piper_voice, "synthesize", None)):
                    params = inspect.signature(piper_voice.synthesize).parameters
                    if "wav_file" in params or len(params) >= 2:
                        # piper-tts 1.2 API: synthesize(text, wav_file)
                        piper_voice.synthesize(cleaned, wf)
                    else:
                        # piper-tts >= 1.3 iterable AudioChunk API
                        header_set = False
                        for chunk in piper_voice.synthesize(cleaned):
                            if _cancelled():
                                break
                            if not header_set:
                                sr = int(
                                    getattr(
                                        chunk,
                                        "sample_rate",
                                        getattr(getattr(piper_voice, "config", None), "sample_rate", 22050),
                                    )
                                )
                                sw = int(getattr(chunk, "sample_width", 2))
                                ch = int(getattr(chunk, "sample_channels", 1))
                                wf.setnchannels(ch)
                                wf.setsampwidth(sw)
                                wf.setframerate(sr)
                                header_set = True
                            audio_bytes = getattr(chunk, "audio_int16_bytes", None)
                            if audio_bytes is None:
                                audio_bytes = bytes(chunk)
                            wf.writeframes(audio_bytes)
                elif callable(getattr(piper_voice, "synthesize_stream_raw", None)):
                    sr = int(
                        getattr(getattr(piper_voice, "config", None), "sample_rate", 22050)
                    )
                    wf.setnchannels(1)
                    wf.setsampwidth(2)
                    wf.setframerate(sr)
                    for raw_bytes in piper_voice.synthesize_stream_raw(cleaned):
                        if _cancelled():
                            break
                        wf.writeframes(raw_bytes)
                else:
                    _piper_last_error = "piper_unsupported_api"
                    remove_file_quietly(output_path)
                    return False

        if _cancelled():
            remove_file_quietly(output_path)
            return False
        ok = output_path.exists() and output_path.stat().st_size > 44
        if not ok:
            _piper_last_error = "piper_empty_wav"
            remove_file_quietly(output_path)
        return ok
    except Exception as exc:
        _piper_last_error = f"piper_synth_error: {exc}"
        remove_file_quietly(output_path)
        return False


def request_stop() -> None:
    """Requests immediate cancellation of any in-flight synthesis or playback."""
    _stop_event.set()


def clear_stop() -> None:
    """Clears the cancellation flag before starting a new utterance."""
    _stop_event.clear()


def is_stop_requested() -> bool:
    """Returns True if stop has been requested for the active utterance."""
    return _stop_event.is_set()


def _clean_for_speech(text: str) -> str:
    cleaned = re.sub(r"```.*?```", " code block ", text or "", flags=re.DOTALL)
    # Normalize numbered list prefixes like "1) " / "2. " into clean "1. " / "2. "
    # so they stay attached to their item text with a natural pause.
    cleaned = _NUMBER_MARKER_RE.sub(r"\1. ", cleaned)
    # Strip markdown bullet markers cleanly.
    cleaned = _BULLET_MARKER_RE.sub("", cleaned)
    cleaned = re.sub(r"\*\*(.*?)\*\*|__(.*?)__", r"\1\2", cleaned)
    cleaned = cleaned.replace("`", "")
    cleaned = re.sub(r"[#*_~]+", "", cleaned)
    cleaned = re.sub(r"(?<!\w)-|-(?!\w)", " ", cleaned)
    return " ".join(cleaned.split()).strip()


def _split_chunks(text: str, max_chunks: int = 6) -> list[str]:
    """Splits text into speech chunks, keeping numbered items attached and coalescing < 70 chars."""
    raw_parts = [s.strip() for s in _SENTENCE_SPLIT_RE.split((text or "").strip()) if s.strip()]
    if not raw_parts:
        return []

    # Keep standalone numbered markers like "1.", "2.", "10." attached to their following text.
    sentences: list[str] = []
    pending_prefix = ""
    for part in raw_parts:
        if _STANDALONE_NUMBER_RE.fullmatch(part):
            pending_prefix = f"{pending_prefix} {part}".strip()
            continue
        if pending_prefix:
            sentences.append(f"{pending_prefix} {part}".strip())
            pending_prefix = ""
        else:
            sentences.append(part)
    if pending_prefix:
        if sentences:
            sentences[-1] = f"{sentences[-1]} {pending_prefix}".strip()
        else:
            sentences.append(pending_prefix)

    if len(sentences) <= 1:
        return sentences

    # Coalesce short fragments (< 70 chars) so edge-tts makes fewer network calls.
    chunks: list[str] = []
    buf = ""
    for sentence in sentences:
        if not buf:
            buf = sentence
            continue
        candidate = f"{buf} {sentence}".strip()
        if len(candidate) < 70 or len(buf) < 70:
            if len(chunks) + 1 < max_chunks or len(candidate) < 180:
                buf = candidate
                continue
        chunks.append(buf)
        buf = sentence
    if buf:
        chunks.append(buf)

    if len(chunks) > max_chunks:
        head = chunks[: max_chunks - 1]
        tail = " ".join(chunks[max_chunks - 1 :])
        return head + [tail]
    return chunks


async def _synthesize(
    text: str,
    output_path: Path,
    voice: str,
    rate: str | None = None,
    timeout_sec: float | None = None,
) -> None:
    global _edge_last_error
    kwargs: dict[str, Any] = {"voice": voice}
    if rate:
        kwargs["rate"] = rate
    supported = _get_edge_communicate_params()
    if "connect_timeout" in supported:
        kwargs["connect_timeout"] = get_edge_connect_timeout_sec()
    if "receive_timeout" in supported:
        kwargs["receive_timeout"] = get_edge_receive_timeout_sec()
    if "max_retries" in supported:
        kwargs["max_retries"] = get_edge_max_retries()
    if "retry_delay" in supported:
        kwargs["retry_delay"] = get_edge_retry_delay_sec()
    timeout = get_edge_timeout_sec() if timeout_sec is None else max(1.0, float(timeout_sec))
    communicate = edge_tts.Communicate(text, **kwargs)
    try:
        await asyncio.wait_for(communicate.save(str(output_path)), timeout=timeout)
        _edge_last_error = ""
    except Exception as exc:
        _edge_last_error = (
            f"TimeoutError after {timeout:.1f}s"
            if isinstance(exc, asyncio.TimeoutError)
            else _format_edge_error(exc)
        )
        raise


def _synthesize_sync(
    text: str,
    output_path: Path,
    voice: str = DEFAULT_VOICE,
    rate: str | None = None,
    timeout_sec: float | None = None,
) -> None:
    if is_stop_requested():
        return
    asyncio.run(_synthesize(text, output_path, voice, rate=rate, timeout_sec=timeout_sec))


async def synthesize_chunks_async(
    chunks: list[str],
    output_paths: list[Path],
    voice: str = DEFAULT_VOICE,
    *,
    concurrency: int = 2,
    rate: str | None = None,
    on_chunk_ready: Callable[[int, bool], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> list[bool]:
    """Synthesizes multiple chunks on a single event loop with bounded concurrency."""
    global _edge_last_error
    _edge_last_error = ""
    sem = asyncio.Semaphore(max(1, int(concurrency)))
    results = [False] * len(chunks)

    def _cancelled() -> bool:
        return is_stop_requested() or bool(cancel_check and cancel_check())

    async def _one(idx: int, chunk: str, out_path: Path) -> None:
        global _edge_last_error
        ok = False
        try:
            async with sem:
                if _cancelled():
                    return
                await _synthesize(chunk, out_path, voice, rate=rate)
                if _cancelled():
                    remove_file_quietly(out_path)
                    return
                ok = out_path.exists() and out_path.stat().st_size > 0
                results[idx] = ok
        except Exception as exc:
            if not _edge_last_error:
                _edge_last_error = _format_edge_error(exc)
            remove_file_quietly(out_path)
            raise
        finally:
            if on_chunk_ready is not None:
                on_chunk_ready(idx, ok)

    tasks = [
        asyncio.create_task(_one(i, chunks[i], output_paths[i]))
        for i in range(len(chunks))
    ]
    try:
        # Preserve order so chunk 0 starts promptly while semaphore=2 prefetches chunk 1.
        await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
    return results


def _synthesize_many(
    chunks: list[str],
    output_paths: list[Path],
    voice: str = DEFAULT_VOICE,
    *,
    concurrency: int = 2,
    rate: str | None = None,
    on_chunk_ready: Callable[[int, bool], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> list[bool]:
    """Runs synthesize_chunks_async on a single reusable asyncio event loop."""
    if not chunks:
        return []
    return asyncio.run(
        synthesize_chunks_async(
            chunks,
            output_paths,
            voice=voice,
            concurrency=concurrency,
            rate=rate,
            on_chunk_ready=on_chunk_ready,
            cancel_check=cancel_check,
        )
    )


def _play_mci_file(
    media_path: Path,
    mci_type: str,
    *,
    stop_event: threading.Event | None = None,
    on_start: Callable[[], None] | None = None,
    ignore_stop: bool = False,
) -> bool:
    """Fast Windows audio playback via winmm MCI on the active output device."""
    if os.name != "nt":
        return False

    ev = stop_event if stop_event is not None else _stop_event

    def _stopped() -> bool:
        if ignore_stop:
            return bool(stop_event is not None and stop_event.is_set())
        return is_stop_requested() or ev.is_set()

    try:
        winmm = ctypes.windll.winmm
        alias = f"jarvis_{uuid.uuid4().hex[:8]}"
        buf = ctypes.create_unicode_buffer(256)

        def mci(cmd: str) -> int:
            return int(winmm.mciSendStringW(cmd, buf, len(buf), 0))

        open_cmd = f'open "{media_path}" type {mci_type} alias {alias}'
        if mci(open_cmd) != 0:
            return False

        try:
            if _stopped():
                return True
            if mci(f"play {alias}") != 0:
                return False
            if callable(on_start):
                try:
                    on_start()
                except Exception:
                    pass

            # Brief cancellable wait so MCI mode leaves 'not ready' without wasting latency.
            ev.wait(timeout=0.015)
            deadline = time.monotonic() + 120.0
            while time.monotonic() < deadline and not _stopped():
                buf.value = ""
                rc = mci(f"status {alias} mode")
                mode = buf.value.strip().lower()
                if rc != 0 or mode in {"", "stopped"}:
                    break
                ev.wait(timeout=0.02)
            if _stopped():
                mci(f"stop {alias}")
            return True
        finally:
            try:
                mci(f"stop {alias}")
                mci(f"close {alias}")
            except Exception:
                pass
    except Exception:
        return False


def _play_mp3_mci(
    mp3_path: Path,
    *,
    stop_event: threading.Event | None = None,
    on_start: Callable[[], None] | None = None,
) -> bool:
    """Fast Windows MP3 playback via winmm MCI (avoids WPF PresentationCore cold start)."""
    return _play_mci_file(mp3_path, "mpegvideo", stop_event=stop_event, on_start=on_start)


def _play_wav_sounddevice(
    wav_path: Path,
    *,
    device: int | None,
    stop_event: threading.Event | None = None,
    on_start: Callable[[], None] | None = None,
    ignore_stop: bool = False,
) -> bool:
    """Plays a WAV file directly on a chosen sounddevice output device in cancellable blocks."""
    ev = stop_event if stop_event is not None else _stop_event

    def _stopped() -> bool:
        if ignore_stop:
            return bool(stop_event is not None and stop_event.is_set())
        return is_stop_requested() or ev.is_set()

    if _stopped():
        return True
    import numpy as np
    import sounddevice as sd

    with wave.open(str(wav_path), "rb") as wf:
        sr = wf.getframerate()
        channels = wf.getnchannels()
        frames = wf.readframes(wf.getnframes())
    if not frames:
        return False
    audio = np.frombuffer(frames, dtype=np.int16).reshape(-1, channels)
    block = max(256, int(sr * 0.05))
    stream_kwargs: dict[str, Any] = {
        "samplerate": sr,
        "channels": channels,
        "dtype": "int16",
    }
    if device is not None:
        stream_kwargs["device"] = device
    with sd.OutputStream(**stream_kwargs) as stream:
        if callable(on_start):
            try:
                on_start()
            except Exception:
                pass
        for offset in range(0, len(audio), block):
            if _stopped():
                break
            stream.write(audio[offset : offset + block])
    return True


def play_wav_mci(
    wav_path: Path,
    *,
    stop_event: threading.Event | None = None,
    on_start: Callable[[], None] | None = None,
    ignore_stop: bool = False,
) -> bool:
    """Plays a WAV on the configured laptop speaker (via sounddevice) or default MCI output."""
    requested_spec = get_tts_output_device_spec()
    if requested_spec is not None:
        device_idx, device_desc = resolve_output_device(requested_spec)
        if device_idx is not None:
            logger.log_event(
                "tts_output_device",
                tier="TIER_1_AUTO",
                detail=f"backend=sounddevice device={device_desc}",
            )
            try:
                return _play_wav_sounddevice(
                    wav_path,
                    device=device_idx,
                    stop_event=stop_event,
                    on_start=on_start,
                    ignore_stop=ignore_stop,
                )
            except Exception as exc:
                logger.log_event(
                    "tts_output_fallback",
                    tier="TIER_1_AUTO",
                    detail=(
                        f"failed_device={device_desc} "
                        f"error={logger.redact_secrets(str(exc))} fallback=mci_default"
                    ),
                    ok=False,
                )
        else:
            logger.log_event(
                "tts_output_fallback",
                tier="TIER_1_AUTO",
                detail=f"requested={requested_spec!r} reason={device_desc} fallback=mci_default",
                ok=False,
            )

    if _play_mci_file(
        wav_path,
        "waveaudio",
        stop_event=stop_event,
        on_start=on_start,
        ignore_stop=ignore_stop,
    ):
        return True
    # Fallback: sounddevice playback on default output if MCI waveaudio fails.
    ev = stop_event if stop_event is not None else _stop_event
    if not ignore_stop and (is_stop_requested() or ev.is_set()):
        return True
    if ignore_stop and stop_event is not None and stop_event.is_set():
        return True
    try:
        return _play_wav_sounddevice(
            wav_path,
            device=None,
            stop_event=stop_event,
            on_start=on_start,
            ignore_stop=ignore_stop,
        )
    except Exception:
        return False


def _play_mp3_windows_fallback(mp3_path: Path) -> bool:
    """Bounded PowerShell MediaPlayer fallback; returns False cleanly on device errors."""
    if is_stop_requested():
        return True
    escaped = str(mp3_path).replace("'", "''")
    ps_script = (
        "$ErrorActionPreference = 'Stop'; "
        "Add-Type -AssemblyName presentationCore; "
        "$player = New-Object System.Windows.Media.MediaPlayer; "
        "try { "
        f"  $player.Open([Uri]::new('{escaped}')); "
        "  $player.Play(); "
        "  $waitedMs = 0; "
        "  while (-not $player.NaturalDuration.HasTimeSpan -and $waitedMs -lt 4000) { "
        "    Start-Sleep -Milliseconds 60; $waitedMs += 60 "
        "  }; "
        "  if ($player.NaturalDuration.HasTimeSpan) { "
        "    $totalMs = [int][math]::Ceiling($player.NaturalDuration.TimeSpan.TotalMilliseconds) + 150; "
        "    $elapsed = 0; "
        "    while ($elapsed -lt $totalMs) { "
        "      $step = [math]::Min(150, $totalMs - $elapsed); "
        "      Start-Sleep -Milliseconds $step; $elapsed += $step "
        "    } "
        "  } else { "
        "    Start-Sleep -Milliseconds 600 "
        "  } "
        "} finally { "
        "  try { $player.Stop() } catch {}; "
        "  try { $player.Close() } catch {} "
        "}"
    )
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-STA", "-Command", ps_script],
            capture_output=True,
            text=True,
            timeout=45,
            check=False,
            creationflags=creationflags,
        )
        return proc.returncode == 0
    except (subprocess.TimeoutExpired, OSError):
        return False


def _play_mp3(
    mp3_path: Path,
    *,
    stop_event: threading.Event | None = None,
    on_start: Callable[[], None] | None = None,
) -> None:
    ev = stop_event if stop_event is not None else _stop_event
    if is_stop_requested() or ev.is_set():
        return
    try:
        if not _play_mp3_mci(mp3_path, stop_event=stop_event, on_start=on_start):
            if not (is_stop_requested() or ev.is_set()):
                if callable(on_start):
                    try:
                        on_start()
                    except Exception:
                        pass
                _play_mp3_windows_fallback(mp3_path)
    except Exception:
        # Switched or missing audio output device must never crash caller threads.
        pass


def _speak_with_piper(
    text: str,
    *,
    stop_event: threading.Event | None = None,
    on_start: Callable[[], None] | None = None,
) -> bool:
    """Synthesizes and plays text with the cached local PiperVoice via MCI."""
    ev = stop_event if stop_event is not None else _stop_event

    def _cancelled() -> bool:
        return is_stop_requested() or ev.is_set()

    if _cancelled():
        return True
    tmp_wav = Path(tempfile.gettempdir()) / f"jarvis_piper_{uuid.uuid4().hex}.wav"
    try:
        ok = synthesize_piper_wav(text, tmp_wav, cancel_check=_cancelled)
        if not ok:
            return _cancelled()
        if _cancelled():
            return True
        return play_wav_mci(tmp_wav, stop_event=stop_event, on_start=on_start)
    except Exception:
        return False
    finally:
        remove_file_quietly(tmp_wav)


def _speak_with_edge(
    text: str,
    voice: str = DEFAULT_VOICE,
    *,
    stop_event: threading.Event | None = None,
    on_start: Callable[[], None] | None = None,
) -> tuple[bool, list[str]]:
    """Speaks text using pipelined Edge TTS.

    Returns (succeeded_or_cancelled, failed_chunks) so callers can fall back to Piper
    for any unsynthesized tail without repeating already-spoken audio.
    """
    ev = stop_event if stop_event is not None else _stop_event
    abort_prefetch = threading.Event()

    def _cancelled() -> bool:
        return is_stop_requested() or ev.is_set()

    def _prefetch_cancelled() -> bool:
        return _cancelled() or abort_prefetch.is_set()

    chunks = _split_chunks(text)
    if not chunks:
        return True, []

    tmp_dir = Path(tempfile.gettempdir())
    paths = [tmp_dir / f"jarvis_{uuid.uuid4().hex}.mp3" for _ in chunks]
    ready_events = [threading.Event() for _ in chunks]
    failed_chunks: list[str] = []
    played_any = False

    def _on_ready(idx: int, _ok: bool) -> None:
        ready_events[idx].set()

    def _batch_worker() -> None:
        try:
            _synthesize_many(
                chunks,
                paths,
                voice=voice,
                concurrency=2,
                on_chunk_ready=_on_ready,
                cancel_check=_prefetch_cancelled,
            )
        except Exception:
            pass
        finally:
            for ready_ev in ready_events:
                ready_ev.set()

    worker = threading.Thread(target=_batch_worker, name="jarvis-tts-batch", daemon=True)
    worker.start()

    try:
        for i, chunk in enumerate(chunks):
            if _cancelled():
                abort_prefetch.set()
                return True, []
            while not ready_events[i].is_set():
                if _cancelled():
                    abort_prefetch.set()
                    return True, []
                ready_events[i].wait(timeout=0.025)
            if _cancelled():
                abort_prefetch.set()
                return True, []
            if not paths[i].exists() or paths[i].stat().st_size == 0:
                failed_chunks.append(chunk)
                # Once Edge fails (offline/timeout), avoid waiting on remaining chunks.
                if not played_any:
                    abort_prefetch.set()
                    failed_chunks.extend(chunks[i + 1 :])
                    break
                continue
            _play_mp3(paths[i], stop_event=stop_event, on_start=on_start)
            played_any = True
            remove_file_quietly(paths[i])
        return not failed_chunks, failed_chunks
    finally:
        abort_prefetch.set()
        worker.join(timeout=2)
        for p in paths:
            remove_file_quietly(p)


def speak(
    text: str,
    voice: str = DEFAULT_VOICE,
    *,
    local: bool = False,
    stop_event: threading.Event | None = None,
    on_start: Callable[[], None] | None = None,
) -> str:
    """Speaks text using Piper by default for both local and Gemini replies (Edge via env override).

    Returns the backend used: 'piper', 'edge', 'off', or 'silent'.
    """
    if stop_event is None:
        clear_stop()
    spoken = _clean_for_speech(text)
    if not spoken:
        return "silent"

    engine = get_local_engine() if local else get_gemini_engine()
    if engine == "off":
        return "off"
    if engine == "piper":
        if _speak_with_piper(spoken, stop_event=stop_event, on_start=on_start):
            return "piper"
        ok, _failed = _speak_with_edge(
            spoken, voice=voice, stop_event=stop_event, on_start=on_start
        )
        return "edge" if ok else "silent"
    # engine == "edge" (explicit env override)
    ok, failed = _speak_with_edge(
        spoken, voice=voice, stop_event=stop_event, on_start=on_start
    )
    if ok:
        return "edge"
    fallback_text = " ".join(failed) if failed else spoken
    if _speak_with_piper(fallback_text, stop_event=stop_event, on_start=on_start):
        return "piper"
    if _piper_last_error:
        print(f"Jarvis [voice warning]: Edge TTS failed; Piper unavailable ({_piper_last_error})")
    return "silent"
