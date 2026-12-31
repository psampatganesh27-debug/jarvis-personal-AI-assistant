from __future__ import annotations

import unittest
from unittest import mock

import router
import tray


class TestPowerCommands(unittest.TestCase):
    def test_exact_phrases_match_shutdown_and_restart_only(self) -> None:
        cases = (
            ("shutdown", "power_shutdown", "Shutting down.", "shutdown"),
            ("shut down", "power_shutdown", "Shutting down.", "shutdown"),
            ("shut down pc", "power_shutdown", "Shutting down.", "shutdown"),
            ("shut down laptop", "power_shutdown", "Shutting down.", "shutdown"),
            ("Shut down the laptop.", "power_shutdown", "Shutting down.", "shutdown"),
            ("  SHUT DOWN!  ", "power_shutdown", "Shutting down.", "shutdown"),
            ("restart", "power_restart", "Restarting.", "restart"),
            ("restart pc", "power_restart", "Restarting.", "restart"),
            ("restart laptop", "power_restart", "Restarting.", "restart"),
            ("restart the laptop", "power_restart", "Restarting.", "restart"),
            ("REBOOT!", "power_restart", "Restarting.", "restart"),
            ("Hey Jarvis, restart laptop.", "power_restart", "Restarting.", "restart"),
        )
        rtr = router.CommandRouter(execute_actions=False)
        with mock.patch.object(router, "execute_power_action") as exec_mock:
            for phrase, expected_intent, expected_reply, expected_action in cases:
                res = rtr.route(phrase)
                self.assertEqual(res.route, "local", phrase)
                self.assertEqual(res.intent, expected_intent, phrase)
                self.assertEqual(res.response, expected_reply, phrase)
                self.assertEqual(res.metadata["power_action"], expected_action, phrase)
                self.assertFalse(res.should_sleep, phrase)
                exec_mock.assert_not_called()

    def test_lock_sleep_and_mid_sentence_phrases_do_not_match(self) -> None:
        non_matches = (
            # Removed lock & sleep routes
            "lock",
            "lock pc",
            "lock laptop",
            "lock the laptop",
            "lock computer",
            "lock screen",
            "sleep",
            "sleep mode",
            "go to sleep",
            "put laptop to sleep",
            "put the laptop to sleep",
            # Mid-sentence & extra words
            "don't shut down",
            "how do I restart",
            "I need to sleep",
            "why did the pc shut down earlier",
            "restart the server",
            "shut down chrome",
            "reboot story",
        )
        rtr = router.CommandRouter(execute_actions=False)
        with mock.patch.object(router, "execute_power_action") as exec_mock:
            for phrase in non_matches:
                res = rtr.route(phrase)
                self.assertFalse(res.intent.startswith("power_"), f"{phrase} -> {res.intent}")
                self.assertNotEqual(res.intent, "lock_screen", phrase)
                exec_mock.assert_not_called()

    def test_execute_power_action_supports_shutdown_and_restart_only(self) -> None:
        for action, expected_argv in (
            ("shutdown", ["shutdown", "/s", "/f", "/t", "5"]),
            ("restart", ["shutdown", "/r", "/f", "/t", "5"]),
        ):
            call_order: list[str] = []
            with mock.patch.object(router.sys, "platform", "win32"), \
                 mock.patch.object(
                     router,
                     "close_open_windows",
                     side_effect=lambda: (call_order.append("close_open_windows"), (2, []))[1],
                 ) as close_mock, \
                 mock.patch.object(
                     router.subprocess,
                     "run",
                     side_effect=lambda *_a, **_kw: (
                         call_order.append("subprocess_run"),
                         mock.MagicMock(returncode=0, stdout="", stderr=""),
                     )[1],
                 ) as run_mock:
                ok, detail = router.execute_power_action(action)
            self.assertTrue(ok, action)
            self.assertEqual(call_order, ["close_open_windows", "subprocess_run"], action)
            close_mock.assert_called_once_with()
            run_mock.assert_called_once()
            self.assertEqual(run_mock.call_args.args[0], expected_argv, action)
            self.assertIs(run_mock.call_args.kwargs.get("shell"), False, action)
            self.assertIn(" ".join(expected_argv), detail, action)
            self.assertIn("closed_windows=2", detail, action)

        # Lock and sleep are disabled/unsupported.
        with mock.patch.object(router.sys, "platform", "win32"):
            for removed in ("lock", "sleep"):
                ok, detail = router.execute_power_action(removed)
                self.assertFalse(ok, removed)
                self.assertIn("Unsupported", detail, removed)

    def test_close_open_windows_logs_errors_and_does_not_abort(self) -> None:
        logs: list[tuple[str, dict]] = []
        fake_windll = mock.MagicMock()
        fake_windll.user32.EnumWindows.side_effect = OSError("enum denied")
        with mock.patch.object(router.sys, "platform", "win32"), \
             mock.patch.object(router.ctypes, "windll", fake_windll, create=True), \
             mock.patch.object(
                 router.logger,
                 "log_event",
                 side_effect=lambda ev, **kw: logs.append((ev, kw)),
             ):
            closed, errors = router.close_open_windows(wait_seconds=0)

        self.assertEqual(closed, 0)
        self.assertEqual(len(errors), 1)
        self.assertIn("enum denied", errors[0])
        self.assertTrue(
            any(ev == "power_window_close" and kw.get("ok") is False for ev, kw in logs),
            logs,
        )

    def test_tray_sequence_speak_then_stop_then_idle_then_delay_then_command(self) -> None:
        ctrl = tray.JarvisTrayController()
        ctrl._set_state(tray.JarvisState.LISTENING, hide_overlay=False)
        events: list[tuple] = []
        logs: list[tuple[str, dict]] = []

        def _fake_speak(text: str, *, local: bool = False) -> None:
            events.append(("speak", text, local))

        def _fake_stop_speaking(*, log_request: bool = True, hide_overlay: bool = True) -> None:
            events.append(("stop_speaking", log_request, hide_overlay))

        def _fake_set_state(state: tray.JarvisState, *, hide_overlay: bool = True) -> None:
            events.append(("set_state", state, hide_overlay))
            ctrl._state = state

        def _fake_hide(**_kw: object) -> None:
            events.append(("hide_immediate",))

        def _fake_sleep(seconds: float) -> None:
            events.append(("grace_sleep", seconds))

        def _fake_exec(action: str) -> tuple[bool, str]:
            events.append(("execute_power", action, ctrl._turn_lock.locked()))
            return True, "mocked ok"

        with mock.patch.object(ctrl, "speak_text", side_effect=_fake_speak), \
             mock.patch.object(ctrl, "stop_speaking", side_effect=_fake_stop_speaking), \
             mock.patch.object(ctrl, "_set_state", side_effect=_fake_set_state), \
             mock.patch.object(ctrl._overlay, "hide_immediate", side_effect=_fake_hide), \
             mock.patch.object(tray.time, "sleep", side_effect=_fake_sleep), \
             mock.patch.object(router, "execute_power_action", side_effect=_fake_exec), \
             mock.patch.object(ctrl, "_ask_gemini") as gemini_mock, \
             mock.patch.object(
                 tray.logger,
                 "log_event",
                 side_effect=lambda ev, **kw: logs.append((ev, kw)),
             ):
            reply = ctrl.handle_command("shut down laptop", speak_reply=True, from_voice=True)

        self.assertEqual(reply, "Shutting down.")
        gemini_mock.assert_not_called()
        self.assertEqual(
            events,
            [
                ("speak", "Shutting down.", True),
                ("stop_speaking", False, False),
                ("set_state", tray.JarvisState.IDLE, True),
                ("hide_immediate",),
                ("grace_sleep", 0.4),
                ("execute_power", "shutdown", False),
            ],
        )
        self.assertTrue(any(ev == "power_command_matched" for ev, _kw in logs))
        self.assertTrue(
            any(
                ev == "power_command_executed"
                and kw.get("ok") is True
                and kw.get("extra", {}).get("action") == "shutdown"
                and kw.get("extra", {}).get("matched_phrase") == "shut down laptop"
                for ev, kw in logs
            ),
            logs,
        )

    def test_voice_turn_releases_turn_lock_before_running_power_command(self) -> None:
        ctrl = tray.JarvisTrayController()
        lock_states: list[tuple[str, bool]] = []

        ctrl._turn_lock.acquire()
        with mock.patch.object(ctrl, "stop_speaking"), \
             mock.patch.object(ctrl, "_listen_once_non_interactive", return_value="restart laptop"), \
             mock.patch.object(ctrl, "speak_text"), \
             mock.patch.object(ctrl._overlay, "hide_immediate"), \
             mock.patch.object(tray.time, "sleep"), \
             mock.patch.object(
                 router,
                 "execute_power_action",
                 side_effect=lambda action: (
                     lock_states.append((action, ctrl._turn_lock.locked())),
                     (True, "mocked ok"),
                 )[1],
             ), \
             mock.patch.object(tray.logger, "log_event"):
            ctrl._run_voice_turn()

        self.assertEqual(lock_states, [("restart", False)])
        self.assertFalse(ctrl._turn_lock.locked())

    def test_tray_logs_power_action_error_without_crashing(self) -> None:
        ctrl = tray.JarvisTrayController()
        logs: list[tuple[str, dict]] = []
        with mock.patch.object(ctrl, "speak_text"), \
             mock.patch.object(ctrl, "stop_speaking"), \
             mock.patch.object(ctrl._overlay, "hide_immediate"), \
             mock.patch.object(tray.time, "sleep"), \
             mock.patch.object(router, "execute_power_action", return_value=(False, "access denied")), \
             mock.patch.object(
                 tray.logger,
                 "log_event",
                 side_effect=lambda ev, **kw: logs.append((ev, kw)),
             ):
            reply = ctrl.handle_command("restart", speak_reply=True, from_voice=True)

        self.assertEqual(reply, "Restarting.")
        self.assertEqual(ctrl.state, tray.JarvisState.IDLE)
        self.assertTrue(
            any(
                ev == "power_command_executed"
                and kw.get("ok") is False
                and "access denied" in kw.get("detail", "")
                for ev, kw in logs
            ),
            logs,
        )

    def test_existing_routes_unaffected(self) -> None:
        rtr = router.CommandRouter(execute_actions=False)
        cases = (
            ("play music", "media_play_pause"),
            ("explain my clipboard", "clipboard_explain"),
            ("take a screenshot", "screenshot"),
            ("open study mode", "scene_launch"),
            ("search youtube for lofi hip hop", "youtube_search"),
            ("open hotstar", "launch_app"),
        )
        for phrase, expected_intent in cases:
            res = rtr.route(phrase)
            self.assertEqual(res.intent, expected_intent, phrase)


if __name__ == "__main__":
    unittest.main()
