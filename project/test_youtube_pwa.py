from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import router
import tray


class TestYouTubePWASearch(unittest.TestCase):
    def _write_apps(self, tmp: str, data: dict[str, object]) -> Path:
        path = Path(tmp) / "apps.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_search_youtube_launches_pwa_with_encoded_url(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_proxy = Path(tmp) / "chrome_proxy.exe"
            fake_proxy.write_bytes(b"proxy")
            apps_cfg = self._write_apps(
                tmp,
                {
                    "youtube": {
                        "exe": str(fake_proxy),
                        "profile": "Profile 2",
                        "app_id": "agimnkijcaahngcdmfeangaknmldooml",
                    }
                },
            )
            rtr = router.CommandRouter(
                execute_actions=True,
                execute_urls=True,
                apps_config_path=apps_cfg,
            )
            with mock.patch.object(router.subprocess, "Popen") as popen_mock, \
                 mock.patch.object(router.logger, "log_event") as log_mock:
                res = rtr.route("search youtube for lofi hip hop")

            expected_url = "https://www.youtube.com/results?search_query=lofi+hip+hop"
            expected_argv = [
                str(fake_proxy),
                "--profile-directory=Profile 2",
                "--app-id=agimnkijcaahngcdmfeangaknmldooml",
                expected_url,
            ]
            self.assertEqual(res.route, "local")
            self.assertEqual(res.intent, "youtube_search")
            self.assertTrue(res.metadata["ok"])
            self.assertTrue(res.metadata["is_pwa"])
            self.assertEqual(res.metadata["url"], expected_url)
            self.assertEqual(res.metadata["argv"], expected_argv)
            self.assertEqual(res.metadata["browser"], "youtube_pwa")
            self.assertEqual(res.response, "Searching YouTube for lofi hip hop.")
            popen_mock.assert_called_once_with(expected_argv, shell=False)
            log_mock.assert_not_called()

    def test_missing_or_malformed_youtube_entry_warns_and_falls_back(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_chrome = Path(tmp) / "chrome.exe"
            fake_chrome.write_bytes(b"chrome")

            cases = (
                {"chrome": str(fake_chrome)},
                {"chrome": str(fake_chrome), "youtube": {"profile": "Default"}},
                {"chrome": str(fake_chrome), "youtube": "not-a-pwa-dict"},
            )
            for payload in cases:
                apps_cfg = self._write_apps(tmp, payload)
                rtr = router.CommandRouter(
                    execute_actions=True,
                    execute_urls=True,
                    apps_config_path=apps_cfg,
                )
                logs: list[tuple[str, dict]] = []
                with mock.patch.object(router.subprocess, "Popen") as popen_mock, \
                     mock.patch.object(
                         router.logger,
                         "log_event",
                         side_effect=lambda ev, **kw: logs.append((ev, kw)),
                     ):
                    res = rtr.route("search youtube for lofi hip hop")

                expected_url = "https://www.youtube.com/results?search_query=lofi+hip+hop"
                self.assertEqual(res.route, "local")
                self.assertEqual(res.intent, "youtube_search")
                self.assertTrue(res.metadata["ok"])
                self.assertFalse(res.metadata["is_pwa"])
                self.assertEqual(res.metadata["url"], expected_url)
                popen_mock.assert_called_once_with(
                    [str(fake_chrome), "--profile-directory=Default", expected_url],
                    shell=False,
                )
                self.assertTrue(
                    any(ev == "youtube_pwa_fallback" and kw.get("ok") is False for ev, kw in logs),
                    f"Expected youtube_pwa_fallback warning for {payload}: {logs}",
                )

    def test_tray_deferred_launch_uses_youtube_pwa_argv_and_falls_back_on_oserror(self) -> None:
        ctrl = tray.JarvisTrayController()
        with tempfile.TemporaryDirectory() as tmp:
            fake_proxy = Path(tmp) / "chrome_proxy.exe"
            fake_proxy.write_bytes(b"proxy")
            fake_chrome = Path(tmp) / "chrome.exe"
            fake_chrome.write_bytes(b"chrome")
            apps_cfg = self._write_apps(
                tmp,
                {
                    "chrome": str(fake_chrome),
                    "youtube": {
                        "exe": str(fake_proxy),
                        "profile": "Default",
                        "app_id": "agimnkijcaahngcdmfeangaknmldooml",
                    },
                },
            )
            ctrl._command_router.apps_config_path = apps_cfg
            expected_url = "https://www.youtube.com/results?search_query=lofi+hip+hop"
            expected_pwa_argv = [
                str(fake_proxy),
                "--profile-directory=Default",
                "--app-id=agimnkijcaahngcdmfeangaknmldooml",
                expected_url,
            ]

            with mock.patch.object(tray.subprocess, "Popen") as popen_mock, \
                 mock.patch.object(ctrl, "speak_text"), \
                 mock.patch.object(ctrl._overlay, "show"), \
                 mock.patch.object(tray.logger, "log_event"):
                reply = ctrl.handle_command(
                    "search youtube for lofi hip hop",
                    speak_reply=False,
                    from_voice=False,
                )
            self.assertEqual(reply, "Searching YouTube for lofi hip hop.")
            popen_mock.assert_called_once_with(expected_pwa_argv, shell=False)

            # Fallback to normal Chrome if Popen raises OSError for the PWA binary.
            logs: list[tuple[str, dict]] = []
            with mock.patch.object(
                tray.subprocess,
                "Popen",
                side_effect=[OSError("proxy failed"), mock.MagicMock()],
            ) as popen_mock, \
                 mock.patch.object(ctrl, "speak_text"), \
                 mock.patch.object(ctrl._overlay, "show"), \
                 mock.patch.object(
                     tray.logger,
                     "log_event",
                     side_effect=lambda ev, **kw: logs.append((ev, kw)),
                 ):
                ctrl.handle_command(
                    "search youtube for lofi hip hop",
                    speak_reply=False,
                    from_voice=False,
                )
            self.assertEqual(popen_mock.call_count, 2)
            self.assertEqual(popen_mock.call_args_list[0].args[0], expected_pwa_argv)
            self.assertEqual(
                popen_mock.call_args_list[1].args[0],
                [str(fake_chrome), "--profile-directory=Default", expected_url],
            )
            self.assertTrue(
                any(ev == "youtube_pwa_fallback" and kw.get("ok") is False for ev, kw in logs),
                logs,
            )


if __name__ == "__main__":
    unittest.main()
