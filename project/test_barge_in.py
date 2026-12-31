from __future__ import annotations

import threading
import time
import unittest
from unittest import mock

import tray


class TestBargeIn(unittest.TestCase):
    def test_barge_in_interrupts_speaking_and_waits_for_teardown(self) -> None:
        ctrl = tray.JarvisTrayController()
        ctrl._barge_in_debounce_sec = 0.35
        ctrl._barge_in_teardown_timeout_sec = 1.0

        logs: list[tuple[str, dict]] = []
        order: list[str] = []
        listening_entered = threading.Event()

        # Simulate active voice turn holding _turn_lock while Piper is speaking
        ctrl._turn_lock.acquire()
        ctrl._is_speaking = True
        ctrl._set_state(tray.JarvisState.SPEAKING, hide_overlay=False)
        ctrl._speech_done_event.clear()

        def fake_stop_speaking(*, log_request: bool = True, hide_overlay: bool = True) -> None:
            order.append(f"stop_speaking(hide={hide_overlay})")
            ctrl._stop_speaking_event.set()

            def teardown() -> None:
                time.sleep(0.06)
                order.append("speech_torn_down")
                ctrl._is_speaking = False
                ctrl._set_state(tray.JarvisState.IDLE, hide_overlay=False)
                ctrl._speech_done_event.set()
                ctrl._turn_lock.release()

            threading.Thread(target=teardown, daemon=True).start()

        def fake_listen() -> str:
            order.append("listen_start")
            listening_entered.set()
            return ""

        with mock.patch.object(tray.logger, "log_event", side_effect=lambda ev, **kw: logs.append((ev, kw))), \
             mock.patch.object(ctrl, "stop_speaking", side_effect=fake_stop_speaking), \
             mock.patch.object(ctrl, "_listen_once_non_interactive", side_effect=fake_listen), \
             mock.patch.object(ctrl._overlay, "show", side_effect=lambda lbl, *_a, **kw: order.append(f"show:{lbl}:{kw.get('mode')}")):
            ctrl.trigger_voice_turn()
            # Repeat hotkey press immediately during debounce window should be ignored
            ctrl.trigger_voice_turn()
            self.assertTrue(listening_entered.wait(timeout=1.0))
            time.sleep(0.05)

        self.assertIn("speech_torn_down", order)
        self.assertIn("listen_start", order)
        self.assertLess(order.index("speech_torn_down"), order.index("listen_start"))
        self.assertIn("stop_speaking(hide=False)", order)
        self.assertIn("show:Listening...:listening", order)
        self.assertTrue(any(ev == "barge_in_triggered" for ev, _ in logs), logs)
        self.assertTrue(any(ev == "barge_in_debounced" for ev, _ in logs), logs)
        self.assertTrue(any(ev == "barge_in_teardown_done" for ev, _ in logs), logs)

    def test_debounce_blocks_repeat_press_then_allows_push_to_stop(self) -> None:
        ctrl = tray.JarvisTrayController()
        ctrl._barge_in_debounce_sec = 0.25
        ctrl._barge_in_guard_until = time.monotonic() + 0.25
        ctrl._set_state(tray.JarvisState.LISTENING, hide_overlay=False)
        ctrl._stop_listen_event.clear()

        logs: list[tuple[str, dict]] = []
        with mock.patch.object(tray.logger, "log_event", side_effect=lambda ev, **kw: logs.append((ev, kw))):
            # Within debounce window -> must NOT abort new capture
            ctrl.trigger_voice_turn()
            self.assertFalse(ctrl._stop_listen_event.is_set())
            self.assertTrue(any(ev == "barge_in_debounced" for ev, _ in logs))

            # After debounce expires -> push-to-stop works normally
            time.sleep(0.28)
            ctrl.trigger_voice_turn()
            self.assertTrue(ctrl._stop_listen_event.is_set())

    def test_teardown_timeout_is_logged_without_deadlock(self) -> None:
        ctrl = tray.JarvisTrayController()
        ctrl._barge_in_teardown_timeout_sec = 0.22
        ctrl._speech_done_event.clear()
        ctrl._turn_lock.acquire()

        logs: list[tuple[str, dict]] = []
        try:
            with mock.patch.object(tray.logger, "log_event", side_effect=lambda ev, **kw: logs.append((ev, kw))), \
                 mock.patch.object(ctrl._overlay, "hide"):
                ctrl._run_barge_in_turn()
        finally:
            ctrl._speech_done_event.set()
            ctrl._turn_lock.release()

        timeout_events = [kw for ev, kw in logs if ev == "barge_in_teardown_timeout"]
        self.assertGreaterEqual(len(timeout_events), 1, logs)
        self.assertTrue(all(kw.get("ok") is False for kw in timeout_events))


if __name__ == "__main__":
    unittest.main()
