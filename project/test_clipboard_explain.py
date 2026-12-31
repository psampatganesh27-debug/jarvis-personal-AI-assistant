from __future__ import annotations

import unittest
from unittest import mock

import router
import tray


class TestClipboardExplain(unittest.TestCase):
    def _route_explain(self, text: str, clip_result: tuple[bool, str]) -> tuple[router.RouteResult, list[tuple[str, dict]]]:
        logs: list[tuple[str, dict]] = []
        rtr = router.CommandRouter(execute_actions=True)
        with mock.patch.object(router, "read_clipboard", return_value=clip_result) as rc, \
             mock.patch.object(router, "write_clipboard") as wc, \
             mock.patch.object(router.logger, "log_event", side_effect=lambda ev, **kw: logs.append((ev, kw))):
            res = rtr.route(text)
        rc.assert_called_once()
        wc.assert_not_called()
        return res, logs

    def test_empty_non_text_and_whitespace_skip_gemini(self) -> None:
        for phrase in ("explain this to me", "explain my clipboard"):
            for clip_val in ("", "   \n\t  "):
                res, _logs = self._route_explain(phrase, (True, clip_val))
                self.assertEqual(res.route, "local")
                self.assertEqual(res.intent, "clipboard_explain_empty")
                self.assertEqual(res.response, "Your clipboard doesn't have any text right now.")

    def test_secret_detection_blocks_gemini_and_logs_warning(self) -> None:
        secrets = (
            "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA\n-----END RSA PRIVATE KEY-----",
            "Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.abcdefghijkl.mnopqrstuvwx",
            "GEMINI_API_KEY=AIzaSyDummyKeyValue1234567890abcdef",
            "sk-1234567890abcdef1234567890",
            "postgres://admin:supersecret@db.internal:5432/prod",
        )
        for sample in secrets:
            res, logs = self._route_explain("explain my clipboard", (True, sample))
            self.assertEqual(res.route, "local")
            self.assertEqual(res.intent, "clipboard_explain_blocked")
            self.assertTrue(res.metadata.get("blocked_secret"))
            self.assertTrue(
                any(ev == "clipboard_explain_blocked_secret" and kw.get("ok") is False for ev, kw in logs),
                logs,
            )
            # Ensure raw secret content is never written into the log detail.
            for _ev, kw in logs:
                self.assertNotIn("supersecret", kw.get("detail", ""))
                self.assertNotIn("MIIEowIBAAKCAQEA", kw.get("detail", ""))
                self.assertNotIn("AIzaSyDummyKeyValue", kw.get("detail", ""))

    def test_truncation_applies_word_and_char_caps(self) -> None:
        long_text = " ".join(f"word{i}" for i in range(400))
        res, _logs = self._route_explain("explain this to me", (True, long_text))
        self.assertEqual(res.route, "cloud_gemini")
        self.assertEqual(res.intent, "clipboard_explain")
        self.assertTrue(res.metadata["truncated"])
        self.assertLessEqual(res.metadata["sent_chars"], router.CLIPBOARD_EXPLAIN_MAX_CHARS)
        self.assertIn("truncated for length", res.metadata["prompt"])
        self.assertIn("word0", res.metadata["prompt"])
        self.assertNotIn("word399", res.metadata["prompt"])

        # Char cap check (single very long token)
        long_chars = "a" * (router.CLIPBOARD_EXPLAIN_MAX_CHARS + 500)
        capped, was_trunc = router.truncate_clipboard_text(long_chars)
        self.assertTrue(was_trunc)
        self.assertEqual(len(capped), router.CLIPBOARD_EXPLAIN_MAX_CHARS)

    def test_normal_text_routes_to_gemini_with_spoken_prompt(self) -> None:
        sample = "HTTP 429 means Too Many Requests: the client sent too many requests in a given amount of time."
        res, _logs = self._route_explain("explain my clipboard", (True, sample))
        self.assertEqual(res.route, "cloud_gemini")
        self.assertEqual(res.intent, "clipboard_explain")
        self.assertFalse(res.metadata["truncated"])
        self.assertIn(sample, res.metadata["prompt"])
        self.assertIn("read aloud", res.metadata["prompt"].lower())

    def test_tray_sends_clipboard_prompt_to_gemini_and_speaks_empty_via_local(self) -> None:
        ctrl = tray.JarvisTrayController()

        # Empty clipboard -> spoken via Piper local path, Gemini NOT called
        with mock.patch.object(router, "read_clipboard", return_value=(True, "")), \
             mock.patch.object(ctrl, "_ask_gemini") as mg, \
             mock.patch.object(ctrl, "speak_text") as ms:
            reply = ctrl.handle_command("explain my clipboard", speak_reply=True, from_voice=True)
            self.assertEqual(reply, "Your clipboard doesn't have any text right now.")
            mg.assert_not_called()
            ms.assert_called_once_with("Your clipboard doesn't have any text right now.", local=True)

        # Normal clipboard -> Gemini receives prompt built from clipboard text
        with mock.patch.object(router, "read_clipboard", return_value=(True, "DNS maps names to IP addresses.")), \
             mock.patch.object(ctrl, "_ask_gemini", return_value="DNS translates website names into numeric IP addresses.") as mg, \
             mock.patch.object(ctrl, "speak_text") as ms:
            reply = ctrl.handle_command("explain this to me", speak_reply=True, from_voice=True)
            self.assertEqual(reply, "DNS translates website names into numeric IP addresses.")
            mg.assert_called_once()
            self.assertIn("DNS maps names to IP addresses.", mg.call_args.args[0])
            ms.assert_called_once_with(reply, local=False)

    def test_existing_routes_unaffected(self) -> None:
        rtr = router.CommandRouter(execute_actions=False)
        with mock.patch.object(router, "read_clipboard") as rc:
            for phrase in ("open chrome", "play music", "search google for explain this", "explain how DNS works"):
                res = rtr.route(phrase)
                self.assertNotEqual(res.intent, "clipboard_explain", phrase)
                rc.assert_not_called()


if __name__ == "__main__":
    unittest.main()
