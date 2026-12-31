from __future__ import annotations

import builtins
import os
import threading
import time
import unittest
from unittest import mock

import numpy as np

import tray
import wakeword


class _FakeModel:
    def __init__(self, scores: list[float] | None = None) -> None:
        self.scores = list(scores or [0.0])
        self._idx = 0
        self.reset_calls = 0
        self.predict_calls = 0

    def predict(self, _pcm: object) -> dict[str, float]:
        self.predict_calls += 1
        val = self.scores[min(self._idx, len(self.scores) - 1)]
        self._idx += 1
        return {"hey_jarvis": val}

    def reset(self) -> None:
        self.reset_calls += 1


class _FakeInputStream:
    def __init__(
        self,
        *,
        samplerate: int,
        channels: int,
        dtype: str,
        blocksize: int,
        device: object,
        tracker: dict[str, object],
        stop_read: threading.Event | None = None,
    ) -> None:
        self.kwargs = {
            "samplerate": samplerate,
            "channels": channels,
            "dtype": dtype,
            "blocksize": blocksize,
            "device": device,
        }
        self._tracker = tracker
        self._stop_read = stop_read

    def __enter__(self) -> _FakeInputStream:
        self._tracker["open_count"] = int(self._tracker["open_count"]) + 1
        self._tracker["is_open"] = True
        self._tracker["last_kwargs"] = dict(self.kwargs)
        self._tracker["opened_event"].set()
        return self

    def __exit__(self, *_args: object) -> None:
        self._tracker["close_count"] = int(self._tracker["close_count"]) + 1
        self._tracker["is_open"] = False
        self._tracker["closed_event"].set()

    def read(self, frames: int) -> tuple[np.ndarray, bool]:
        time.sleep(0.01)
        return np.zeros((frames, 1), dtype=np.int16), False


class _FakeSoundDevice:
    def __init__(self, devices: list[dict[str, object]] | None = None) -> None:
        self.devices = devices or []
        self.tracker: dict[str, object] = {
            "open_count": 0,
            "close_count": 0,
            "is_open": False,
            "last_kwargs": None,
            "opened_event": threading.Event(),
            "closed_event": threading.Event(),
        }

    def query_devices(self) -> list[dict[str, object]]:
        return list(self.devices)

    def InputStream(self, **kwargs: object) -> _FakeInputStream:
        return _FakeInputStream(tracker=self.tracker, **kwargs)  # type: ignore[arg-type]


