from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import router
import tray


class TestScreenshotFeature(unittest.TestCase):
    def test_trigger_matching_local_only(self) -> None:
        rtr = router.CommandRouter(execute_actions=False)
        for phrase in (
            "capture the screen",
            "capture screen",
            "capture my screen",
            "take a screenshot",
            "take screenshot",
            "take a screen shot",
            "screenshot",
            "save a screenshot",
            "grab a screenshot",
        ):
            res = rtr.route(phrase)
            self.assertEqual(res.route, "local", phrase)
            self.assertEqual(res.intent, "screenshot", phrase)
            self.assertTrue(res.metadata.get("defer_to_tray"), phrase)

    def test_non_screenshot_routes_not_hijacked(self) -> None:
        rtr = router.CommandRouter(execute_actions=False)
        for phrase in (
            "explain my clipboard",
            "play music",
            "open chrome",
            "search google for screenshot tool",
            "how do I take a screenshot on Mac",
        ):
            res = rtr.route(phrase)
            self.assertNotEqual(res.intent, "screenshot", phrase)

    def test_filename_formatting_and_collision_handling(self) -> None:
        fixed_now = datetime(2026, 12, 29, 20, 54, 8)
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            p0 = router.build_screenshot_path(folder, now=fixed_now)
            self.assertEqual(p0.name, "jarvis_20261229_205408.png")
            p0.write_bytes(b"png")

            p1 = router.build_screenshot_path(folder, now=fixed_now)
            self.assertEqual(p1.name, "jarvis_20261229_205408_1.png")
            p1.write_bytes(b"png")

            p2 = router.build_screenshot_path(folder, now=fixed_now)
            self.assertEqual(p2.name, "jarvis_20261229_205408_2.png")

    def test_folder_resolution_fallback_creates_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp)
            with mock.patch.object(router, "_get_windows_screenshots_known_folder", return_value=None), \
                 mock.patch.object(router, "_get_windows_screenshots_registry_path", return_value=None), \
                 mock.patch.object(router.Path, "home", return_value=fake_home):
                resolved = router.resolve_screenshots_dir()
                self.assertEqual(resolved, fake_home / "Pictures" / "Screenshots")
                self.assertTrue(resolved.exists())

    def test_tray_success_sequence_and_sticky_capsule(self) -> None:
        ctrl = tray.JarvisTrayController()
        events: list[tuple] = []
        with mock.patch.object(ctrl._overlay, "hide_immediate", side_effect=lambda **_k: events.append(("hide_immediate",))), \
             mock.patch.object(tray.time, "sleep", side_effect=lambda s: events.append(("sleep", s))), \
             mock.patch.object(router, "resolve_screenshots_dir", return_value=Path(r"C:\Fake\Screenshots")), \
             mock.patch.object(router, "build_screenshot_path", return_value=Path(r"C:\Fake\Screenshots\jarvis_20261229_205408.png")), \
             mock.patch.object(router, "capture_primary_monitor_png", side_effect=lambda p: (events.append(("capture", str(p))), p)[1]), \
             mock.patch.object(ctrl._overlay, "show", side_effect=lambda lbl, *_a, **kw: events.append(("show", lbl, kw.get("mode"), kw.get("hold_ms")))), \
             mock.patch.object(tray.logger, "log_event"):
            ctrl._run_screenshot_capture("TIER_1_AUTO", "test")

        self.assertEqual(events[0], ("hide_immediate",))
        self.assertEqual(events[1][0], "sleep")
        self.assertTrue(0.12 <= events[1][1] <= 0.16)
        self.assertEqual(events[2][0], "capture")
        self.assertEqual(events[3], ("show", "Screenshot saved", "action", 1400))

    def test_tray_failure_logs_exception_and_shows_failed_sticky(self) -> None:
        ctrl = tray.JarvisTrayController()
        logs: list[tuple[str, dict]] = []
        shows: list[tuple] = []
        with mock.patch.object(ctrl._overlay, "hide_immediate"), \
             mock.patch.object(tray.time, "sleep"), \
             mock.patch.object(router, "resolve_screenshots_dir", return_value=Path(r"C:\Fake\Screenshots")), \
             mock.patch.object(router, "build_screenshot_path", return_value=Path(r"C:\Fake\Screenshots\x.png")), \
             mock.patch.object(router, "capture_primary_monitor_png", side_effect=RuntimeError("capture boom")), \
             mock.patch.object(ctrl._overlay, "show", side_effect=lambda lbl, *_a, **kw: shows.append((lbl, kw.get("mode"), kw.get("hold_ms")))), \
             mock.patch.object(tray.logger, "log_event", side_effect=lambda ev, **kw: logs.append((ev, kw))):
            ctrl._run_screenshot_capture("TIER_1_AUTO", "test")

        self.assertEqual(shows, [("Screenshot failed", "action", 1400)])
        self.assertTrue(
            any(
                ev == "screenshot_failed"
                and kw.get("ok") is False
                and "capture boom" in kw.get("detail", "")
                and "Traceback" in kw.get("detail", "")
                for ev, kw in logs
            ),
            logs,
        )

    def test_handle_command_spawns_worker_without_blocking_or_llm(self) -> None:
        ctrl = tray.JarvisTrayController()
        with mock.patch.object(ctrl, "_spawn_worker") as sp, \
             mock.patch.object(ctrl, "_ask_gemini") as mg, \
             mock.patch.object(ctrl, "speak_text") as ms:
            reply = ctrl.handle_command("take a screenshot", speak_reply=True, from_voice=True)
        self.assertEqual(reply, "")
        sp.assert_called_once()
        self.assertEqual(sp.call_args.args[0], "jarvis-screenshot")
        mg.assert_not_called()
        ms.assert_not_called()


if __name__ == "__main__":
    unittest.main()
