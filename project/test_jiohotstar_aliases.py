from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import router


class TestJioHotstarAliases(unittest.TestCase):
    def _route_with_mocks(
        self,
        text: str,
        *,
        apps_config_path: Path | None = None,
    ) -> tuple[router.RouteResult, mock.MagicMock, list[tuple[str, dict]]]:
        logs: list[tuple[str, dict]] = []
        rtr = router.CommandRouter(
            execute_actions=True,
            apps_config_path=apps_config_path,
        )
        with mock.patch.object(
            router,
            "_launch_app_entry",
            return_value=(True, "chrome_proxy.exe", ["chrome_proxy.exe", "--app-id=fake"]),
        ) as launch_mock, mock.patch.object(
            router.logger,
            "log_event",
            side_effect=lambda ev, **kw: logs.append((ev, kw)),
        ):
            res = rtr.route(text)
        return res, launch_mock, logs

    def test_required_variants_resolve_to_jiohotstar(self) -> None:
        cases = (
            ("open hotstar", "hotstar"),
            ("open geo hotstar", "geo hotstar"),
            ("open heart star", "heart star"),
            ("launch jiohotstar", "jiohotstar"),
            ("open jio hotstar", "jio hotstar"),
            ("open hot star", "hot star"),
            ("open hard start", "hard start"),
            ("open gio hotstar", "gio hotstar"),
            ("open heart style", "heart style"),
            ("open jio star", "jio star"),
            ("launch geo star", "geo star"),
        )
        for phrase, expected_alias in cases:
            res, launch_mock, logs = self._route_with_mocks(phrase)
            self.assertEqual(res.route, "local", phrase)
            self.assertEqual(res.intent, "launch_app", phrase)
            self.assertEqual(res.metadata["app_name"], "jiohotstar", phrase)
            self.assertEqual(res.metadata["target_key"], "jiohotstar", phrase)
            self.assertEqual(res.metadata["matched_alias"], expected_alias, phrase)
            self.assertEqual(res.response, "Opening JioHotstar.", phrase)
            launch_mock.assert_called_once()
            self.assertTrue(
                any(
                    ev == "app_alias_matched"
                    and f"matched_alias={expected_alias!r}" in kw.get("detail", "")
                    and "target_key='jiohotstar'" in kw.get("detail", "")
                    and kw.get("extra", {}).get("matched_alias") == expected_alias
                    and kw.get("extra", {}).get("target_key") == "jiohotstar"
                    for ev, kw in logs
                ),
                f"{phrase}: {logs}",
            )

    def test_works_when_apps_json_uses_jiohotstar_key_directly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "apps.json"
            cfg.write_text(
                json.dumps(
                    {
                        "jiohotstar": {
                            "exe": r"C:\Program Files\Google\Chrome\Application\chrome_proxy.exe",
                            "profile": "Default",
                            "app_id": "anjfggjifjlkpkdkjgabelikpnifnhoa",
                        }
                    }
                ),
                encoding="utf-8",
            )
            res, launch_mock, logs = self._route_with_mocks("open heart star", apps_config_path=cfg)
            self.assertEqual(res.route, "local")
            self.assertEqual(res.intent, "launch_app")
            self.assertEqual(res.metadata["app_name"], "jiohotstar")
            self.assertNotIn("allowlist_key", res.metadata)
            self.assertEqual(res.response, "Opening JioHotstar.")
            launch_mock.assert_called_once()
            self.assertTrue(
                any(
                    ev == "app_alias_matched"
                    and kw.get("extra", {}).get("target_key") == "jiohotstar"
                    for ev, kw in logs
                )
            )

    def test_unrelated_and_bare_phrases_do_not_launch_jiohotstar(self) -> None:
        rtr = router.CommandRouter(execute_actions=False)
        phrases = (
            "my heart skipped a beat",
            "that was a hard start to the day",
            "tell me about heart style",
            "what is a hot star in astronomy",
            "is geo hotstar down right now",
            "heart star",
            "hard start",
            "hot star",
            "hotstar",
            "jiohotstar",
            "geo hotstar",
            "gio hotstar",
            "heart style",
        )
        with mock.patch.object(router, "_launch_app_entry") as launch_mock:
            for phrase in phrases:
                res = rtr.route(phrase)
                self.assertNotEqual(res.intent, "launch_app", phrase)
                self.assertEqual(res.route, "cloud_gemini", phrase)
                launch_mock.assert_not_called()

    def test_existing_app_launch_route_unchanged(self) -> None:
        res, launch_mock, logs = self._route_with_mocks("open chrome")
        self.assertEqual(res.route, "local")
        self.assertEqual(res.intent, "launch_app")
        self.assertEqual(res.metadata["app_name"], "chrome")
        self.assertEqual(res.response, "Opening chrome.")
        launch_mock.assert_called_once()
        self.assertFalse(any(ev == "app_alias_matched" for ev, _kw in logs))


if __name__ == "__main__":
    unittest.main()
