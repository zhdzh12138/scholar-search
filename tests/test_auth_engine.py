import asyncio
import json
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from support import temporary_directory
from carsi_search.auth import (
    AuthState,
    build_cookie_header,
    classify_snapshot,
    login_url,
    probe_auth,
    probe_auth_from_context,
)
from carsi_search.engine import CarsiAuth, _filter_state, _write_state
from carsi_search.errors import ToolError
from carsi_search.registry import database_url, session_domains


def cookie(domain=".cnki.net", **overrides):
    return {
        "name": "test_session", "value": "synthetic-test-value",
        "domain": domain, "path": "/", "expires": -1,
        **overrides,
    }


class AuthTests(unittest.IsolatedAsyncioTestCase):
    def test_empty_pages_are_unknown(self):
        for db in ("cnki", "ieee", "sciencedirect"):
            self.assertEqual(classify_snapshot(db, {"text": ""}).state, AuthState.UNKNOWN)

    def test_challenge_takes_precedence_over_signed_in_text(self):
        status = classify_snapshot("ieee", {"text": "Access provided by University", "challenge": True})
        self.assertEqual(status.state, AuthState.CHALLENGE)

    def test_positive_and_negative_signals(self):
        self.assertEqual(
            classify_snapshot("sciencedirect", {"text": "Sign in\nInstitutional access via Test University"}).state,
            AuthState.AUTHENTICATED,
        )
        self.assertEqual(
            classify_snapshot("ieee", {"text": "Institutional Sign In"}).state,
            AuthState.UNAUTHENTICATED,
        )
        self.assertEqual(
            classify_snapshot("cnki", {"text": "\u9000\u51fa\u767b\u5f55"}).state,
            AuthState.AUTHENTICATED,
        )

    def test_institutional_access_does_not_require_personal_login(self):
        for db in ("cnki", "ieee"):
            status = classify_snapshot(db, {
                "text": "Personal Sign In",
                "institutional": {db: True},
            })
            self.assertEqual(status.state, AuthState.AUTHENTICATED)
            self.assertEqual(status.access, "institutional")

    def test_challenge_and_download_denial_override_institution_header(self):
        for signal, state in (("challenge", AuthState.CHALLENGE), ("notLogged", AuthState.UNAUTHENTICATED)):
            status = classify_snapshot("cnki", {
                "text": "Test University", "institutional": {"cnki": True}, signal: True,
            })
            self.assertEqual(status.state, state)

    def test_school_name_in_article_text_is_not_authentication(self):
        status = classify_snapshot("cnki", {"text": "Test University Library"})
        self.assertEqual(status.state, AuthState.UNKNOWN)

    def test_elsevier_identity_provider_is_a_login_page(self):
        self.assertTrue(login_url("https://id.elsevier.com/as/synthetic/resume/as/authorization.ping"))
        self.assertFalse(login_url("https://id.elsevier.com.evil.invalid/"))

    async def test_elsevier_identity_page_cannot_authenticate_sciencedirect(self):
        page = SimpleNamespace(
            is_closed=lambda: False, url="https://id.elsevier.com/as/synthetic/authorization.ping",
            evaluate=AsyncMock(return_value={"text": "Sign out"}),
        )
        self.assertEqual((await probe_auth("sciencedirect", page)).state, AuthState.UNAUTHENTICATED)

    async def test_evaluate_failure_is_not_authenticated(self):
        page = SimpleNamespace(
            is_closed=lambda: False, url="https://ieeexplore.ieee.org/",
            evaluate=AsyncMock(side_effect=RuntimeError("navigation interrupted")),
        )
        self.assertEqual((await probe_auth("ieee", page)).state, AuthState.UNKNOWN)

    async def test_timeout_does_not_cancel_or_duplicate_pending_browser_command(self):
        release = asyncio.Event()
        canceled = []
        loop = asyncio.get_running_loop()
        original_handler = loop.get_exception_handler()
        exception_handler = Mock()
        loop.set_exception_handler(exception_handler)
        self.addCleanup(loop.set_exception_handler, original_handler)
        async def evaluate(script):
            try:
                await release.wait()
                raise RuntimeError("late navigation failure")
            except asyncio.CancelledError:
                canceled.append(True)
                raise
        page = SimpleNamespace(
            is_closed=lambda: False, url="https://ieeexplore.ieee.org/",
            evaluate=AsyncMock(side_effect=evaluate),
        )
        try:
            for _ in range(2):
                self.assertEqual((await probe_auth("ieee", page, timeout=0.01)).state, AuthState.UNKNOWN)
            page.evaluate.assert_awaited_once()
            self.assertEqual(canceled, [])
        finally:
            release.set()
            await asyncio.sleep(0.01)
        exception_handler.assert_not_called()

    async def test_navigation_cannot_reuse_previous_page_authentication(self):
        page = SimpleNamespace(is_closed=lambda: False, url="https://ieeexplore.ieee.org/")
        async def evaluate(script):
            page.url = "https://ieeexplore.ieee.org/new-session"
            return {"text": "Access provided by Test University"}
        page.evaluate = AsyncMock(side_effect=evaluate)
        self.assertEqual((await probe_auth("ieee", page)).state, AuthState.UNKNOWN)

    async def test_closed_page_is_disconnected(self):
        page = SimpleNamespace(is_closed=lambda: True, evaluate=AsyncMock())
        self.assertEqual((await probe_auth("ieee", page)).state, AuthState.DISCONNECTED)
        page.evaluate.assert_not_awaited()

    async def test_foreign_page_cannot_authenticate(self):
        page = SimpleNamespace(
            is_closed=lambda: False, url="https://example.invalid/?next=ieeexplore.ieee.org",
            evaluate=AsyncMock(return_value={"text": "Sign out"}),
        )
        self.assertEqual((await probe_auth("ieee", page)).state, AuthState.UNKNOWN)

    def test_exact_domain_boundaries(self):
        for url in (
            "https://cnki.net.evil.invalid/", "https://evil.invalid/?host=cnki.net",
            "https://cnki.net@evil.invalid/", "http://kns.cnki.net/", "file:///cnki.net",
            "https://kns.cnki.net:1234/",
        ):
            self.assertFalse(database_url("cnki", url), url)
        self.assertTrue(database_url("cnki", "https://kns.cnki.net/kns8s/search"))

    def test_article_titles_containing_cas_are_not_login_urls(self):
        self.assertFalse(login_url("https://ieeexplore.ieee.org/document/cascaded-system"))
        self.assertTrue(login_url("https://idp.example.edu/cas/login"))
        self.assertTrue(login_url("https://ieeexplore.ieee.org/servlet/wayf.jsp"))

    def test_tool_error_never_has_empty_message(self):
        err = ToolError("SOME_CODE", "")
        self.assertEqual(err.code, "SOME_CODE")
        self.assertTrue(str(err).strip())

    def test_build_cookie_header_filters_domain_path_and_expiry(self):
        cookies = [
            cookie(".ieee.org", name="good", value="1"),
            cookie("ieeexplore.ieee.org", name="host_match", value="2"),
            cookie("other.ieee.org", name="wrong_host", value="3"),
            cookie(".ieee.org", name="expired", value="4", expires=time.time() - 5),
            cookie(".ieee.org", name="wrong_path", value="5", path="/admin"),
        ]
        header = build_cookie_header(cookies, "ieeexplore.ieee.org", "/stampPDF/getPDF.jsp")
        self.assertIn("good=1", header)
        self.assertIn("host_match=2", header)
        self.assertNotIn("wrong_host", header)
        self.assertNotIn("expired", header)
        self.assertNotIn("wrong_path", header)

    async def test_probe_auth_from_context_ieee_states(self):
        ctx = SimpleNamespace(cookies=AsyncMock(return_value=[
            cookie(".ieeexplore.ieee.org", name="ERIGHTS", value="active-token"),
        ]))
        with patch("carsi_search.auth._probe_ieee_userinfo_http", return_value={"institute": True}):
            status = await probe_auth_from_context("ieee", ctx)
        self.assertEqual(status.state, AuthState.AUTHENTICATED)
        self.assertEqual(status.access, "institutional")

        with patch("carsi_search.auth._probe_ieee_userinfo_http", return_value={"institute": False, "member": False}):
            expired = await probe_auth_from_context("ieee", ctx)
        self.assertEqual(expired.state, AuthState.EXPIRED)

        empty_ctx = SimpleNamespace(cookies=AsyncMock(return_value=[]))
        unauth = await probe_auth_from_context("ieee", empty_ctx)
        self.assertEqual(unauth.state, AuthState.UNAUTHENTICATED)

    async def test_probe_auth_from_context_cnki_and_sciencedirect(self):
        cnki_ctx = SimpleNamespace(cookies=AsyncMock(return_value=[
            cookie(".cnki.net", name="Ecp_LoginStuts", value="ok"),
        ]))
        cnki_status = await probe_auth_from_context("cnki", cnki_ctx, probe_network=False)
        self.assertEqual(cnki_status.state, AuthState.AUTHENTICATED)
        self.assertEqual(cnki_status.access, "institutional")

        sd_expired = SimpleNamespace(cookies=AsyncMock(return_value=[
            cookie(".sciencedirect.com", name="SD_REMOTEACCESS", value="old", expires=time.time() - 10),
        ]))
        sd_status = await probe_auth_from_context("sciencedirect", sd_expired, probe_network=False)
        self.assertEqual(sd_status.state, AuthState.EXPIRED)


class EngineTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = temporary_directory(self)
        self.auth = CarsiAuth()
        self.auth.STATE_FILE = self.directory / "state.json"
        self.context = SimpleNamespace(
            cookies=AsyncMock(return_value=[]),
            storage_state=AsyncMock(return_value={"cookies": [], "origins": []}),
            add_cookies=AsyncMock(), clear_cookies=AsyncMock(), pages=[],
        )
        self.cdp = SimpleNamespace(send=AsyncMock(), detach=AsyncMock())
        self.context.new_page = AsyncMock(return_value=SimpleNamespace(close=AsyncMock()))
        self.context.new_cdp_session = AsyncMock(return_value=self.cdp)
        self.browser = SimpleNamespace(
            is_connected=Mock(return_value=True), contexts=[self.context],
            new_browser_cdp_session=AsyncMock(return_value=self.cdp), close=AsyncMock(),
        )
        self.auth.context = self.context
        self.auth.browser = self.browser

    async def test_start_does_not_restore_or_read_old_snapshot(self):
        self.auth.STATE_FILE.write_text("malformed old snapshot", encoding="utf-8")
        runtime = SimpleNamespace(
            chromium=SimpleNamespace(connect_over_cdp=AsyncMock(return_value=self.browser)),
            stop=AsyncMock(),
        )
        with patch("carsi_search.engine._is_cdp_available", return_value=True), patch(
            "carsi_search.engine.async_playwright",
            return_value=SimpleNamespace(start=AsyncMock(return_value=runtime)),
        ):
            await self.auth.start()
        self.context.add_cookies.assert_not_awaited()
        self.assertEqual(self.auth.STATE_FILE.read_text(encoding="utf-8"), "malformed old snapshot")

    async def test_read_only_connection_never_launches_browser(self):
        with patch("carsi_search.engine._is_cdp_available", return_value=False), patch.object(
            self.auth, "_launch_browser", AsyncMock(),
        ) as launch:
            with self.assertRaises(ToolError) as raised:
                await self.auth.start(launch_if_missing=False)
        self.assertEqual(raised.exception.code, "DISCONNECTED")
        launch.assert_not_awaited()

    async def test_health_checks_transport_not_page_cache(self):
        self.browser.is_connected.return_value = False
        self.assertFalse(await self.auth.healthy())
        self.context.cookies.assert_not_awaited()
        self.browser.is_connected.return_value = True
        self.context.cookies.side_effect = RuntimeError("connection lost")
        self.assertFalse(await self.auth.healthy())

    async def test_stop_does_not_close_browser_or_terminate_process(self):
        runtime = SimpleNamespace(stop=AsyncMock())
        process = SimpleNamespace(terminate=Mock())
        self.auth._playwright = runtime
        self.auth._browser_process = process
        await self.auth.stop()
        runtime.stop.assert_awaited_once()
        process.terminate.assert_not_called()
        self.browser.close.assert_not_awaited()

    async def test_save_filters_expired_and_unrelated_storage(self):
        self.context.storage_state.return_value = {
            "cookies": [
                cookie(), cookie(expires=time.time() - 100, name="expired"),
                cookie(".unrelated.invalid"), cookie(".cnki.net.evil.invalid"),
                cookie(name="partitioned", partitionKey="https://kns.cnki.net"),
            ],
            "origins": [
                {"origin": "https://kns.cnki.net", "localStorage": [{"name": "x", "value": "y"}]},
                {"origin": "https://unrelated.invalid", "localStorage": [{"name": "secret", "value": "z"}]},
            ],
        }
        self.assertTrue(await self.auth.save_state())
        saved = json.loads(self.auth.STATE_FILE.read_text(encoding="utf-8"))
        self.assertEqual([c["name"] for c in saved["cookies"]], ["test_session", "partitioned"])
        self.assertEqual(len(saved["origins"]), 1)
        self.assertEqual(saved["cookies"][1]["partitionKey"], "https://kns.cnki.net")

    def test_atomic_failure_preserves_previous_snapshot(self):
        self.auth.STATE_FILE.write_text("previous", encoding="utf-8")
        with patch("carsi_search.engine.os.replace", side_effect=OSError("disk failure")):
            with self.assertRaises(OSError):
                _write_state(self.auth.STATE_FILE, {"cookies": []})
        self.assertEqual(self.auth.STATE_FILE.read_text(encoding="utf-8"), "previous")
        self.assertEqual(list(self.directory.glob("*.tmp")), [])

    async def test_restore_refuses_to_overwrite_current_cookies(self):
        self.context.storage_state.return_value = {"cookies": [cookie(value="new")], "origins": []}
        with self.assertRaises(ToolError) as raised:
            await self.auth.restore_state("cnki")
        self.assertEqual(raised.exception.code, "SESSION_EXISTS")
        self.context.add_cookies.assert_not_awaited()

    async def test_restore_refuses_existing_local_storage(self):
        self.context.storage_state.return_value = {
            "cookies": [], "origins": [
                {"origin": "https://kns.cnki.net", "localStorage": [{"name": "session", "value": "current"}]},
            ],
        }
        with self.assertRaises(ToolError) as raised:
            await self.auth.restore_state("cnki")
        self.assertEqual(raised.exception.code, "SESSION_EXISTS")

    async def test_restore_refuses_existing_indexeddb(self):
        self.context.storage_state.return_value = {
            "cookies": [], "origins": [{
                "origin": "https://kns.cnki.net", "localStorage": [],
                "indexedDB": [{"name": "current-auth-store", "version": 1, "stores": []}],
            }],
        }
        with self.assertRaises(ToolError) as raised:
            await self.auth.restore_state("cnki")
        self.assertEqual(raised.exception.code, "SESSION_EXISTS")
        self.context.add_cookies.assert_not_awaited()

    async def test_explicit_restore_filters_scope_and_expiry(self):
        _write_state(self.auth.STATE_FILE, {
            "cookies": [cookie(), cookie(".ieee.org"), cookie(name="expired", expires=time.time() - 1)],
            "origins": [],
        })
        self.assertEqual(await self.auth.restore_state("cnki"), 1)
        self.context.add_cookies.assert_awaited_once_with([cookie()])

    async def test_corrupt_snapshot_is_reported_without_values(self):
        self.auth.STATE_FILE.write_text("not-json-private-data", encoding="utf-8")
        with self.assertRaises(ToolError) as raised:
            await self.auth.restore_state("cnki")
        self.assertEqual(raised.exception.code, "SNAPSHOT_UNAVAILABLE")
        self.assertNotIn("private-data", str(raised.exception))

    async def test_clear_is_scoped_to_selected_publisher(self):
        original = {
            "cookies": [cookie(), cookie(".ieee.org")],
            "origins": [{"origin": "https://kns.cnki.net", "localStorage": []}],
        }
        self.context.storage_state.return_value = original
        _write_state(self.auth.STATE_FILE, original)
        await self.auth.clear_state("cnki")
        self.context.clear_cookies.assert_awaited_once_with(
            name="test_session", domain=".cnki.net", path="/",
        )
        saved = json.loads(self.auth.STATE_FILE.read_text(encoding="utf-8"))
        self.assertEqual([c["domain"] for c in saved["cookies"]], [".ieee.org"])
        self.cdp.detach.assert_awaited_once()

    def test_malformed_cookies_are_ignored(self):
        filtered = _filter_state({"cookies": [None, {}, cookie(expires="bad"), cookie()]}, session_domains("cnki"))
        self.assertEqual(filtered["cookies"], [cookie()])

    async def test_wrong_snapshot_shape_is_reported(self):
        self.auth.STATE_FILE.write_text('{"cookies": [], "origins": null}', encoding="utf-8")
        with self.assertRaises(ToolError) as raised:
            await self.auth.restore_state("cnki")
        self.assertEqual(raised.exception.code, "SNAPSHOT_UNAVAILABLE")

    def test_origin_with_credentials_or_path_is_not_restored(self):
        filtered = _filter_state({
            "origins": [
                {"origin": "https://user:password@kns.cnki.net", "localStorage": []},
                {"origin": "https://kns.cnki.net/path", "localStorage": []},
                {"origin": None, "localStorage": []},
            ],
        }, session_domains("cnki"))
        self.assertEqual(filtered["origins"], [])


if __name__ == "__main__":
    unittest.main()
