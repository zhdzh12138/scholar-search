import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

import support
from carsi_search.auth import AuthState
from carsi_search.login import observe_login, safe_location


class ObservedPage:
    def __init__(self, url="https://id.elsevier.com/as/synthetic/authorization.ping"):
        self.url = url
        self.main_frame = SimpleNamespace(url=url)
        self.listeners = {}
        self.evaluate = AsyncMock(return_value={"text": "Find your organization"})

    def is_closed(self):
        return False

    def on(self, name, callback):
        self.listeners[name] = callback

    def remove_listener(self, name, callback):
        self.listeners.pop(name)


class LoginTests(unittest.IsolatedAsyncioTestCase):
    def test_locations_redact_query_fragment_path_and_user_info(self):
        self.assertEqual(
            safe_location("https://user:password@id.elsevier.com/as/SECRET/resume/as/authorization.ping?token=TOKEN#SECRET"),
            "https://id.elsevier.com/[redacted]/authorization.ping",
        )
        self.assertEqual(safe_location("https://idp.example.edu/SECRET?SAMLResponse=TOKEN"), "https://idp.example.edu/[redacted]")
        self.assertEqual(safe_location("file:///private"), "other")
        self.assertEqual(safe_location("https://["), "other")

    async def test_repeated_main_frame_navigation_reports_loop(self):
        current = ObservedPage()
        async def evaluate(script):
            for _ in range(4):
                current.listeners["framenavigated"](current.main_frame)
            return {"text": "Find your organization"}
        current.evaluate.side_effect = evaluate
        status, report = await observe_login("sciencedirect", current, seconds=0)
        self.assertEqual(status.state, AuthState.REDIRECT_LOOP)
        self.assertEqual(report["navigation_count"], 4)
        self.assertEqual(current.listeners, {})

    async def test_iframe_refresh_is_not_a_login_loop(self):
        current = ObservedPage()
        async def evaluate(script):
            for _ in range(6):
                current.listeners["framenavigated"](SimpleNamespace(url="https://service.seamlessaccess.org/ps/"))
            return {"text": "Find your organization"}
        current.evaluate.side_effect = evaluate
        status, report = await observe_login("sciencedirect", current, seconds=0)
        self.assertEqual(status.state, AuthState.UNAUTHENTICATED)
        self.assertEqual(report["navigation_count"], 0)

    async def test_completed_sso_takes_precedence_over_prior_redirects(self):
        current = ObservedPage()
        async def evaluate(script):
            for _ in range(4):
                current.listeners["framenavigated"](current.main_frame)
            current.url = "https://www.sciencedirect.com/"
            return {"text": "Institutional access via Test University"}
        current.evaluate.side_effect = evaluate
        status, _ = await observe_login("sciencedirect", current, seconds=0.5)
        self.assertEqual(status.state, AuthState.AUTHENTICATED)

    async def test_different_identity_steps_are_not_collapsed_by_redaction(self):
        current = ObservedPage()
        async def evaluate(script):
            for step in ("select", "authorize", "resume", "callback"):
                current.main_frame.url = f"https://id.elsevier.com/{step}"
                current.listeners["framenavigated"](current.main_frame)
            return {"text": "Find your organization"}
        current.evaluate.side_effect = evaluate
        status, report = await observe_login("sciencedirect", current, seconds=0)
        self.assertEqual(status.state, AuthState.UNAUTHENTICATED)
        self.assertEqual(report["navigation_count"], 4)

    async def test_network_errors_do_not_leak_exception_values(self):
        current = ObservedPage()
        async def evaluate(script):
            current.listeners["requestfailed"](SimpleNamespace(
                url="https://id.elsevier.com/SECRET?token=TOKEN",
                failure="net::ERR_BLOCKED_BY_ORB https://host/?cookie=PRIVATE",
            ))
            return {"text": "Find your organization"}
        current.evaluate.side_effect = evaluate
        _, report = await observe_login("sciencedirect", current, seconds=0)
        self.assertEqual(report["events"][0]["reason"], "net::ERR_BLOCKED_BY_ORB")
        for secret in ("SECRET", "TOKEN", "PRIVATE"):
            self.assertNotIn(secret, str(report))

    async def test_cancellation_removes_all_listeners(self):
        current = ObservedPage()
        current.evaluate.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await observe_login("sciencedirect", current)
        self.assertEqual(current.listeners, {})

    async def test_probe_failure_is_not_authentication(self):
        current = ObservedPage()
        current.evaluate.side_effect = RuntimeError("context destroyed")
        status, _ = await observe_login("sciencedirect", current, seconds=0)
        self.assertEqual(status.state, AuthState.UNKNOWN)


if __name__ == "__main__":
    unittest.main()