class TestWakeWordDetector(unittest.TestCase):
    def test_threshold_trigger_and_model_reset(self) -> None:
        hits: list[tuple[str, float]] = []
        detector = wakeword.WakeWordDetector(
            lambda label, score: hits.append((label, score)),
            threshold=0.5,
            cooldown_sec=2.0,
            device=None,
        )
        fake_model = _FakeModel([0.2, 0.49, 0.5, 0.91])
        detector._model = fake_model

        frame = np.zeros(wakeword.DEFAULT_FRAME_SAMPLES, dtype=np.int16)
        self.assertFalse(detector._process_frame(frame, now=1.0))
        self.assertFalse(detector._process_frame(frame, now=1.1))
        self.assertTrue(detector._process_frame(frame, now=1.2))
        self.assertEqual(hits, [("hey_jarvis", 0.5)])
        self.assertEqual(fake_model.reset_calls, 1)

    def test_cooldown_debounce(self) -> None:
        hits: list[tuple[str, float]] = []
        detector = wakeword.WakeWordDetector(
            lambda label, score: hits.append((label, score)),
            threshold=0.5,
            cooldown_sec=2.0,
            device=None,
        )
        detector._model = _FakeModel([0.8, 0.9, 0.95, 0.85])
        frame = np.zeros(wakeword.DEFAULT_FRAME_SAMPLES, dtype=np.int16)

        self.assertTrue(detector._process_frame(frame, now=10.0))
        self.assertFalse(detector._process_frame(frame, now=10.5))
        self.assertFalse(detector._process_frame(frame, now=11.99))
        self.assertTrue(detector._process_frame(frame, now=12.01))
        self.assertEqual(len(hits), 2)

    def test_pause_and_resume_release_and_reopen_mic_stream(self) -> None:
        fake_sd = _FakeSoundDevice()
        fake_model = _FakeModel([0.0])
        detector = wakeword.WakeWordDetector(
            lambda _label, _score: None,
            device=None,
        )

        with mock.patch.object(detector, "_import_sounddevice", return_value=fake_sd), \
             mock.patch.object(detector, "_load_model", return_value=fake_model), \
             mock.patch.object(wakeword.logger, "log_event"):
            self.assertTrue(detector.start())
            self.assertTrue(fake_sd.tracker["opened_event"].wait(timeout=1.0))
            self.assertTrue(fake_sd.tracker["is_open"])

            fake_sd.tracker["closed_event"].clear()
            self.assertTrue(detector.pause(wait_timeout=1.0))
            self.assertTrue(fake_sd.tracker["closed_event"].wait(timeout=1.0))
            self.assertFalse(fake_sd.tracker["is_open"])
            self.assertTrue(detector.is_stream_released)
            self.assertEqual(fake_sd.tracker["close_count"], 1)

            fake_sd.tracker["opened_event"].clear()
            detector.resume()
            self.assertTrue(fake_sd.tracker["opened_event"].wait(timeout=1.0))
            self.assertTrue(fake_sd.tracker["is_open"])
            self.assertEqual(fake_sd.tracker["open_count"], 2)
            self.assertGreaterEqual(fake_model.reset_calls, 1)

            detector.stop(timeout=1.0)
            self.assertFalse(fake_sd.tracker["is_open"])
            self.assertFalse(detector.is_running)

    def test_input_device_selection_via_env_and_substring(self) -> None:
        devices = [
            {"name": "Bluetooth Earbuds Hands-Free", "max_input_channels": 1, "hostapi": 0},
            {"name": "Realtek Microphone Array", "max_input_channels": 2, "hostapi": 0},
            {"name": "Microphone (Realtek(R) Audio)", "max_input_channels": 2, "hostapi": 0},
            {"name": "Microphone Array (Realtek WDM-KS)", "max_input_channels": 2, "hostapi": 1},
            {"name": "Speakers (Realtek)", "max_input_channels": 0, "hostapi": 0},
        ]
        fake_sd = _FakeSoundDevice(devices=devices)
        fake_sd.query_hostapis = lambda: [{"name": "MME"}, {"name": "Windows WDM-KS"}]  # type: ignore[attr-defined]

        with mock.patch.dict(os.environ, {"JARVIS_WAKE_WORD_DEVICE": "2"}, clear=False):
            self.assertEqual(wakeword.get_wake_word_device(), 2)
        with mock.patch.dict(os.environ, {"JARVIS_WAKE_WORD_DEVICE": "Microphone Array"}, clear=False):
            self.assertEqual(wakeword.get_wake_word_device(), "Microphone Array")
            self.assertEqual(wakeword._resolve_input_device(wakeword.get_wake_word_device(), fake_sd), 1)
        # Unset or empty defaults to 2 (never None/WDM-KS).
        with mock.patch.dict(os.environ, {"JARVIS_WAKE_WORD_DEVICE": ""}, clear=False):
            self.assertEqual(wakeword.get_wake_word_device(), 2)
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(wakeword.get_wake_word_device(), 2)
        # WDM-KS index (3) is rejected and redirected to non-WDM-KS Realtek mic.
        resolved_from_wdm = wakeword._resolve_input_device(3, fake_sd)
        self.assertNotEqual(resolved_from_wdm, 3)
        self.assertIn(resolved_from_wdm, {1, 2})
        # Explicit WDM-KS substring is skipped too.
        self.assertIsNone(wakeword._resolve_input_device("WDM-KS", fake_sd))

        # Verify resolved device is passed directly to sounddevice.InputStream.
        detector = wakeword.WakeWordDetector(
            lambda _label, _score: None,
            device="Microphone Array",
        )
        with mock.patch.object(detector, "_import_sounddevice", return_value=fake_sd), \
             mock.patch.object(detector, "_load_model", return_value=_FakeModel([0.0])), \
             mock.patch.object(wakeword.logger, "log_event"):
            self.assertTrue(detector.start())
            self.assertTrue(fake_sd.tracker["opened_event"].wait(timeout=1.0))
            self.assertEqual(fake_sd.tracker["last_kwargs"]["device"], 1)
            self.assertEqual(fake_sd.tracker["last_kwargs"]["samplerate"], 16000)
            self.assertEqual(fake_sd.tracker["last_kwargs"]["channels"], 1)
            self.assertEqual(fake_sd.tracker["last_kwargs"]["dtype"], "int16")
            self.assertEqual(fake_sd.tracker["last_kwargs"]["blocksize"], 1280)
            detector.stop(timeout=1.0)

    def test_graceful_fallback_when_openwakeword_missing(self) -> None:
        fake_sd = _FakeSoundDevice()
        detector = wakeword.WakeWordDetector(lambda _label, _score: None, device=None)
        logs: list[tuple[str, dict[str, object]]] = []
        real_import = builtins.__import__

        def _block_oww(name: str, *args: object, **kwargs: object) -> object:
            if name == "openwakeword" or name.startswith("openwakeword."):
                raise ImportError("No module named 'openwakeword'")
            return real_import(name, *args, **kwargs)

        with mock.patch.object(detector, "_import_sounddevice", return_value=fake_sd), \
             mock.patch("builtins.__import__", side_effect=_block_oww), \
             mock.patch.object(wakeword.logger, "log_event", side_effect=lambda ev, **kw: logs.append((ev, kw))):
            self.assertFalse(detector.start())

        self.assertFalse(detector.is_running)
        self.assertIn("openwakeword_missing", detector.last_error)
        self.assertTrue(
            any(ev == "wake_word_unavailable" and kw.get("ok") is False for ev, kw in logs),
            logs,
        )

    def test_load_model_passes_onnx_inference_framework(self) -> None:
        import sys
        import types

        detector = wakeword.WakeWordDetector(lambda _label, _score: None, device=None)
        fake_model_instance = _FakeModel([0.0])
        model_ctor = mock.MagicMock(return_value=fake_model_instance)

        fake_oww = types.ModuleType("openwakeword")
        fake_oww_model = types.ModuleType("openwakeword.model")
        fake_oww_model.Model = model_ctor  # type: ignore[attr-defined]
        fake_oww.model = fake_oww_model  # type: ignore[attr-defined]

        with mock.patch.dict(
            sys.modules,
            {"openwakeword": fake_oww, "openwakeword.model": fake_oww_model},
        ):
            loaded = detector._load_model()

        self.assertIs(loaded, fake_model_instance)
        model_ctor.assert_called_once_with(
            wakeword_models=["hey_jarvis"],
            inference_framework="onnx",
        )

    def test_stream_status_and_predict_errors_are_rate_limited(self) -> None:
        class _RaisingModel:
            def predict(self, _pcm: object) -> dict[str, float]:
                raise RuntimeError("onnx inference boom")

        detector = wakeword.WakeWordDetector(
            lambda _label, _score: None,
            error_log_interval_sec=2.0,
            device=None,
        )
        detector._model = _RaisingModel()
        frame = np.zeros(wakeword.DEFAULT_FRAME_SAMPLES, dtype=np.int16)
        logs: list[tuple[str, dict[str, object]]] = []

        with mock.patch.object(wakeword.logger, "log_event", side_effect=lambda ev, **kw: logs.append((ev, kw))):
            # Stream status flags (rate-limited)
            self.assertTrue(detector._record_stream_status("input overflow", now=1.0))
            self.assertFalse(detector._record_stream_status("input overflow", now=1.5))
            self.assertTrue(detector._record_stream_status(True, now=3.1))

            # Inference errors (rate-limited)
            self.assertFalse(detector._process_frame(frame, now=1.0))
            self.assertFalse(detector._process_frame(frame, now=1.5))
            self.assertFalse(detector._process_frame(frame, now=3.1))

        status_events = [kw for ev, kw in logs if ev == "wake_word_stream_status"]
        predict_events = [kw for ev, kw in logs if ev == "wake_word_predict_error"]
        self.assertEqual(len(status_events), 2)
        self.assertEqual(len(predict_events), 2)
        self.assertTrue(all(kw.get("ok") is False for kw in status_events + predict_events))

    def test_stream_stall_detection_flags_reopen_and_ignores_paused(self) -> None:
        detector = wakeword.WakeWordDetector(
            lambda _label, _score: None,
            stall_timeout_sec=4.0,
            device=None,
        )
        logs: list[tuple[str, dict[str, object]]] = []

        with mock.patch.object(wakeword.logger, "log_event", side_effect=lambda ev, **kw: logs.append((ev, kw))):
            detector._last_frame_ts = 10.0
            detector._paused = True
            self.assertFalse(detector._check_stream_stall(now=20.0))

            detector._paused = False
            self.assertFalse(detector._check_stream_stall(now=13.5))
            self.assertTrue(detector._check_stream_stall(now=14.5))
            self.assertTrue(detector._stream_reopen_requested)

        stall_events = [kw for ev, kw in logs if ev == "wake_word_stream_stall"]
        self.assertEqual(len(stall_events), 1)
        self.assertEqual(stall_events[0]["extra"]["auto_recovery"], "reopen_requested")
        self.assertGreaterEqual(int(stall_events[0]["extra"]["stalled_ms"]), 4000)

    def test_near_miss_scores_log_throttled_peak(self) -> None:
        hits: list[tuple[str, float]] = []
        detector = wakeword.WakeWordDetector(
            lambda label, score: hits.append((label, score)),
            threshold=0.5,
            near_miss_min=0.25,
            near_miss_interval_sec=1.5,
            device=None,
        )
        detector._model = _FakeModel([0.10, 0.30, 0.42, 0.38, 0.45, 0.55])
        frame = np.zeros(wakeword.DEFAULT_FRAME_SAMPLES, dtype=np.int16)
        logs: list[tuple[str, dict[str, object]]] = []

        with mock.patch.object(wakeword.logger, "log_event", side_effect=lambda ev, **kw: logs.append((ev, kw))):
            self.assertFalse(detector._process_frame(frame, now=1.0))  # 0.10 (below band)
            self.assertFalse(detector._process_frame(frame, now=1.1))  # 0.30 (emits first)
            self.assertFalse(detector._process_frame(frame, now=1.4))  # 0.42 (throttled, peak)
            self.assertFalse(detector._process_frame(frame, now=1.8))  # 0.38 (throttled)
            self.assertFalse(detector._process_frame(frame, now=2.7))  # 0.45 (emits peak 0.45)
            self.assertTrue(detector._process_frame(frame, now=2.8))   # 0.55 (triggers wake)

        self.assertEqual(hits, [("hey_jarvis", 0.55)])
        near_misses = [kw for ev, kw in logs if ev == "wake_word_near_miss"]
        self.assertEqual(len(near_misses), 2, logs)
        self.assertAlmostEqual(float(near_misses[0]["extra"]["peak_score"]), 0.30, places=3)
        self.assertAlmostEqual(float(near_misses[1]["extra"]["peak_score"]), 0.45, places=3)


