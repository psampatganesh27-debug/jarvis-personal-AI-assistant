from __future__ import annotations

import unittest
from unittest import mock

import router


class TestMediaPlayPause(unittest.TestCase):
    def _route_with_mocks(self, text: str) -> tuple[router.RouteResult, mock.MagicMock, list[tuple[str, dict]]]:
        logs: list[tuple[str, dict]] = []
        rtr = router.CommandRouter(execute_actions=True)
        with mock.patch.object(
            router, "media_key", return_value=(True, "Toggled media play/pause.")
        ) as mk, mock.patch.object(
            router.logger, "log_event", side_effect=lambda ev, **kw: logs.append((ev, kw))
        ):
            res = rtr.route(text)
        return res, mk, logs

    def test_music_stop(self) -> None:
        for phrase in ("stop music", "pause music", "stop the music"):
            res, mk, logs = self._route_with_mocks(phrase)
            self.assertEqual(res.intent, "media_play_pause")
            self.assertEqual(res.response, "Music stopped.")
            self.assertEqual(res.metadata["subject"], "music")
            self.assertEqual(res.metadata["action"], "stop")
            mk.assert_called_once_with("play_pause")
            self.assertTrue(
                any(
                    ev == "media_play_pause"
                    and "toggled media player play/pause" in kw.get("detail", "")
                    and "subject='music'" in kw.get("detail", "")
                    and "action='stop'" in kw.get("detail", "")
                    for ev, kw in logs
                ),
                logs,
            )

    def test_music_play(self) -> None:
        for phrase in ("play music", "play the music"):
            res, mk, logs = self._route_with_mocks(phrase)
            self.assertEqual(res.intent, "media_play_pause")
            self.assertEqual(res.response, "Playing music.")
            self.assertEqual(res.metadata["subject"], "music")
            self.assertEqual(res.metadata["action"], "play")
            mk.assert_called_once_with("play_pause")
            self.assertTrue(
                any(
                    ev == "media_play_pause"
                    and "toggled media player play/pause" in kw.get("detail", "")
                    and "subject='music'" in kw.get("detail", "")
                    and "action='play'" in kw.get("detail", "")
                    for ev, kw in logs
                )
            )

    def test_video_stop(self) -> None:
        for phrase in ("stop video", "pause video", "pause the video"):
            res, mk, logs = self._route_with_mocks(phrase)
            self.assertEqual(res.intent, "media_play_pause")
            self.assertEqual(res.response, "Video stopped.")
            self.assertEqual(res.metadata["subject"], "video")
            self.assertEqual(res.metadata["action"], "stop")
            mk.assert_called_once_with("play_pause")
            self.assertTrue(
                any(
                    ev == "media_play_pause"
                    and "toggled media player play/pause" in kw.get("detail", "")
                    and "subject='video'" in kw.get("detail", "")
                    and "action='stop'" in kw.get("detail", "")
                    for ev, kw in logs
                )
            )

    def test_video_play(self) -> None:
        for phrase in ("play video", "play the video"):
            res, mk, logs = self._route_with_mocks(phrase)
            self.assertEqual(res.intent, "media_play_pause")
            self.assertEqual(res.response, "Playing video.")
            self.assertEqual(res.metadata["subject"], "video")
            self.assertEqual(res.metadata["action"], "play")
            mk.assert_called_once_with("play_pause")
            self.assertTrue(
                any(
                    ev == "media_play_pause"
                    and "toggled media player play/pause" in kw.get("detail", "")
                    and "subject='video'" in kw.get("detail", "")
                    and "action='play'" in kw.get("detail", "")
                    for ev, kw in logs
                )
            )

    def test_generic_toggle_fallback(self) -> None:
        for phrase in ("play/pause", "play pause", "toggle playback", "pause", "play", "resume music"):
            res, mk, logs = self._route_with_mocks(phrase)
            self.assertEqual(res.intent, "media_play_pause", phrase)
            self.assertEqual(res.response, "Playback toggled.", phrase)
            self.assertNotIn("toggled media player", res.response.lower())
            self.assertNotIn("play/pause", res.response.lower())
            mk.assert_called_once_with("play_pause")
            self.assertTrue(
                any(
                    ev == "media_play_pause"
                    and "toggled media player play/pause" in kw.get("detail", "")
                    for ev, kw in logs
                ),
                logs,
            )

    def test_non_media_commands_not_hijacked(self) -> None:
        rtr = router.CommandRouter(execute_actions=False)
        with mock.patch.object(router, "media_key") as mk:
            for phrase in ("open music mode", "open video editor", "launch spotify"):
                res = rtr.route(phrase)
                self.assertNotEqual(res.intent, "media_play_pause", phrase)
                mk.assert_not_called()


if __name__ == "__main__":
    unittest.main()
