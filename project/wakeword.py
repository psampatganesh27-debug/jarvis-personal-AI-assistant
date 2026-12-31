"""Optional, local hands-free wake-word detector using openwakeword.

Runs a dedicated daemon thread reading 16 kHz mono int16 PCM in ~80 ms frames
from sounddevice.InputStream. Fails gracefully with a warning if openwakeword
or sounddevice is not installed so Jarvis continues to work via hotkey.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable
from typing import Any

import logger

DEFAULT_MODEL_NAME = "hey_jarvis"
DEFAULT_SAMPLE_RATE = 16000
DEFAULT_FRAME_SAMPLES = 1280  # 80 ms at 16 kHz (native openwakeword chunk size)
DEFAULT_THRESHOLD = 0.5
DEFAULT_COOLDOWN_SEC = 2.0
DEFAULT_REPLY = "Yes?"
DEFAULT_INPUT_DEVICE = 2
DEFAULT_NEAR_MISS_MIN = 0.25
DEFAULT_NEAR_MISS_INTERVAL_SEC = 1.5
DEFAULT_STALL_TIMEOUT_SEC = 4.0
DEFAULT_ERROR_LOG_INTERVAL_SEC = 2.0

_HOSTAPI_PREFERENCE: tuple[str, ...] = ("mme", "directsound", "wasapi")

_UNSET = object()

WakeCallback = Callable[[str, float], None]


def get_wake_word_enabled() -> bool:
    """Reads JARVIS_WAKE_WORD env var (default: False)."""
    raw = os.getenv("JARVIS_WAKE_WORD")
    if raw is None:
        return False
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def get_wake_word_threshold() -> float:
    """Reads JARVIS_WAKE_WORD_THRESHOLD env var (default: 0.5, clamped to (0, 1])."""
    raw = (os.getenv("JARVIS_WAKE_WORD_THRESHOLD") or str(DEFAULT_THRESHOLD)).strip()
    try:
        val = float(raw)
    except ValueError:
        val = DEFAULT_THRESHOLD
    if val <= 0.0:
        return DEFAULT_THRESHOLD
    return min(1.0, val)


def get_wake_word_device() -> int | str:
    """Reads JARVIS_WAKE_WORD_DEVICE env var (index or name; defaults to 2)."""
    raw = (os.getenv("JARVIS_WAKE_WORD_DEVICE") or "").strip()
    if not raw:
        return DEFAULT_INPUT_DEVICE
    if raw.isdigit():
        return int(raw)
    return raw


def get_wake_word_reply() -> str:
    """Reads JARVIS_WAKE_WORD_REPLY env var (default: 'Yes?')."""
    raw = os.getenv("JARVIS_WAKE_WORD_REPLY")
    if raw is None:
        return DEFAULT_REPLY
    return raw.strip()


def get_near_miss_min() -> float:
    """Reads JARVIS_WAKE_WORD_NEAR_MISS_MIN env var (default: 0.25, clamped to [0, 1))."""
    raw = (os.getenv("JARVIS_WAKE_WORD_NEAR_MISS_MIN") or str(DEFAULT_NEAR_MISS_MIN)).strip()
    try:
        val = float(raw)
    except ValueError:
        val = DEFAULT_NEAR_MISS_MIN
    return max(0.0, min(0.99, val))


def get_stall_timeout_sec() -> float:
    """Reads JARVIS_WAKE_WORD_STALL_SEC env var (default: 4.0s, clamped to [1, 30])."""
    raw = (os.getenv("JARVIS_WAKE_WORD_STALL_SEC") or str(DEFAULT_STALL_TIMEOUT_SEC)).strip()
    try:
        val = float(raw)
    except ValueError:
        val = DEFAULT_STALL_TIMEOUT_SEC
    return max(1.0, min(30.0, val))


def _get_hostapi_name(info: dict[str, Any], hostapis: list[dict[str, Any]]) -> str:
    try:
        idx = int(info.get("hostapi", -1))
        if 0 <= idx < len(hostapis):
            return str(hostapis[idx].get("name", ""))
    except Exception:
        pass
    return ""


def _is_wdm_ks_api(api_name: str) -> bool:
    return "wdm-ks" in (api_name or "").lower()


def _hostapi_rank(api_name: str) -> int:
    lower = (api_name or "").lower()
    for rank, token in enumerate(_HOSTAPI_PREFERENCE):
        if token in lower:
            return rank
    return len(_HOSTAPI_PREFERENCE)


def describe_audio_device(device: int | str | None, sd: Any) -> str:
    """Formats a human-readable audio device description including host API."""
    if device is None:
        return "default"
    if not isinstance(device, int):
        return f"spec={device!r}"
    try:
        devices = list(sd.query_devices())
    except Exception:
        return f"index={device}"
    try:
        hostapis = list(sd.query_hostapis())
    except Exception:
        hostapis = []
    if 0 <= device < len(devices):
        info = devices[device]
        name = str(info.get("name", "unknown"))
        api = _get_hostapi_name(info, hostapis) or "unknown"
        return f"index={device} name={name!r} api={api!r}"
    return f"index={device}"


def _pick_non_wdm_ks_input(
    devices: list[dict[str, Any]],
    hostapis: list[dict[str, Any]],
    needle: str,
) -> int | None:
    """Finds best non-WDM-KS input device matching needle, preferring MME > DirectSound > WASAPI."""
    exact: list[tuple[int, int]] = []
    partial: list[tuple[int, int]] = []
    for idx, info in enumerate(devices):
        try:
            max_in = int(info.get("max_input_channels", 0))
            name = str(info.get("name", ""))
        except Exception:
            continue
        if max_in <= 0:
            continue
        api = _get_hostapi_name(info, hostapis)
        if _is_wdm_ks_api(api):
            continue
        rank = _hostapi_rank(api)
        name_lower = name.lower()
        if name_lower == needle:
            exact.append((rank, idx))
        elif needle in name_lower:
            partial.append((rank, idx))
    if exact:
        exact.sort()
        return exact[0][1]
    if partial:
        partial.sort()
        return partial[0][1]
    return None


def _resolve_input_device(device: int | str | None, sd: Any) -> int | str | None:
    """Resolves a configured input device index or substring, never selecting WDM-KS."""
    if device is None:
        return None

    try:
        devices = list(sd.query_devices())
    except Exception:
        devices = []
    try:
        hostapis = list(sd.query_hostapis())
    except Exception:
        hostapis = []

    if isinstance(device, int):
        if not devices:
            return device
        if 0 <= device < len(devices):
            info = devices[device]
            try:
                max_in = int(info.get("max_input_channels", 0))
            except Exception:
                max_in = 0
            api = _get_hostapi_name(info, hostapis)
            if max_in > 0 and not _is_wdm_ks_api(api):
                return device
            return _pick_non_wdm_ks_input(devices, hostapis, "realtek")
        return _pick_non_wdm_ks_input(devices, hostapis, "realtek")

    cleaned = str(device).strip()
    if not cleaned:
        return None
    if cleaned.isdigit():
        return _resolve_input_device(int(cleaned), sd)

    if not devices:
        return cleaned

    matched = _pick_non_wdm_ks_input(devices, hostapis, cleaned.lower())
    if matched is not None:
        return matched
    return None


class WakeWordDetector:
    """Background openwakeword listener with pause/resume mic release and cooldown."""

    def __init__(
        self,
        on_detected: WakeCallback,
        *,
        model_name: str = DEFAULT_MODEL_NAME,
        threshold: float | None = None,
        cooldown_sec: float = DEFAULT_COOLDOWN_SEC,
        near_miss_min: float | None = None,
        near_miss_interval_sec: float = DEFAULT_NEAR_MISS_INTERVAL_SEC,
        stall_timeout_sec: float | None = None,
        error_log_interval_sec: float = DEFAULT_ERROR_LOG_INTERVAL_SEC,
        device: Any = _UNSET,
        sample_rate: int = DEFAULT_SAMPLE_RATE,
        frame_samples: int = DEFAULT_FRAME_SAMPLES,
    ) -> None:
        self.on_detected = on_detected
        self.model_name = model_name
        self.threshold = (
            get_wake_word_threshold()
            if threshold is None
            else max(0.01, min(1.0, float(threshold)))
        )
        self.cooldown_sec = max(0.0, float(cooldown_sec))
        self.near_miss_min = (
            get_near_miss_min()
            if near_miss_min is None
            else max(0.0, min(0.99, float(near_miss_min)))
        )
        self.near_miss_interval_sec = max(0.2, float(near_miss_interval_sec))
        self.stall_timeout_sec = (
            get_stall_timeout_sec()
            if stall_timeout_sec is None
            else max(1.0, min(30.0, float(stall_timeout_sec)))
        )
        self.error_log_interval_sec = max(0.1, float(error_log_interval_sec))
        self.device: int | str | None = (
            get_wake_word_device() if device is _UNSET else device
        )
        self.sample_rate = int(sample_rate)
        self.frame_samples = int(frame_samples)

        self._lock = threading.Lock()
        self._running = False
        self._paused = False
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._stream_released_event = threading.Event()
        self._stream_released_event.set()
        self._thread: threading.Thread | None = None

        self._sd: Any | None = None
        self._model: Any | None = None
        self._has_triggered = False
        self._last_trigger_ts = 0.0
        self._last_frame_ts = 0.0
        self._stream_reopen_requested = False
        self._log_last_ts: dict[str, float] = {}
        self._near_miss_peak_score = 0.0
        self._near_miss_peak_label = ""
        self._near_miss_last_log_ts = 0.0
        self._near_miss_has_logged = False
        self.last_error = ""

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._running

    @property
    def is_paused(self) -> bool:
        with self._lock:
            return self._paused

    @property
    def is_stream_released(self) -> bool:
        return self._stream_released_event.is_set()

    def _import_sounddevice(self) -> Any | None:
        try:
            import sounddevice as sd

            return sd
        except Exception as exc:
            self.last_error = f"sounddevice_unavailable: {exc}"
            logger.log_event(
                "wake_word_unavailable",
                tier="TIER_1_AUTO",
                detail=f"sounddevice unavailable: {logger.redact_secrets(str(exc))}",
                ok=False,
            )
            return None

    def _load_model(self) -> Any | None:
        try:
            from openwakeword.model import Model  # type: ignore[import-not-found]
        except Exception as exc:
            self.last_error = f"openwakeword_missing: {exc}"
            logger.log_event(
                "wake_word_unavailable",
                tier="TIER_1_AUTO",
                detail=(
                    "openwakeword is not installed; wake-word detection disabled. "
                    f"({logger.redact_secrets(str(exc))})"
                ),
                ok=False,
            )
            return None

        try:
            return Model(
                wakeword_models=[self.model_name],
                inference_framework="onnx",
            )
        except Exception as exc:
            self.last_error = f"openwakeword_model_error: {exc}"
            logger.log_event(
                "wake_word_unavailable",
                tier="TIER_1_AUTO",
                detail=(
                    f"Failed to load openwakeword model '{self.model_name}': "
                    f"{logger.redact_secrets(str(exc))}"
                ),
                ok=False,
            )
            return None

    def _reset_model(self) -> None:
        model = self._model
        if model is None:
            return
        reset_fn = getattr(model, "reset", None)
        if callable(reset_fn):
            try:
                reset_fn()
            except Exception:
                pass

    def _extract_score(self, prediction: Any) -> tuple[str, float]:
        if not isinstance(prediction, dict) or not prediction:
            return self.model_name, 0.0
        if self.model_name in prediction:
            return self.model_name, float(prediction[self.model_name])
        target_lower = self.model_name.lower()
        for key, score in prediction.items():
            if target_lower in str(key).lower():
                return str(key), float(score)
        best_key, best_score = max(prediction.items(), key=lambda kv: float(kv[1]))
        return str(best_key), float(best_score)

    def _log_rate_limited(
        self,
        key: str,
        event: str,
        detail: str,
        *,
        now: float | None = None,
        interval_sec: float | None = None,
        ok: bool = False,
        extra: dict[str, Any] | None = None,
    ) -> bool:
        """Logs an event at most once per interval_sec for the given rate-limit key."""
        ts = time.monotonic() if now is None else now
        limit = self.error_log_interval_sec if interval_sec is None else interval_sec
        with self._lock:
            last = self._log_last_ts.get(key)
            if last is not None and (ts - last) < limit:
                return False
            self._log_last_ts[key] = ts
        logger.log_event(
            event,
            tier="TIER_1_AUTO",
            detail=detail,
            ok=ok,
            extra=extra,
        )
        return True

    def _record_stream_status(self, status: Any, *, now: float | None = None) -> bool:
        """Logs non-empty sounddevice stream status flags (rate-limited)."""
        if not status:
            return False
        text = "overflow=True" if status is True else logger.redact_secrets(str(status))
        return self._log_rate_limited(
            "stream_status",
            "wake_word_stream_status",
            f"status={text}",
            now=now,
            ok=False,
        )

    def _record_near_miss(self, label: str, score: float, *, now: float) -> bool:
        """Tracks peak near-miss scores in [near_miss_min, threshold) and logs throttled."""
        if not (self.near_miss_min <= score < self.threshold):
            return False
        emit_payload: tuple[str, float] | None = None
        with self._lock:
            if score >= self._near_miss_peak_score:
                self._near_miss_peak_score = score
                self._near_miss_peak_label = label
            should_emit = (
                not self._near_miss_has_logged
                or (now - self._near_miss_last_log_ts) >= self.near_miss_interval_sec
            )
            if should_emit:
                emit_payload = (self._near_miss_peak_label, self._near_miss_peak_score)
                self._near_miss_peak_score = 0.0
                self._near_miss_peak_label = ""
                self._near_miss_last_log_ts = now
                self._near_miss_has_logged = True
        if emit_payload is None:
            return False
        peak_label, peak_score = emit_payload
        logger.log_event(
            "wake_word_near_miss",
            tier="TIER_1_AUTO",
            detail=(
                f"label={peak_label} peak_score={peak_score:.3f} "
                f"threshold={self.threshold:.3f} "
                f"band=[{self.near_miss_min:.2f},{self.threshold:.2f})"
            ),
            ok=True,
            extra={
                "label": peak_label,
                "peak_score": round(peak_score, 4),
                "threshold": self.threshold,
                "near_miss_min": self.near_miss_min,
            },
        )
        return True

    def _check_stream_stall(self, *, now: float | None = None) -> bool:
        """Detects stalls when no audio frames arrive while unpaused and flags reopen."""
        ts = time.monotonic() if now is None else now
        with self._lock:
            if self._paused or self._stop_event.is_set() or self._last_frame_ts <= 0.0:
                return False
            stalled_sec = ts - self._last_frame_ts
            if stalled_sec <= self.stall_timeout_sec:
                return False
            self._stream_reopen_requested = True

        stalled_ms = int(stalled_sec * 1000)
        timeout_ms = int(self.stall_timeout_sec * 1000)
        self._log_rate_limited(
            "stream_stall",
            "wake_word_stream_stall",
            (
                f"stalled_ms={stalled_ms} timeout_ms={timeout_ms} "
                f"auto_recovery=reopen_requested"
            ),
            now=ts,
            interval_sec=self.stall_timeout_sec,
            ok=False,
            extra={
                "stalled_ms": stalled_ms,
                "timeout_ms": timeout_ms,
                "auto_recovery": "reopen_requested",
            },
        )
        return True

    def _process_frame(self, frame: Any, *, now: float | None = None) -> bool:
        """Scores one PCM frame and fires on_detected if >= threshold and past cooldown."""
        model = self._model
        if model is None or self._paused or self._stop_event.is_set():
            return False

        ts = time.monotonic() if now is None else now
        try:
            import numpy as np

            pcm = np.asarray(frame, dtype=np.int16).reshape(-1)
        except Exception:
            pcm = frame

        try:
            prediction = model.predict(pcm)
        except Exception as exc:
            self._log_rate_limited(
                "predict_error",
                "wake_word_predict_error",
                logger.redact_secrets(str(exc)),
                now=ts,
                ok=False,
            )
            return False

        label, score = self._extract_score(prediction)
        if score < self.threshold:
            self._record_near_miss(label, score, now=ts)
            return False

        with self._lock:
            if self._paused or self._stop_event.is_set():
                return False
            if self._has_triggered and (ts - self._last_trigger_ts) < self.cooldown_sec:
                return False
            self._has_triggered = True
            self._last_trigger_ts = ts

        self._reset_model()
        try:
            self.on_detected(label, score)
        except Exception as exc:
            logger.log_event(
                "wake_word_callback_error",
                tier="TIER_1_AUTO",
                detail=logger.redact_secrets(str(exc)),
                ok=False,
            )
        return True

    def start(self, *, paused: bool = False) -> bool:
        """Loads openwakeword and starts the background capture thread.

        Returns False (without raising) if dependencies or models are unavailable.
        """
        with self._lock:
            if self._running:
                if not paused and self._paused:
                    self._paused = False
                    self._wake_event.set()
                return True

        sd = self._import_sounddevice()
        if sd is None:
            return False
        model = self._load_model()
        if model is None:
            return False

        with self._lock:
            if self._running:
                return True
            self._sd = sd
            self._model = model
            self._paused = paused
            self._stop_event.clear()
            self._wake_event.clear()
            self._last_frame_ts = 0.0
            self._stream_reopen_requested = False
            self._running = True
            self.last_error = ""
            thread = threading.Thread(
                target=self._run_loop,
                name="jarvis-wake-word",
                daemon=True,
            )
            self._thread = thread
            thread.start()
            stall_thread = threading.Thread(
                target=self._stall_monitor_loop,
                name="jarvis-wake-word-stall",
                daemon=True,
            )
            stall_thread.start()

        resolved_desc = describe_audio_device(
            _resolve_input_device(self.device, sd),
            sd,
        )
        logger.log_event(
            "wake_word_started",
            tier="TIER_1_AUTO",
            detail=(
                f"model={self.model_name} threshold={self.threshold} "
                f"cooldown={self.cooldown_sec}s device={resolved_desc} paused={paused}"
            ),
        )
        return True

    def pause(self, *, wait_timeout: float = 1.0) -> bool:
        """Pauses listening and releases the sounddevice InputStream.

        Returns True if the stream is confirmed released before wait_timeout expires.
        """
        with self._lock:
            was_running = self._running
            self._paused = True
            worker = self._thread
        self._wake_event.set()

        if not was_running:
            return True
        if worker is threading.current_thread():
            return self._stream_released_event.is_set()
        if wait_timeout <= 0.0:
            return self._stream_released_event.is_set()
        return self._stream_released_event.wait(timeout=wait_timeout)

    def resume(self) -> None:
        """Resumes wake-word listening (re-opening the InputStream on the worker thread)."""
        with self._lock:
            if not self._running or self._stop_event.is_set():
                return
            self._paused = False
            self._last_frame_ts = time.monotonic()
            self._stream_reopen_requested = False
        self._reset_model()
        self._wake_event.set()

    def stop(self, *, timeout: float = 2.0) -> None:
        """Stops the detector thread and releases the mic stream and model."""
        with self._lock:
            was_running = self._running
            self._paused = True
            thread = self._thread
            self._thread = None
        self._stop_event.set()
        self._wake_event.set()

        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)

        with self._lock:
            self._running = False
            self._model = None
            self._sd = None
        self._stream_released_event.set()

        if was_running:
            logger.log_event(
                "wake_word_stopped",
                tier="TIER_1_AUTO",
                detail=f"model={self.model_name}",
            )

    def _stall_monitor_loop(self) -> None:
        """Lightweight background check that logs stalls even if stream.read() blocks."""
        while not self._stop_event.wait(timeout=1.0):
            self._check_stream_stall()

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            with self._lock:
                paused = self._paused
                sd = self._sd
            if paused or sd is None:
                with self._lock:
                    self._last_frame_ts = 0.0
                    self._stream_reopen_requested = False
                self._stream_released_event.set()
                self._wake_event.wait(timeout=0.2)
                self._wake_event.clear()
                continue

            resolved_device = _resolve_input_device(self.device, sd)
            try:
                self._stream_released_event.clear()
                with sd.InputStream(
                    samplerate=self.sample_rate,
                    channels=1,
                    dtype="int16",
                    blocksize=self.frame_samples,
                    device=resolved_device,
                ) as stream:
                    with self._lock:
                        self._last_frame_ts = time.monotonic()
                        self._stream_reopen_requested = False
                    resolved_desc = describe_audio_device(resolved_device, sd)
                    logger.log_event(
                        "wake_word_stream_open",
                        tier="TIER_1_AUTO",
                        detail=f"device={resolved_desc} rate={self.sample_rate} block={self.frame_samples}",
                    )
                    while not self._stop_event.is_set():
                        with self._lock:
                            if self._paused or self._stream_reopen_requested:
                                break
                        data, overflowed = stream.read(self.frame_samples)
                        if overflowed:
                            self._record_stream_status(overflowed)
                        if self._stop_event.is_set():
                            break
                        with self._lock:
                            if self._paused:
                                break
                        if data is None or len(data) == 0:
                            if self._check_stream_stall():
                                break
                            continue
                        with self._lock:
                            self._last_frame_ts = time.monotonic()
                            self._stream_reopen_requested = False
                        self._process_frame(data)
            except Exception as exc:
                self._log_rate_limited(
                    "stream_error",
                    "wake_word_stream_error",
                    f"device={resolved_device!r} error={logger.redact_secrets(str(exc))}",
                    ok=False,
                )
                self._stream_released_event.set()
                self._wake_event.wait(timeout=1.0)
                self._wake_event.clear()
            finally:
                with self._lock:
                    self._last_frame_ts = 0.0
                self._stream_released_event.set()