class TestTrayWakeWordIntegration(unittest.TestCase):
    def test_defaults_and_env_reply(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertFalse(wakeword.get_wake_word_enabled())
            self.assertEqual(wakeword.get_wake_word_reply(), "Yes?")
            self.assertEqual(wakeword.get_wake_word_threshold(), 0.5)
        with mock.patch.dict(
            os.environ,
            {
                "JARVIS_WAKE_WORD": "true",
                "JARVIS_WAKE_WORD_REPLY": "Listening.",
                "JARVIS_WAKE_WORD_THRESHOLD": "0.65",
            },
            clear=False,
        ):
            self.assertTrue(wakeword.get_wake_word_enabled())
            self.assertEqual(wakeword.get_wake_word_reply(), "Listening.")
            self.assertEqual(wakeword.get_wake_word_threshold(), 0.65)

    def test_wake_word_sequence_pauses_speaks_ack_then_triggers_voice_turn(self) -> None:
        with mock.patch.dict(
            os.environ,
            {"JARVIS_WAKE_WORD": "true", "JARVIS_WAKE_WORD_REPLY": "Yes?"},
            clear=False,
        ):
            ctrl = tray.JarvisTrayController()

        order: list[str] = []
        logs: list[tuple[str, dict[str, object]]] = []

        def _fake_trigger() -> None:
            order.append("trigger_voice_turn")
            ctrl._set_state(tray.JarvisState.LISTENING)

        with mock.patch.object(ctrl._wake_word_detector, "pause", side_effect=lambda **_kw: order.append("pause") or True), \
             mock.patch.object(ctrl, "_speak_wake_word_ack", side_effect=lambda txt: order.append(f"ack:{txt}")), \
             mock.patch.object(ctrl, "trigger_voice_turn", side_effect=_fake_trigger), \
             mock.patch.object(ctrl._overlay, "show"), \
             mock.patch.object(tray.logger, "log_event", side_effect=lambda ev, **kw: logs.append((ev, kw))):
            ctrl._run_wake_word_sequence(detected_ts=time.monotonic() - 0.05)

        self.assertEqual(order, ["pause", "ack:Yes?", "trigger_voice_turn"])
        timing_events = [kw for ev, kw in logs if ev == "wake_word_activation_timing"]
        self.assertEqual(len(timing_events), 1, logs)
        extra = timing_events[0]["extra"]
        assert isinstance(extra, dict)
        self.assertIn("pause_stream_ms", extra)
        self.assertIn("ack_ms", extra)
        self.assertIn("total_activation_ms", extra)
        self.assertGreaterEqual(int(extra["total_activation_ms"]), 40)
        self.assertIsNone(ctrl._pending_wake_timing)

        # Manual LISTENING entry without wake word must NOT emit wake_word_activation_timing.
        logs.clear()
        ctrl._set_state(tray.JarvisState.IDLE)
        with mock.patch.object(ctrl._overlay, "show"), \
             mock.patch.object(tray.logger, "log_event", side_effect=lambda ev, **kw: logs.append((ev, kw))):
            ctrl._set_state(tray.JarvisState.LISTENING)
        self.assertFalse(any(ev == "wake_word_activation_timing" for ev, _kw in logs), logs)

    def test_speak_wake_word_ack_logs_start_and_done_elapsed_ms(self) -> None:
        import tempfile
        from pathlib import Path

        with mock.patch.dict(
            os.environ,
            {"JARVIS_WAKE_WORD": "true", "JARVIS_WAKE_WORD_REPLY": "Yes?"},
            clear=False,
        ):
            ctrl = tray.JarvisTrayController()

        with tempfile.TemporaryDirectory() as tmp:
            fake_wav = Path(tmp) / "ack.wav"
            fake_wav.write_bytes(b"0" * 128)
            logs: list[tuple[str, dict[str, object]]] = []
            with mock.patch.object(
                ctrl,
                "_get_or_create_wake_ack_wav",
                return_value=(fake_wav, True),
            ) as cache_mock, mock.patch("voice.play_wav_mci", return_value=True) as play_mock, \
                 mock.patch.object(tray.logger, "log_event", side_effect=lambda ev, **kw: logs.append((ev, kw))):
                ctrl._speak_wake_word_ack("Yes?")

        cache_mock.assert_called_once()
        play_mock.assert_called_once()
        self.assertEqual(play_mock.call_args.args[0], fake_wav)
        events = [ev for ev, _kw in logs]
        self.assertIn("wake_word_ack_start", events)
        self.assertIn("wake_word_ack_done", events)
        done_kw = next(kw for ev, kw in logs if ev == "wake_word_ack_done")
        self.assertIn("elapsed_ms", done_kw["extra"])
        self.assertTrue(done_kw["extra"]["cache_hit"])
        self.assertTrue(done_kw["extra"]["ok"])
        self.assertFalse(done_kw["extra"]["cancelled"])

    def test_wake_ack_wav_trim_and_cache_reuse(self) -> None:
        import tempfile
        import wave
        from pathlib import Path

        sr = 16000
        lead_sil = np.zeros(int(sr * 0.25), dtype=np.int16)
        speech = np.full(int(sr * 0.40), 5000, dtype=np.int16)
        trail_sil = np.zeros(int(sr * 0.30), dtype=np.int16)
        raw_pcm = np.concatenate([lead_sil, speech, trail_sil])

        def _fake_synth(_text: str, out_path: Path, **_kw: object) -> bool:
            with wave.open(str(out_path), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(sr)
                wf.writeframes(raw_pcm.tobytes())
            return True

        class _FakeVoiceMod:
            @staticmethod
            def get_piper_model_path() -> Path:
                return Path("fake_model.onnx")

            synthesize_piper_wav = staticmethod(_fake_synth)

        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(tray, "_WAKE_ACK_CACHE_DIR", Path(tmp)), \
             mock.patch.dict(os.environ, {"JARVIS_WAKE_WORD_ACK_LEAD_MS": "100"}, clear=False):
            ctrl = tray.JarvisTrayController()
            with mock.patch.object(_FakeVoiceMod, "synthesize_piper_wav", wraps=_fake_synth) as synth_mock:
                wav1, hit1 = ctrl._get_or_create_wake_ack_wav(_FakeVoiceMod, "Yes?")
                wav2, hit2 = ctrl._get_or_create_wake_ack_wav(_FakeVoiceMod, "Yes?")

            self.assertIsNotNone(wav1)
            self.assertEqual(wav1, wav2)
            self.assertFalse(hit1)
            self.assertTrue(hit2)
            synth_mock.assert_called_once()
            with wave.open(str(wav1), "rb") as wf:
                dur_ms = (wf.getnframes() / wf.getframerate()) * 1000.0
            # Expected: 100 ms lead + 400 ms speech + 40 ms trail = 540 ms (down from 950 ms)
            self.assertAlmostEqual(dur_ms, 540.0, delta=5.0)

    def test_whisper_language_env_helper(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(tray._get_whisper_language(), "en")
        with mock.patch.dict(os.environ, {"JARVIS_WHISPER_LANG": "hi"}, clear=False):
            self.assertEqual(tray._get_whisper_language(), "hi")
        with mock.patch.dict(os.environ, {"JARVIS_WHISPER_LANG": "auto"}, clear=False):
            self.assertIsNone(tray._get_whisper_language())
        with mock.patch.dict(os.environ, {"JARVIS_WHISPER_LANG": ""}, clear=False):
            self.assertIsNone(tray._get_whisper_language())

    def test_skip_start_chime_only_on_wake_word_turn(self) -> None:
        import sys
        import types

        ctrl = tray.JarvisTrayController()
        chime_calls: list[object] = []

        class _NoopStream:
            def __init__(self, **_kw: object) -> None:
                pass

            def __enter__(self) -> _NoopStream:
                ctrl._stop_listen_event.set()
                return self

            def __exit__(self, *_args: object) -> None:
                pass

        fake_sd = types.ModuleType("sounddevice")
        fake_sd.InputStream = _NoopStream  # type: ignore[attr-defined]

        with mock.patch.dict(sys.modules, {"sounddevice": fake_sd}), \
             mock.patch.object(tray, "_play_chime", side_effect=lambda *a, **kw: chime_calls.append((a, kw))), \
             mock.patch.object(ctrl._overlay, "show"), \
             mock.patch.object(ctrl._overlay, "hide"), \
             mock.patch.object(tray.logger, "log_event"):
            # Manual hotkey turn (no _pending_wake_timing) -> start chime PLAYS
            ctrl._listen_once_non_interactive()
            self.assertEqual(len(chime_calls), 2)  # start + stop chimes
            self.assertEqual(chime_calls[0][1].get("background"), False)

            # Wake-word turn (_pending_wake_timing present) -> start chime SKIPPED
            chime_calls.clear()
            with ctrl._wake_word_lock:
                ctrl._pending_wake_timing = {"detected_ts": time.monotonic(), "pause_stream_ms": 10, "ack_ms": 500}
            ctrl._listen_once_non_interactive()
            self.assertEqual(len(chime_calls), 1)  # stop chime only
            self.assertEqual(chime_calls[0][1].get("background"), True)

    def test_stt_input_pins_device_2_and_falls_back_on_error(self) -> None:
        import sys
        import types

        ctrl = tray.JarvisTrayController()
        seen_devices: list[object] = []
        logs: list[tuple[str, dict[str, object]]] = []

        class _FlakyStream:
            def __init__(self, **kw: object) -> None:
                seen_devices.append(kw.get("device"))
                if kw.get("device") == 2:
                    raise OSError("pinned mic busy")

            def __enter__(self) -> _FlakyStream:
                ctrl._stop_listen_event.set()
                return self

            def __exit__(self, *_args: object) -> None:
                pass

        fake_sd = types.ModuleType("sounddevice")
        fake_sd.InputStream = _FlakyStream  # type: ignore[attr-defined]
        fake_sd.query_devices = lambda: [  # type: ignore[attr-defined]
            {"name": "BT", "max_input_channels": 1, "hostapi": 0},
            {"name": "BT2", "max_input_channels": 1, "hostapi": 0},
            {"name": "Microphone (Realtek(R) Audio)", "max_input_channels": 2, "hostapi": 0},
        ]
        fake_sd.query_hostapis = lambda: [{"name": "MME"}]  # type: ignore[attr-defined]

        with mock.patch.dict(os.environ, {"JARVIS_WAKE_WORD_DEVICE": ""}, clear=False), \
             mock.patch.dict(sys.modules, {"sounddevice": fake_sd}), \
             mock.patch.object(tray, "_play_chime"), \
             mock.patch.object(ctrl._overlay, "show"), \
             mock.patch.object(ctrl._overlay, "hide"), \
             mock.patch.object(tray.logger, "log_event", side_effect=lambda ev, **kw: logs.append((ev, kw))):
            ctrl._listen_once_non_interactive()

        self.assertEqual(seen_devices, [2, None])
        self.assertTrue(any(ev == "stt_input_fallback" and kw.get("ok") is False for ev, kw in logs), logs)
        self.assertTrue(any(ev == "stt_stream_open" and "fallback=False" in str(kw.get("detail")) for ev, kw in logs), logs)
        self.assertTrue(any(ev == "stt_stream_open" and "fallback=True" in str(kw.get("detail")) for ev, kw in logs), logs)

    def test_tts_output_device_routing_and_mci_fallback(self) -> None:
        import tempfile
        from pathlib import Path
        import voice

        devices = [
            {"name": "Headphones (Airdopes 413ANC)", "max_output_channels": 2, "hostapi": 0},
            {"name": "Speakers (Realtek(R) Audio)", "max_output_channels": 2, "hostapi": 0},
            {"name": "Speakers 1 (Realtek HD Audio)", "max_output_channels": 2, "hostapi": 1},
            {"name": "Speakers (Realtek(R) Audio)", "max_output_channels": 2, "hostapi": 2},
        ]
        hostapis = [{"name": "MME"}, {"name": "Windows WDM-KS"}, {"name": "Windows WASAPI"}]

        class _FakeSD:
            @staticmethod
            def query_devices() -> list[dict[str, object]]:
                return devices

            @staticmethod
            def query_hostapis() -> list[dict[str, object]]:
                return hostapis

        with mock.patch.dict(os.environ, {"JARVIS_TTS_LAPTOP_SPEAKER": "1"}, clear=True):
            idx, desc = voice.resolve_output_device(sd=_FakeSD)
            self.assertEqual(idx, 1)  # MME preferred over WASAPI and WDM-KS
            self.assertIn("Realtek", desc)
            self.assertIn("MME", desc)

        with mock.patch.dict(os.environ, {"JARVIS_TTS_OUTPUT_DEVICE": "2"}, clear=True):
            idx, _desc = voice.resolve_output_device(sd=_FakeSD)
            self.assertIsNone(idx)  # WDM-KS rejected

        with tempfile.TemporaryDirectory() as tmp:
            wav_p = Path(tmp) / "ack.wav"
            wav_p.write_bytes(b"0" * 128)
            logs: list[tuple[str, dict[str, object]]] = []
            with mock.patch.dict(os.environ, {"JARVIS_TTS_LAPTOP_SPEAKER": "1"}, clear=True), \
                 mock.patch.object(voice, "resolve_output_device", return_value=(5, "index=5 name='Speakers (Realtek(R) Audio)' api='MME'")), \
                 mock.patch.object(voice, "_play_wav_sounddevice", side_effect=OSError("speaker unplugged")), \
                 mock.patch.object(voice, "_play_mci_file", return_value=True) as mci_mock, \
                 mock.patch.object(voice.logger, "log_event", side_effect=lambda ev, **kw: logs.append((ev, kw))):
                self.assertTrue(voice.play_wav_mci(wav_p))
            mci_mock.assert_called_once()
            self.assertTrue(any(ev == "tts_output_device" for ev, _kw in logs), logs)
            self.assertTrue(any(ev == "tts_output_fallback" and kw.get("ok") is False for ev, kw in logs), logs)

    def test_chime_ignores_stale_voice_stop_event_and_logs_device(self) -> None:
        import sys
        import tempfile
        import types
        import wave
        from pathlib import Path
        import voice

        opened_streams: list[dict[str, object]] = []

        class _FakeOutputStream:
            def __init__(self, **kw: object) -> None:
                opened_streams.append(dict(kw))

            def __enter__(self) -> _FakeOutputStream:
                return self

            def __exit__(self, *_args: object) -> None:
                pass

            def write(self, _data: object) -> None:
                pass

        fake_sd = types.ModuleType("sounddevice")
        fake_sd.OutputStream = _FakeOutputStream  # type: ignore[attr-defined]

        with tempfile.TemporaryDirectory() as tmp:
            wav_p = Path(tmp) / "chime.wav"
            with wave.open(str(wav_p), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(16000)
                wf.writeframes(b"\x01\x00" * 1600)
            logs: list[tuple[str, dict[str, object]]] = []

            # Simulate stop_speaking() right before hotkey chime (sets voice._stop_event).
            voice.request_stop()
            try:
                with mock.patch.dict(sys.modules, {"sounddevice": fake_sd}), \
                     mock.patch.dict(os.environ, {"JARVIS_TTS_LAPTOP_SPEAKER": "1", "JARVIS_CHIMES": "true"}, clear=True), \
                     mock.patch.object(voice, "resolve_output_device", return_value=(3, "index=3 name='Speakers (Realtek(R) Audio)' api='MME'")), \
                     mock.patch.object(tray, "_get_or_create_chime_wav", return_value=wav_p), \
                     mock.patch.object(tray.logger, "log_event", side_effect=lambda ev, **kw: logs.append((ev, kw))):
                    # Default ignore_stop=False still honors request_stop() for TTS barge-in.
                    self.assertTrue(voice.play_wav_mci(wav_p))
                    self.assertEqual(opened_streams, [])

                    # Hotkey chime passes ignore_stop=True and MUST open & play on the Realtek speaker.
                    tray._play_chime(((660, 100), (990, 110)), background=False)
                    self.assertEqual(len(opened_streams), 1)
                    self.assertEqual(opened_streams[0].get("device"), 3)
            finally:
                voice.clear_stop()

        chime_events = [kw for ev, kw in logs if ev == "chime_played"]
        self.assertEqual(len(chime_events), 1, logs)
        self.assertIn("Speakers (Realtek(R) Audio)", str(chime_events[0].get("detail")))
        self.assertIn("backend=voice_routed", str(chime_events[0].get("detail")))

    def test_chime_falls_back_to_system_tone_when_wav_playback_fails(self) -> None:
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            wav_p = Path(tmp) / "chime.wav"
            wav_p.write_bytes(b"0" * 128)
            logs: list[tuple[str, dict[str, object]]] = []
            with mock.patch.dict(os.environ, {"JARVIS_CHIMES": "true"}, clear=True), \
                 mock.patch.object(tray, "_get_or_create_chime_wav", return_value=wav_p), \
                 mock.patch.object(tray, "_play_chime_wav", return_value=(False, "none", "default")), \
                 mock.patch.object(tray, "_play_chime_fallback_tone", return_value=(True, "winsound_beep")) as tone_mock, \
                 mock.patch.object(tray.logger, "log_event", side_effect=lambda ev, **kw: logs.append((ev, kw))):
                tray._play_chime(((660, 100), (990, 110)), background=False)
            tone_mock.assert_called_once()

        self.assertTrue(any(ev == "chime_played" and "winsound_beep" in str(kw.get("detail")) for ev, kw in logs), logs)

    def test_chime_respects_jarvis_chimes_false(self) -> None:
        with mock.patch.dict(os.environ, {"JARVIS_CHIMES": "false"}, clear=True), \
             mock.patch.object(tray, "_play_chime_wav") as play_mock:
            tray._play_chime(((660, 100), (990, 110)), background=False)
            play_mock.assert_not_called()

    def test_wake_word_sequence_aborts_if_stopped_during_ack(self) -> None:
        with mock.patch.dict(
            os.environ,
            {"JARVIS_WAKE_WORD": "true", "JARVIS_WAKE_WORD_REPLY": "Yes?"},
            clear=False,
        ):
            ctrl = tray.JarvisTrayController()

        def _cancel_during_ack(_txt: str) -> None:
            ctrl._stop_speaking_event.set()

        with mock.patch.object(ctrl._wake_word_detector, "pause", return_value=True), \
             mock.patch.object(ctrl, "_speak_wake_word_ack", side_effect=_cancel_during_ack), \
             mock.patch.object(ctrl, "trigger_voice_turn") as trigger_mock:
            ctrl._run_wake_word_sequence()

        trigger_mock.assert_not_called()
        self.assertIsNone(ctrl._pending_wake_timing)

    def test_wake_word_ignored_when_not_idle(self) -> None:
        with mock.patch.dict(os.environ, {"JARVIS_WAKE_WORD": "true"}, clear=False):
            ctrl = tray.JarvisTrayController()
        ctrl._state = tray.JarvisState.LISTENING
        with mock.patch.object(ctrl, "_spawn_worker") as spawn_mock:
            ctrl._on_wake_word_detected("hey_jarvis", 0.9)
            spawn_mock.assert_not_called()

    def test_toggle_wake_word_reverts_when_unavailable(self) -> None:
        with mock.patch.dict(os.environ, {"JARVIS_WAKE_WORD": "false"}, clear=False):
            ctrl = tray.JarvisTrayController()
        self.assertEqual(ctrl._wake_word_menu_title(None), "Wake Word: Off")

        with mock.patch.object(ctrl._wake_word_detector, "start", return_value=False), \
             mock.patch.object(ctrl, "_notify") as notify_mock, \
             mock.patch.object(tray.logger, "log_event"):
            ctrl._wake_word_enabled = True
            ctrl._start_wake_word_worker()

        self.assertFalse(ctrl._wake_word_enabled)
        self.assertEqual(ctrl._wake_word_menu_title(None), "Wake Word: Off")
        notify_mock.assert_called_once()


if __name__ == "__main__":
    unittest.main()
