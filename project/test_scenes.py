from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import router
import tray


class TestWorkspaceScenes(unittest.TestCase):
    def test_starter_scenes_json_valid_and_contains_all_six_scenes(self) -> None:
        logs: list[tuple[str, dict]] = []
        with mock.patch.object(
            router.logger,
            "log_event",
            side_effect=lambda ev, **kw: logs.append((ev, kw)),
        ):
            scenes = router.load_scenes(router.SCENES_CONFIG_PATH)

        expected = {"study", "project", "music", "sports", "gaming", "movie"}
        self.assertEqual(set(scenes.keys()), expected)
        for name, scene in scenes.items():
            self.assertTrue(scene.apps, f"{name} should have apps configured")
            self.assertIsNone(scene.volume, f"{name} should omit volume by default")
            self.assertTrue(scene.skip_if_running, f"{name} should default skip_if_running=True")
        self.assertEqual(logs, [], f"Unexpected warnings loading starter scenes.json: {logs}")

    def test_missing_and_malformed_scenes_fallback_and_log_warning(self) -> None:
        logs: list[tuple[str, dict]] = []
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            router.logger,
            "log_event",
            side_effect=lambda ev, **kw: logs.append((ev, kw)),
        ):
            missing = Path(tmp) / "does_not_exist.json"
            self.assertEqual(router.load_scenes(missing), {})
            self.assertTrue(
                any(ev == "scenes_config_warning" and kw.get("ok") is False for ev, kw in logs)
            )

            logs.clear()
            bad = Path(tmp) / "scenes.json"
            bad.write_text("{not valid json", encoding="utf-8")
            self.assertEqual(router.load_scenes(bad), {})
            self.assertTrue(
                any(ev == "scenes_config_warning" and kw.get("ok") is False for ev, kw in logs)
            )

            logs.clear()
            bad.write_text(json.dumps(["not", "an", "object"]), encoding="utf-8")
            self.assertEqual(router.load_scenes(bad), {})
            self.assertTrue(
                any(ev == "scenes_config_warning" and kw.get("ok") is False for ev, kw in logs)
            )

    def test_schema_validation_handles_bad_fields_gracefully(self) -> None:
        logs: list[tuple[str, dict]] = []
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            router.logger,
            "log_event",
            side_effect=lambda ev, **kw: logs.append((ev, kw)),
        ):
            cfg = Path(tmp) / "scenes.json"
            cfg.write_text(
                json.dumps(
                    {
                        "study": {
                            "aliases": ["study time", 123],
                            "apps": ["chrome", "missing_app", "chrome"],
                            "volume": True,
                            "skip_if_running": "nope",
                        },
                        "movie": {
                            "apps": ["netflix"],
                            "volume": 150,
                            "skip_if_running": False,
                        },
                        "broken": "not-a-dict",
                    }
                ),
                encoding="utf-8",
            )
            scenes = router.load_scenes(cfg)

        self.assertEqual(set(scenes.keys()), {"study", "movie"})
        self.assertEqual(scenes["study"].apps, ("chrome", "missing_app"))
        self.assertIn("study time", scenes["study"].aliases)
        self.assertIn("study mode", scenes["study"].aliases)
        self.assertIsNone(scenes["study"].volume)
        self.assertTrue(scenes["study"].skip_if_running)

        self.assertEqual(scenes["movie"].volume, 100)
        self.assertFalse(scenes["movie"].skip_if_running)
        self.assertGreaterEqual(len(logs), 4)

    def test_malformed_reload_preserves_last_known_good_scenes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            router.logger, "log_event"
        ) as log_mock:
            cfg = Path(tmp) / "scenes.json"
            cfg.write_text(
                json.dumps({"music": {"aliases": ["music mode"], "apps": ["spotify"]}}),
                encoding="utf-8",
            )
            rtr = router.CommandRouter(execute_actions=False, scenes_config_path=cfg)
            self.assertIn("music", rtr._scenes)

            # Corrupt the file with a different size/content to trigger reload.
            cfg.write_text("{corrupt json payload here!!!", encoding="utf-8")
            with mock.patch.object(router, "_launch_app_entry"):
                res = rtr.route("open music mode")
            self.assertEqual(res.intent, "scene_launch")
            self.assertEqual(res.metadata["scene"], "music")
            self.assertTrue(
                any(call.args[0] == "scenes_config_warning" for call in log_mock.call_args_list)
            )

    def test_alias_matching_ahead_of_generic_app_launch(self) -> None:
        cases = (
            ("study mode", "study", "Study mode ready."),
            ("open study mode", "study", "Study mode ready."),
            ("switch to project mode", "project", "Project mode ready."),
            ("launch music mode", "music", "Music mode ready."),
            ("activate sports mode", "sports", "Sports mode ready."),
            ("enter gaming mode", "gaming", "Gaming mode ready."),
            ("movie mode", "movie", "Movie mode ready."),
            ("Hey Jarvis, open movie mode!", "movie", "Movie mode ready."),
        )
        launched_calls: list[object] = []
        rtr = router.CommandRouter(
            execute_actions=True,
            is_app_running_fn=lambda _k, _e: False,
        )
        with mock.patch.object(
            router,
            "_launch_app_entry",
            side_effect=lambda entry: (launched_calls.append(entry), (True, "ok", ["cmd"]))[1],
        ), mock.patch.object(
            router, "set_volume"
        ) as vol_mock, mock.patch.object(
            router.logger, "log_event"
        ):
            for phrase, expected_scene, expected_reply in cases:
                launched_calls.clear()
                res = rtr.route(phrase)
                self.assertEqual(res.route, "local", phrase)
                self.assertEqual(res.intent, "scene_launch", phrase)
                self.assertEqual(res.metadata["scene"], expected_scene, phrase)
                self.assertEqual(res.response, expected_reply, phrase)
                self.assertEqual(len(launched_calls), len(res.metadata["apps"]), phrase)
                vol_mock.assert_not_called()

    def test_skip_if_running_default_and_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "scenes.json"
            cfg.write_text(
                json.dumps(
                    {
                        "study": {"apps": ["chrome", "docs"]},
                        "movie": {"apps": ["netflix", "jiohotstar"], "skip_if_running": False},
                    }
                ),
                encoding="utf-8",
            )
            running = {"chrome"}
            rtr = router.CommandRouter(
                execute_actions=True,
                scenes_config_path=cfg,
                is_app_running_fn=lambda key, _entry: key in running,
            )
            launched_entries: list[object] = []
            with mock.patch.object(
                router,
                "_launch_app_entry",
                side_effect=lambda entry: (launched_entries.append(entry), (True, "ok", ["x"]))[1],
            ), mock.patch.object(router.logger, "log_event"):
                study_res = rtr.route("open study mode")
                self.assertEqual(study_res.metadata["skipped"], ["chrome"])
                self.assertEqual(study_res.metadata["launched"], ["docs"])
                self.assertEqual(study_res.response, "Study mode ready.")
                self.assertEqual(len(launched_entries), 1)

                # skip_if_running=False forces launching even if already running.
                launched_entries.clear()
                running.update({"netflix", "jiohotstar"})
                movie_res = rtr.route("movie mode")
                self.assertEqual(movie_res.metadata["skipped"], [])
                self.assertEqual(movie_res.metadata["launched"], ["netflix", "jiohotstar"])
                self.assertEqual(len(launched_entries), 2)

    def test_optional_scene_volume_applied_only_when_configured(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "scenes.json"
            cfg.write_text(
                json.dumps(
                    {
                        "music": {"apps": ["spotify"], "volume": 35},
                        "project": {"apps": ["vscode"]},
                    }
                ),
                encoding="utf-8",
            )
            rtr = router.CommandRouter(
                execute_actions=True,
                scenes_config_path=cfg,
                is_app_running_fn=lambda _k, _e: False,
            )
            with mock.patch.object(
                router, "_launch_app_entry", return_value=(True, "ok", ["x"])
            ), mock.patch.object(
                router, "set_volume", return_value=(True, "Volume set to 35%.", {})
            ) as vol_mock, mock.patch.object(router.logger, "log_event"):
                res_music = rtr.route("music mode")
                self.assertEqual(res_music.metadata["volume"], 35)
                vol_mock.assert_called_once_with(35)

                vol_mock.reset_mock()
                res_project = rtr.route("project mode")
                self.assertIsNone(res_project.metadata["volume"])
                vol_mock.assert_not_called()

    def test_partial_failure_isolates_errors_and_continues(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "scenes.json"
            cfg.write_text(
                json.dumps(
                    {
                        "movie": {
                            "apps": ["nonexistent_app", "netflix", "hot star"],
                        }
                    }
                ),
                encoding="utf-8",
            )
            logs: list[tuple[str, dict]] = []
            attempts: list[str] = []

            def _fake_launch(entry: object) -> tuple[bool, str, list[str]]:
                app_id = entry.get("app_id") if isinstance(entry, dict) else str(entry)
                attempts.append(str(app_id))
                if app_id == "eppojlglocelodeimnohnlnionkobfln":  # netflix
                    raise RuntimeError("PWA boom")
                return True, "chrome_proxy.exe", ["chrome_proxy.exe"]

            rtr = router.CommandRouter(
                execute_actions=True,
                scenes_config_path=cfg,
                is_app_running_fn=lambda _k, _e: False,
            )
            with mock.patch.object(
                router, "_launch_app_entry", side_effect=_fake_launch
            ), mock.patch.object(
                router.logger,
                "log_event",
                side_effect=lambda ev, **kw: logs.append((ev, kw)),
            ):
                res = rtr.route("open movie mode")

            self.assertEqual(res.intent, "scene_launch")
            self.assertTrue(res.metadata["partial_failure"])
            self.assertFalse(res.metadata["ok"])
            self.assertEqual(res.metadata["launched"], ["hot star"])
            self.assertEqual(len(res.metadata["failed"]), 2)
            self.assertIn("Movie mode ready, but", res.response)
            self.assertIn("Netflix", res.response)
            # Verified netflix raised AND hot star still launched right after it.
            self.assertEqual(
                attempts,
                ["eppojlglocelodeimnohnlnionkobfln", "anjfggjifjlkpkdkjgabelikpnifnhoa"],
            )
            self.assertEqual(
                sum(1 for ev, kw in logs if ev == "scene_app_failed" and kw.get("ok") is False),
                2,
            )

    def test_is_app_running_for_native_and_pwa(self) -> None:
        self.assertTrue(
            router.is_app_running(
                "spotify",
                r"C:\Users\me\AppData\Roaming\Spotify\Spotify.exe",
                process_names={"spotify.exe", "explorer.exe"},
            )
        )
        self.assertFalse(
            router.is_app_running(
                "vlc",
                r"C:\Program Files\VideoLAN\VLC\vlc.exe",
                process_names={"spotify.exe"},
            )
        )
        self.assertTrue(
            router.is_app_running(
                "netflix",
                {
                    "exe": r"C:\Program Files\Google\Chrome\Application\chrome_proxy.exe",
                    "app_id": "eppojlglocelodeimnohnlnionkobfln",
                },
                chrome_app_ids={"eppojlglocelodeimnohnlnionkobfln"},
            )
        )
        self.assertFalse(
            router.is_app_running(
                "netflix",
                {
                    "exe": r"C:\Program Files\Google\Chrome\Application\chrome_proxy.exe",
                    "app_id": "eppojlglocelodeimnohnlnionkobfln",
                },
                chrome_app_ids=set(),
            )
        )

    def test_non_interference_with_media_clipboard_screenshot_and_casual_routes(self) -> None:
        rtr = router.CommandRouter(execute_actions=False)
        non_scene_cases = (
            ("play music", "media_play_pause"),
            ("pause music", "media_play_pause"),
            ("stop video", "media_play_pause"),
            ("explain my clipboard", "clipboard_explain"),
            ("take a screenshot", "screenshot"),
            ("capture screen", "screenshot"),
            ("search google for study mode", "web_search"),
            ("search youtube for gaming mode", "youtube_search"),
            ("open hotstar", "launch_app"),
            ("open chrome", "launch_app"),
            ("I love movie mode on Friday nights", "cloud_chat"),
            ("let's talk about my project", "cloud_chat"),
        )
        for phrase, expected_intent in non_scene_cases:
            res = rtr.route(phrase)
            self.assertNotEqual(res.intent, "scene_launch", phrase)
            self.assertEqual(res.intent, expected_intent, phrase)

    def test_tray_speaks_scene_confirmation_via_piper_and_skips_gemini(self) -> None:
        ctrl = tray.JarvisTrayController()
        ctrl._command_router._is_app_running_fn = lambda _k, _e: False
        with mock.patch.object(
            router, "_launch_app_entry", return_value=(True, "ok", ["cmd"])
        ), mock.patch.object(
            ctrl, "_ask_gemini"
        ) as mg, mock.patch.object(
            ctrl, "speak_text"
        ) as ms, mock.patch.object(
            ctrl._overlay, "show"
        ) as overlay_show, mock.patch.object(
            tray.logger, "log_event"
        ), mock.patch.object(
            router.logger, "log_event"
        ):
            reply = ctrl.handle_command("open study mode", speak_reply=True, from_voice=True)

        self.assertEqual(reply, "Study mode ready.")
        mg.assert_not_called()
        ms.assert_called_once_with("Study mode ready.", local=True)
        overlay_show.assert_called()
        self.assertEqual(overlay_show.call_args.args[0], "Study mode ready")

    def test_folder_entry_in_study_mode_string_and_typed_dict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            books_dir = Path(tmp) / "Subjects"
            books_dir.mkdir()
            notes_dir = Path(tmp) / "TypedNotes"
            notes_dir.mkdir()
            fake_exe = Path(tmp) / "gemini.exe"
            fake_exe.write_bytes(b"exe")

            apps_cfg = Path(tmp) / "apps.json"
            apps_cfg.write_text(
                json.dumps(
                    {
                        "gemini": str(fake_exe),
                        "books": str(books_dir),
                        "typed_notes": {"type": "folder", "path": str(notes_dir)},
                    }
                ),
                encoding="utf-8",
            )
            scenes_cfg = Path(tmp) / "scenes.json"
            scenes_cfg.write_text(
                json.dumps(
                    {
                        "study": {
                            "aliases": ["study mode", "open study mode"],
                            "apps": ["gemini", "books", "typed_notes"],
                        }
                    }
                ),
                encoding="utf-8",
            )

            # Policy accepts both plain folder string and type=="folder" dict without exe/app_id.
            approved = router.load_approved_apps(apps_cfg)
            self.assertIn("typed_notes", approved)
            self.assertTrue(router.is_folder_app_entry(approved["books"]))
            self.assertTrue(router.is_folder_app_entry(approved["typed_notes"]))
            self.assertEqual(
                router.classify_app_launch("typed_notes", approved).tier,
                router.ActionTier.TIER_1_AUTO,
            )

            # Generic explorer.exe running must NOT skip folder entries.
            self.assertFalse(
                router.is_app_running(
                    "books",
                    approved["books"],
                    process_names={"explorer.exe"},
                )
            )
            self.assertFalse(
                router.is_app_running(
                    "typed_notes",
                    approved["typed_notes"],
                    process_names={"explorer.exe"},
                )
            )

            started_folders: list[str] = []
            launched_procs: list[list[str]] = []

            def _fake_startfile(path: str) -> None:
                started_folders.append(path)

            def _fake_popen(argv: list[str], **_kw: object) -> mock.MagicMock:
                launched_procs.append(argv)
                return mock.MagicMock()

            rtr = router.CommandRouter(
                execute_actions=True,
                apps_config_path=apps_cfg,
                scenes_config_path=scenes_cfg,
                # Even if a generic running check returns True, folders must NOT be skipped.
                is_app_running_fn=lambda _k, _e: True,
            )
            with mock.patch.object(router.os, "startfile", side_effect=_fake_startfile), \
                 mock.patch.object(router.subprocess, "Popen", side_effect=_fake_popen), \
                 mock.patch.object(router.logger, "log_event"):
                res = rtr.route("open study mode")

            self.assertEqual(res.intent, "scene_launch")
            self.assertTrue(res.metadata["ok"])
            self.assertEqual(res.metadata["skipped"], ["gemini"])
            self.assertEqual(res.metadata["launched"], ["books", "typed_notes"])
            self.assertEqual(started_folders, [str(books_dir), str(notes_dir)])
            self.assertEqual(launched_procs, [])
            self.assertEqual(res.response, "Study mode ready.")

    def test_folder_failure_in_study_mode_is_isolated_and_logged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing_dir = Path(tmp) / "MissingSubjects"
            broken_dir = Path(tmp) / "BrokenFolder"
            broken_dir.mkdir()
            fake_exe = Path(tmp) / "gemini.exe"
            fake_exe.write_bytes(b"exe")

            apps_cfg = Path(tmp) / "apps.json"
            apps_cfg.write_text(
                json.dumps(
                    {
                        "books": {"type": "folder", "path": str(missing_dir)},
                        "broken_folder": str(broken_dir),
                        "gemini": str(fake_exe),
                    }
                ),
                encoding="utf-8",
            )
            scenes_cfg = Path(tmp) / "scenes.json"
            scenes_cfg.write_text(
                json.dumps({"study": {"apps": ["books", "broken_folder", "gemini"]}}),
                encoding="utf-8",
            )
            logs: list[tuple[str, dict]] = []
            launched_procs: list[list[str]] = []

            rtr = router.CommandRouter(
                execute_actions=True,
                apps_config_path=apps_cfg,
                scenes_config_path=scenes_cfg,
                is_app_running_fn=lambda _k, _e: False,
            )
            with mock.patch.object(router.os, "startfile", side_effect=OSError("access denied")), \
                 mock.patch.object(
                     router.subprocess,
                     "Popen",
                     side_effect=lambda argv, **_kw: (launched_procs.append(argv), mock.MagicMock())[1],
                 ), \
                 mock.patch.object(
                     router.logger,
                     "log_event",
                     side_effect=lambda ev, **kw: logs.append((ev, kw)),
                 ):
                res = rtr.route("open study mode")

            self.assertEqual(res.intent, "scene_launch")
            self.assertTrue(res.metadata["partial_failure"])
            self.assertEqual(res.metadata["launched"], ["gemini"])
            self.assertEqual([f["app"] for f in res.metadata["failed"]], ["books", "broken_folder"])
            self.assertEqual(launched_procs, [[str(fake_exe)]])
            self.assertIn("Study mode ready, but", res.response)
            self.assertIn("Books", res.response)
            self.assertEqual(
                sum(1 for ev, kw in logs if ev == "scene_app_failed" and kw.get("ok") is False),
                2,
            )

    def test_uwp_asphalt_in_gaming_mode_and_skip_if_running_safe(self) -> None:
        uri = r"shell:AppsFolder\A278AB0D.Asphalt9_h6adky7gbf63m!Asphalt9"
        with tempfile.TemporaryDirectory() as tmp:
            apps_cfg = Path(tmp) / "apps.json"
            apps_cfg.write_text(
                json.dumps(
                    {
                        "asphalt": {"type": "uwp", "uri": uri},
                        "asphalt_str": uri,
                        "unsafe_uwp": {"type": "uwp", "uri": uri + ";calc"},
                    }
                ),
                encoding="utf-8",
            )
            scenes_cfg = Path(tmp) / "scenes.json"
            scenes_cfg.write_text(
                json.dumps({"gaming": {"aliases": ["gaming mode"], "apps": ["asphalt"]}}),
                encoding="utf-8",
            )

            approved = router.load_approved_apps(apps_cfg)
            self.assertTrue(router.is_uwp_app_entry(approved["asphalt"]))
            self.assertTrue(router.is_uwp_app_entry(approved["asphalt_str"]))
            self.assertEqual(
                router.classify_app_launch("asphalt", approved).tier,
                router.ActionTier.TIER_1_AUTO,
            )
            self.assertEqual(
                router.classify_app_launch("asphalt_str", approved).tier,
                router.ActionTier.TIER_1_AUTO,
            )
            self.assertTrue(
                router.classify_app_launch("unsafe_uwp", approved).is_blocked
            )
            # Generic explorer.exe running must NOT skip UWP entries.
            self.assertFalse(
                router.is_app_running(
                    "asphalt",
                    approved["asphalt"],
                    process_names={"explorer.exe"},
                )
            )

            launched_procs: list[list[str]] = []
            logs: list[tuple[str, dict]] = []
            rtr = router.CommandRouter(
                execute_actions=True,
                apps_config_path=apps_cfg,
                scenes_config_path=scenes_cfg,
                # Even if a generic running check returns True, UWP entries must NOT be skipped.
                is_app_running_fn=lambda _k, _e: True,
            )
            with mock.patch.object(router.shutil, "which", return_value=r"C:\Windows\explorer.exe"), \
                 mock.patch.object(
                     router.subprocess,
                     "Popen",
                     side_effect=lambda argv, **_kw: (launched_procs.append(argv), mock.MagicMock())[1],
                 ), \
                 mock.patch.object(
                     router.logger,
                     "log_event",
                     side_effect=lambda ev, **kw: logs.append((ev, kw)),
                 ):
                res = rtr.route("open gaming mode")

            self.assertEqual(res.intent, "scene_launch")
            self.assertTrue(res.metadata["ok"])
            self.assertEqual(res.metadata["skipped"], [])
            self.assertEqual(res.metadata["launched"], ["asphalt"])
            self.assertEqual(launched_procs, [[r"C:\Windows\explorer.exe", uri]])
            self.assertEqual(res.response, "Gaming mode ready.")
            self.assertTrue(any(ev == "scene_executed" and kw.get("ok") is True for ev, kw in logs))

    def test_uwp_launch_failure_is_isolated_and_logged(self) -> None:
        uri = r"shell:AppsFolder\A278AB0D.Asphalt9_h6adky7gbf63m!Asphalt9"
        with tempfile.TemporaryDirectory() as tmp:
            fake_exe = Path(tmp) / "helper.exe"
            fake_exe.write_bytes(b"exe")
            apps_cfg = Path(tmp) / "apps.json"
            apps_cfg.write_text(
                json.dumps(
                    {
                        "asphalt": {"type": "uwp", "uri": uri},
                        "helper": str(fake_exe),
                    }
                ),
                encoding="utf-8",
            )
            scenes_cfg = Path(tmp) / "scenes.json"
            scenes_cfg.write_text(
                json.dumps({"gaming": {"apps": ["asphalt", "helper"]}}),
                encoding="utf-8",
            )
            logs: list[tuple[str, dict]] = []
            rtr = router.CommandRouter(
                execute_actions=True,
                apps_config_path=apps_cfg,
                scenes_config_path=scenes_cfg,
                is_app_running_fn=lambda _k, _e: False,
            )
            with mock.patch.object(router.shutil, "which", return_value=r"C:\Windows\explorer.exe"), \
                 mock.patch.object(
                     router.subprocess,
                     "Popen",
                     side_effect=[OSError("explorer failed"), mock.MagicMock()],
                 ) as popen_mock, \
                 mock.patch.object(
                     router.logger,
                     "log_event",
                     side_effect=lambda ev, **kw: logs.append((ev, kw)),
                 ):
                res = rtr.route("gaming mode")

            self.assertEqual(popen_mock.call_count, 2)
            self.assertTrue(res.metadata["partial_failure"])
            self.assertEqual(res.metadata["launched"], ["helper"])
            self.assertEqual([f["app"] for f in res.metadata["failed"]], ["asphalt"])
            self.assertIn("Asphalt", res.response)
            self.assertTrue(any(ev == "scene_app_failed" and kw.get("ok") is False for ev, kw in logs))


if __name__ == "__main__":
    unittest.main()
