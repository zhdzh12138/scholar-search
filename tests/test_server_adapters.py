import asyncio
import base64
import os
import unittest
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import parse_qs, urlsplit

import support
import server
from carsi_search.databases.cnki import (
    CnkiAdapter,
    build_cnki_bibtex,
    build_cnki_expert_query,
    build_cnki_gbt7714,
    parse_cnki_pub_info,
)
from carsi_search.databases.ieee import (
    IeeeAdapter,
    build_ieee_bibtex,
    ieee_api_detail,
    ieee_api_search,
    ieee_official_detail,
    ieee_official_search,
    normalize_ieee_url,
)
from carsi_search.databases.sciencedirect import ScienceDirectAdapter
from carsi_search.errors import ToolError
from carsi_search.auth import AuthState, AuthStatus
from carsi_search.login import observe_login
from playwright.async_api import Error as PwError


def page(url="https://ieeexplore.ieee.org/", text=""):
    return SimpleNamespace(
        url=url, is_closed=Mock(return_value=False),
        evaluate=AsyncMock(return_value={"text": text}), goto=AsyncMock(),
        on=Mock(), remove_listener=Mock(),
    )


class ServerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for name, value in (
            ("_auth", None), ("_pages", {}), ("_operation_lock", asyncio.Lock()),
            ("_connection_lock", asyncio.Lock()),
            ("observe_login", partial(observe_login, seconds=0)),
        ):
            patcher = patch.object(server, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_empty_login_never_saves_credentials(self):
        with patch.object(server, "_get_page", AsyncMock(return_value=page())), patch.object(
            server, "_save_cookies", AsyncMock(),
        ) as save:
            result = await server.call_tool("ieee_login", {})
        self.assertTrue(result.isError)
        self.assertEqual(result.structuredContent["code"], "AUTH_UNKNOWN")
        save.assert_not_awaited()

    async def test_login_evaluation_error_never_becomes_success(self):
        broken = page()
        broken.evaluate.side_effect = RuntimeError("context destroyed")
        with patch.object(server, "_get_page", AsyncMock(return_value=broken)):
            result = await server.call_tool("ieee_login", {})
        self.assertTrue(result.isError)
        self.assertEqual(result.structuredContent["code"], "AUTH_UNKNOWN")

    async def test_challenge_has_machine_readable_action(self):
        with patch.object(server, "_get_page", AsyncMock(return_value=page(text="Just a moment"))):
            result = await server.call_tool("ieee_login", {})
        self.assertTrue(result.isError)
        self.assertEqual(result.structuredContent["code"], "CHALLENGE_REQUIRED")
        self.assertEqual(result.structuredContent["action"], "complete_browser_verification")

    async def test_status_probes_instead_of_trusting_page_presence(self):
        server._pages["ieee"] = page()
        server._auth = SimpleNamespace(healthy=AsyncMock(return_value=True), context=SimpleNamespace(pages=[]))
        result = await server.call_tool("status", {})
        self.assertFalse(result.isError)
        self.assertEqual(result.structuredContent["databases"]["ieee"]["state"], "unknown")

    async def test_status_does_not_launch_browser(self):
        with patch.object(server, "CarsiAuth") as factory:
            result = await server.call_tool("status", {})
        self.assertFalse(result.structuredContent["connected"])
        factory.assert_not_called()

    async def test_logout_only_disconnects(self):
        auth = SimpleNamespace(save_state=AsyncMock(return_value=True), stop=AsyncMock(), clear_state=AsyncMock())
        server._auth = auth
        result = await server.call_tool("logout", {})
        self.assertFalse(result.isError)
        auth.stop.assert_awaited_once()
        auth.clear_state.assert_not_awaited()
        self.assertIsNone(server._auth)

    async def test_mutating_session_tools_require_confirmation(self):
        for name in ("clear_session", "restore_session"):
            result = await server.call_tool(name, {"database": "cnki", "confirm": False})
            self.assertTrue(result.isError)
            self.assertEqual(result.structuredContent["code"], "CONFIRMATION_REQUIRED")

    async def test_shared_browser_operations_are_serialized(self):
        active = 0
        peak = 0
        async def dispatch(name, args):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.02)
            active -= 1
            return []
        with patch.object(server, "_dispatch", side_effect=dispatch):
            await asyncio.gather(server.call_tool("status", {}), server.call_tool("disconnect", {}))
        self.assertEqual(peak, 1)

    async def test_reconnect_replaces_dead_connection_without_clear(self):
        old = SimpleNamespace(healthy=AsyncMock(return_value=False), stop=AsyncMock(), clear_state=AsyncMock())
        new = SimpleNamespace(start=AsyncMock(), healthy=AsyncMock(return_value=True))
        server._auth = old
        server._pages["cnki"] = page()
        with patch.object(server, "CarsiAuth", return_value=new):
            self.assertIsNone(await server._ensure_connection())
        old.stop.assert_awaited_once()
        old.clear_state.assert_not_awaited()
        self.assertEqual(server._pages, {})
        self.assertIs(server._auth, new)

    async def test_closed_cached_page_is_replaced(self):
        closed = page()
        closed.is_closed.return_value = True
        replacement = page()
        server._pages["ieee"] = closed
        server._auth = SimpleNamespace(context=SimpleNamespace(pages=[], new_page=AsyncMock(return_value=replacement)))
        with patch.object(server, "_ensure_connection", AsyncMock(return_value=None)):
            actual, error = await server._ensure_page("ieee")
        self.assertIs(actual, replacement)
        self.assertIsNone(error)

    async def test_errors_do_not_expose_browser_exception_text(self):
        with patch.object(server, "_dispatch", AsyncMock(side_effect=RuntimeError("https://host/?token=SECRET"))):
            result = await server.call_tool("status", {})
        self.assertTrue(result.isError)
        self.assertNotIn("SECRET", result.content[0].text)

    async def test_invalid_arguments_fail_before_browser_connection(self):
        cases = [
            ("ieee_search", {"query": "x", "page": 0}),
            ("ieee_search", {"query": " "}),
            ("cnki_detail", {"url": "https://cnki.net.evil.invalid/"}),
            ("cnki_search", {"query": "x", "year_start": "2025", "year_end": "2020"}),
        ]
        with patch.object(server, "_ensure_connection", AsyncMock()) as connect:
            for tool, args in cases:
                result = await server.call_tool(tool, args)
                self.assertTrue(result.isError, (tool, args))
        connect.assert_not_awaited()

    async def test_public_search_does_not_require_login(self):
        adapter = SimpleNamespace(search=AsyncMock(return_value={"success": True, "papers": []}))
        with patch.object(server, "_ieee_api_search", AsyncMock(return_value={"success": False, "error": "offline"})), patch.object(
            server, "_get_page", AsyncMock(return_value=page()),
        ), patch.object(
            server, "get_adapter", AsyncMock(return_value=adapter),
        ), patch.object(server, "_save_cookies", AsyncMock()):
            result = await server.call_tool("ieee_search", {"query": "example", "page": 2})
        self.assertFalse(result.isError)
        self.assertEqual(result.structuredContent["papers"], [])
        self.assertEqual(result.structuredContent["page"], 2)
        adapter.search.assert_awaited_once_with("example", page=2)

    async def test_search_data_is_available_without_text_content(self):
        paper = {"title": "Synthetic paper", "url": "https://ieeexplore.ieee.org/document/123"}
        adapter = SimpleNamespace(search=AsyncMock(return_value={
            "success": True, "papers": [paper], "total": "31", "page": 2,
        }))
        for db in ("ieee", "sciencedirect", "cnki"):
            with self.subTest(database=db), patch.object(
                server, "_get_page", AsyncMock(return_value=page()),
            ), patch.object(server, "get_adapter", AsyncMock(return_value=adapter)), patch.object(
                server, "CnkiAdapter", return_value=adapter,
            ), patch.object(
                server, "_ieee_api_search", AsyncMock(return_value={
                    "success": True, "papers": [paper], "total": "31", "page": 2,
                }),
            ), patch.object(server, "_save_cookies", AsyncMock()):
                result = await server.call_tool(f"{db}_search", {"query": "synthetic", "page": 2})
            self.assertEqual(result.structuredContent["papers"], [paper])
            self.assertEqual(result.structuredContent["total"], "31")
            self.assertEqual(result.structuredContent["page"], 2)
            self.assertIn(paper["title"], result.content[0].text)

    async def test_details_are_available_without_text_content(self):
        paper = {"title": "Synthetic paper", "authors": ["Test Author"], "doi": "10.0/test"}
        adapter = SimpleNamespace(detail=AsyncMock(return_value={"success": True, **paper}))
        for db, url in (
            ("ieee", "https://ieeexplore.ieee.org/document/123"),
            ("sciencedirect", "https://www.sciencedirect.com/science/article/pii/TEST"),
            ("cnki", "https://kns.cnki.net/kcms2/article/abstract?filename=TEST"),
        ):
            with self.subTest(database=db), patch.object(
                server, "_get_page", AsyncMock(return_value=page()),
            ), patch.object(server, "get_adapter", AsyncMock(return_value=adapter)), patch.object(
                server, "CnkiAdapter", return_value=adapter,
            ), patch.object(
                server, "_ieee_api_detail", AsyncMock(return_value={"success": True, **paper}),
            ), patch.object(server, "_save_cookies", AsyncMock()):
                result = await server.call_tool(f"{db}_detail", {"url": url})
            self.assertEqual(result.structuredContent["paper"], paper)
            self.assertEqual(result.structuredContent["url"], url)
            self.assertIn(paper["title"], result.content[0].text)

    async def test_download_paths_are_available_without_text_content(self):
        directory = support.temporary_directory(self)
        target = directory / "synthetic.pdf"
        pdf_bytes = b"%PDF-1.4\nsynthetic fixture\n%%EOF"
        target.write_bytes(pdf_bytes)
        current = page()
        current.evaluate.return_value = base64.b64encode(pdf_bytes).decode()
        button = SimpleNamespace(count=AsyncMock(return_value=1), click=AsyncMock())
        current.locator = lambda selector: (
            SimpleNamespace(count=AsyncMock(return_value=0)) if "notlogged" in selector
            else SimpleNamespace(first=button)
        )
        adapter = SimpleNamespace(detail=AsyncMock(return_value={"success": True, "title": "Synthetic"}))
        for db, url in (
            ("ieee", "https://ieeexplore.ieee.org/document/123"),
            ("sciencedirect", "https://www.sciencedirect.com/science/article/pii/TEST"),
            ("cnki", "https://kns.cnki.net/kcms2/article/abstract?filename=TEST"),
        ):
            with self.subTest(database=db), patch.object(
                server, "_get_page", AsyncMock(return_value=current),
            ), patch.object(
                server, "_resolve_pdf_url", AsyncMock(return_value=(url, "Synthetic", None)),
            ), patch.object(
                server, "_ieee_api_detail", AsyncMock(return_value={"success": True, "title": "Synthetic"}),
            ), patch.object(
                server, "_download_ieee_pdf", AsyncMock(return_value=pdf_bytes),
            ), patch.object(server, "CnkiAdapter", return_value=adapter), patch.object(
                server, "probe_auth", AsyncMock(return_value=AuthStatus(AuthState.AUTHENTICATED, "Fixture")),
            ), patch.object(server, "download_via_cdp", AsyncMock(return_value=target)), patch.object(
                server, "_save_pdf", return_value=target,
            ), patch.object(server, "_save_cookies", AsyncMock()):
                result = await server.call_tool(f"{db}_download", {"url": url})
            self.assertFalse(result.isError)
            self.assertEqual(result.structuredContent["path"], str(target.resolve()))
            self.assertEqual(result.structuredContent["bytes"], target.stat().st_size)
            self.assertEqual(result.structuredContent["format"], "pdf")

    async def test_text_only_actions_keep_their_message_in_structured_result(self):
        result = await server.call_tool("disconnect", {})
        self.assertFalse(result.isError)
        self.assertEqual(result.structuredContent["message"], result.content[0].text)

    async def test_extracted_pdf_url_must_match_publisher(self):
        adapter = SimpleNamespace(detail=AsyncMock(return_value={
            "success": True, "title": "test", "pdfUrl": "https://evil.invalid/file.pdf",
        }))
        with patch.object(server, "get_adapter", AsyncMock(return_value=adapter)):
            with self.assertRaises(ToolError) as raised:
                await server._resolve_pdf_url("ieee", page(), "https://ieeexplore.ieee.org/document/1", "")
        self.assertEqual(raised.exception.code, "INVALID_URL")

    def test_ieee_url_parses_only_article_number(self):
        actual = server._ieee_pdf_url("https://ieeexplore.ieee.org/stamp/stamp.jsp?arnumber=123&tag=other")
        self.assertEqual(actual, "https://ieeexplore.ieee.org/stampPDF/getPDF.jsp?tp=&arnumber=123")

    async def test_tool_schema_preserves_existing_names(self):
        names = {tool.name for tool in await server.list_tools()}
        expected = {f"{db}_{op}" for db in ("ieee", "sciencedirect", "cnki") for op in ("login", "search", "detail", "download")}
        self.assertTrue(expected | {"status", "logout", "disconnect", "clear_session", "restore_session"} <= names)
        self.assertIn("diagnose_login", names)

    async def test_login_reuses_institutional_header_and_returns_evidence(self):
        current = page("https://kns.cnki.net/kns8s/search", "Personal Sign In")
        current.evaluate.return_value["institutional"] = {"cnki": True}
        with patch.object(server, "_get_page", AsyncMock(return_value=current)), patch.object(
            server, "_save_cookies", AsyncMock(return_value=True),
        ):
            result = await server.call_tool("cnki_login", {})
        self.assertEqual(result.structuredContent["access"], "institutional")
        self.assertTrue(result.structuredContent["authenticated"])
        current.goto.assert_not_awaited()

    async def test_login_does_not_restart_existing_elsevier_flow(self):
        current = page("https://id.elsevier.com/as/synthetic/authorization.ping", "Find your organization")
        with patch.object(server, "_get_page", AsyncMock(return_value=current)):
            result = await server.call_tool("sciencedirect_login", {})
        self.assertEqual(result.structuredContent["code"], "AUTH_REQUIRED")
        current.goto.assert_not_awaited()

    async def test_explicit_restart_navigates_once_without_clearing(self):
        current = page("https://id.elsevier.com/as/synthetic/authorization.ping", "Find your organization")
        with patch.object(server, "_get_page", AsyncMock(return_value=current)), patch.object(
            server, "_save_cookies", AsyncMock(),
        ) as save:
            await server.call_tool("sciencedirect_login", {"restart": True})
        current.goto.assert_awaited_once_with(
            "https://www.sciencedirect.com/", wait_until="domcontentloaded", timeout=30000,
        )
        save.assert_not_awaited()

    async def test_redirect_loop_is_structured_and_never_saved(self):
        with patch.object(server, "_get_page", AsyncMock(return_value=page())), patch.object(
            server, "observe_login", AsyncMock(return_value=(
                AuthStatus(AuthState.REDIRECT_LOOP, "Repeated navigation"),
                {"navigation_count": 4, "events": []},
            )),
        ), patch.object(server, "_save_cookies", AsyncMock()) as save:
            result = await server.call_tool("sciencedirect_login", {})
        self.assertEqual(result.structuredContent["code"], "AUTH_REDIRECT_LOOP")
        self.assertEqual(result.structuredContent["diagnostics"]["navigation_count"], 4)
        save.assert_not_awaited()

    async def test_login_credentials_and_invalid_diagnostic_arguments_are_rejected(self):
        for name, args in (
            ("cnki_login", {"password": "synthetic-secret"}),
            ("ieee_login", {"restart": "true"}),
            ("diagnose_login", {"database": "other"}),
            ("diagnose_login", {"database": "cnki", "observation_seconds": 0}),
            ("diagnose_login", {"database": "cnki", "observation_seconds": True}),
        ):
            with patch.object(server, "_ensure_connection", AsyncMock()) as connect:
                result = await server.call_tool(name, args)
            self.assertEqual(result.structuredContent["code"], "INVALID_ARGUMENT")
            connect.assert_not_awaited()

    async def test_existing_elsevier_auth_tab_is_reused(self):
        current = page("https://id.elsevier.com/as/synthetic/authorization.ping")
        context = SimpleNamespace(pages=[current], new_page=AsyncMock())
        server._auth = SimpleNamespace(context=context)
        with patch.object(server, "_ensure_connection", AsyncMock(return_value=None)):
            actual, error = await server._ensure_page("sciencedirect")
        self.assertIs(actual, current)
        context.new_page.assert_not_awaited()

    async def test_new_authenticated_tab_wins_over_stale_cached_tab(self):
        stale = page(text="Institutional Sign In")
        current = page(text="Access provided by Test University")
        server._pages["ieee"] = stale
        server._auth = SimpleNamespace(context=SimpleNamespace(pages=[stale, current]))
        self.assertIs(await server._existing_page("ieee"), current)

    async def test_search_cannot_navigate_away_from_active_sso(self):
        current = page("https://id.elsevier.com/as/synthetic/authorization.ping")
        with patch.object(server, "_ensure_page", AsyncMock(return_value=(current, None))):
            result = await server.call_tool("sciencedirect_search", {"query": "test"})
        self.assertEqual(result.structuredContent["code"], "AUTH_IN_PROGRESS")
        current.goto.assert_not_awaited()

    async def test_diagnostics_do_not_launch_navigate_or_save(self):
        current = page("https://kns.cnki.net/kns8s/search", "Test University")
        current.evaluate.return_value["institutional"] = {"cnki": True}
        server._auth = SimpleNamespace(context=SimpleNamespace(pages=[current]))
        with patch.object(server, "_ensure_connection", AsyncMock(return_value=None)) as connect, patch.object(
            server, "_save_cookies", AsyncMock(),
        ) as save:
            result = await server.call_tool("diagnose_login", {"database": "cnki", "observation_seconds": 1})
        connect.assert_awaited_once_with(launch_if_missing=False)
        current.goto.assert_not_awaited()
        save.assert_not_awaited()
        self.assertTrue(result.structuredContent["authenticated"])

    def test_normalize_ieee_url_variants_and_rejections(self):
        for raw in (
            "6151189",
            "https://ieeexplore.ieee.org/document/6151189",
            "https://ieeexplore.ieee.org/abstract/document/6151189/",
            "https://ieeexplore.ieee.org/stamp/stamp.jsp?tp=&arnumber=6151189",
            "https://ieeexplore.ieee.org/stampPDF/getPDF.jsp?tp=&arnumber=6151189",
            "https://ieeexplore.ieee.org/iel5/78/6181849/06151189.pdf",
        ):
            norm = normalize_ieee_url(raw)
            self.assertEqual(norm["arnumber"], "6151189")
            self.assertEqual(norm["detail_url"], "https://ieeexplore.ieee.org/document/6151189/")
            self.assertEqual(norm["pdf_url"], "https://ieeexplore.ieee.org/stampPDF/getPDF.jsp?tp=&arnumber=6151189")

        for bad in ("", "https://ieee.org.evil.invalid/document/1", "https://ieeexplore.ieee.org/search/searchresult.jsp"):
            with self.assertRaises(ToolError) as raised:
                normalize_ieee_url(bad)
            self.assertEqual(raised.exception.code, "INVALID_URL")

    async def test_ieee_download_stamp_url_and_save_dir(self):
        directory = support.temporary_directory(self) / "custom_ieee"
        pdf_bytes = b"%PDF-1.4\nstamp pdf\n%%EOF"
        with patch.object(
            server, "_ieee_api_detail", AsyncMock(return_value={"success": True, "title": "DoA Estimation"}),
        ), patch.object(
            server, "_download_ieee_pdf", AsyncMock(return_value=pdf_bytes),
        ) as dl, patch.object(server, "_save_cookies", AsyncMock()):
            result = await server.call_tool("ieee_download", {
                "url": "https://ieeexplore.ieee.org/stamp/stamp.jsp?tp=&arnumber=6151189",
                "save_dir": str(directory),
            })
        self.assertFalse(result.isError)
        saved = directory / "DoA Estimation.pdf"
        self.assertTrue(saved.exists())
        self.assertEqual(saved.read_bytes(), pdf_bytes)
        self.assertEqual(result.structuredContent["path"], str(saved.resolve()))
        self.assertEqual(result.structuredContent["arnumber"], "6151189")
        self.assertEqual(dl.await_args.args[0]["pdf_url"], "https://ieeexplore.ieee.org/stampPDF/getPDF.jsp?tp=&arnumber=6151189")

    async def test_ieee_download_failure_closes_temp_tab_and_recovers_for_next_call(self):
        directory = support.temporary_directory(self)
        pdf_bytes = b"%PDF-1.4\nrecovered pdf\n%%EOF"
        closed_flags = []

        def make_temp_page(fail_goto: bool):
            p = page("about:blank")
            p.close = AsyncMock(side_effect=lambda: closed_flags.append(True))
            if fail_goto:
                p.goto = AsyncMock(side_effect=PwError("Target page crashed"))
            else:
                p.goto = AsyncMock()
                p.evaluate = AsyncMock(return_value={"ok": True, "status": 200, "data": base64.b64encode(pdf_bytes).decode()})
            return p

        broken_temp = make_temp_page(fail_goto=True)
        good_temp = make_temp_page(fail_goto=False)
        stale_cached = page("https://ieeexplore.ieee.org/document/1")
        server._pages["ieee"] = stale_cached

        auth = SimpleNamespace(
            healthy=AsyncMock(side_effect=[False, True]),
            stop=AsyncMock(),
            save_state=AsyncMock(return_value=True),
            context=SimpleNamespace(
                pages=[],
                cookies=AsyncMock(return_value=[]),
                new_page=AsyncMock(side_effect=[broken_temp, good_temp]),
            ),
        )
        server._auth = auth
        new_auth = SimpleNamespace(
            healthy=AsyncMock(return_value=True),
            stop=AsyncMock(),
            save_state=AsyncMock(return_value=True),
            context=SimpleNamespace(
                pages=[],
                cookies=AsyncMock(return_value=[]),
                new_page=AsyncMock(return_value=good_temp),
            ),
        )

        with patch.object(server, "_ensure_connection", AsyncMock(return_value=None)), patch.object(
            server, "_ieee_api_detail", AsyncMock(return_value={"success": True, "title": "Recovered Paper"}),
        ), patch.object(
            server, "ieee_http_download_pdf", return_value=(None, "HTTP 403"),
        ), patch.object(
            server, "probe_auth", AsyncMock(return_value=AuthStatus(AuthState.AUTHENTICATED, "ok")),
        ):
            failed = await server.call_tool("ieee_download", {
                "url": "https://ieeexplore.ieee.org/stamp/stamp.jsp?tp=&arnumber=6151189",
                "save_dir": str(directory),
            })
            self.assertTrue(failed.isError)
            self.assertEqual(failed.structuredContent["code"], "DOWNLOAD_FAILED")
            self.assertNotIn("ieee", server._pages)
            self.assertEqual(len(closed_flags), 1)

            server._auth = new_auth
            succeeded = await server.call_tool("ieee_download", {
                "url": "https://ieeexplore.ieee.org/document/6151189/",
                "save_dir": str(directory),
            })
            self.assertFalse(succeeded.isError)
            self.assertEqual(len(closed_flags), 2)
            self.assertTrue((directory / "Recovered Paper.pdf").exists())

    async def test_concurrent_ieee_search_and_detail_have_no_blank_errors(self):
        active = 0
        peak = 0

        async def fake_search(args):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.02)
            active -= 1
            if args["query"] == "fail_empty":
                return {"success": False, "error": ""}
            return {
                "success": True,
                "total": "1",
                "page": 1,
                "papers": [{"title": f"Paper for {args['query']}", "url": "https://ieeexplore.ieee.org/document/1"}],
            }

        async def fake_detail(url_or_id, **_kwargs):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.02)
            active -= 1
            if "999" in url_or_id:
                raise asyncio.TimeoutError()
            return {"success": True, "title": f"Detail {url_or_id}", "doi": "10.0/1"}

        with patch.object(server, "_ieee_api_search", side_effect=fake_search), patch.object(
            server, "_ieee_api_detail", side_effect=fake_detail,
        ), patch.object(server, "_get_page", AsyncMock(side_effect=ToolError("DISCONNECTED", ""))):
            results = await asyncio.gather(
                server.call_tool("ieee_search", {"query": "mimo"}),
                server.call_tool("ieee_search", {"query": "ofdm"}),
                server.call_tool("ieee_search", {"query": "fail_empty"}),
                server.call_tool("ieee_detail", {"url": "https://ieeexplore.ieee.org/document/123"}),
                server.call_tool("ieee_detail", {"url": "https://ieeexplore.ieee.org/document/999"}),
            )

        self.assertGreater(peak, 1)
        self.assertFalse(results[0].isError)
        self.assertFalse(results[1].isError)
        self.assertFalse(results[3].isError)
        for err_res in (results[2], results[4]):
            self.assertTrue(err_res.isError)
            self.assertTrue(err_res.content[0].text.strip())
            self.assertTrue(err_res.structuredContent["message"].strip())
            self.assertNotEqual(err_res.content[0].text.strip(), "Error:")

    async def test_status_detects_authenticated_and_expired_without_open_ieee_tab(self):
        other_tab = page("https://www.google.com/")
        ctx = SimpleNamespace(
            pages=[other_tab],
            cookies=AsyncMock(return_value=[
                {"name": "ERIGHTS", "value": "token", "domain": ".ieeexplore.ieee.org", "path": "/", "expires": -1},
            ]),
        )
        server._auth = SimpleNamespace(healthy=AsyncMock(return_value=True), context=ctx)
        with patch("carsi_search.auth._probe_ieee_userinfo_http", return_value={"institute": True}):
            res_ok = await server.call_tool("status", {})
        self.assertEqual(res_ok.structuredContent["databases"]["ieee"]["state"], "authenticated")
        self.assertEqual(res_ok.structuredContent["databases"]["ieee"]["access"], "institutional")

        with patch("carsi_search.auth._probe_ieee_userinfo_http", return_value={"institute": False, "member": False}):
            res_exp = await server.call_tool("status", {})
        self.assertEqual(res_exp.structuredContent["databases"]["ieee"]["state"], "expired")

    async def test_ieee_search_filters_and_rich_fields(self):
        captured = {}

        def fake_http(url, *, payload=None, referer="", timeout=15.0):
            captured["payload"] = payload
            return {
                "totalRecords": 12,
                "records": [{
                    "articleTitle": "MIMO <i>Survey</i>",
                    "articleNumber": "6151189",
                    "publicationTitle": "IEEE Transactions on Signal Processing",
                    "publicationYear": "2023",
                    "contentType": "IEEE Journals",
                    "doi": "10.1109/TSP.2023.1",
                    "accessType": {"type": "open-access"},
                    "authors": [{"preferredName": "Alice Smith"}],
                    "volume": "71",
                    "issue": "2",
                    "startPage": "10",
                    "endPage": "20",
                    "citationCount": 42,
                    "abstract": "Short abstract",
                }],
            }

        with patch("carsi_search.databases.ieee._http_json_request", side_effect=fake_http):
            res = ieee_api_search(
                "MIMO", page=2, page_size=50, year_from=2020, year_to=2025,
                content_type="journals", sort_by="citations",
            )
        self.assertTrue(res["success"])
        self.assertEqual(captured["payload"]["ranges"], ["2020_2025_Year"])
        self.assertEqual(captured["payload"]["refinements"], ["ContentType:Journals"])
        self.assertEqual(captured["payload"]["sortType"], "paper-citations")
        self.assertEqual(captured["payload"]["rowsPerPage"], "50")
        paper = res["papers"][0]
        self.assertEqual(paper["title"], "MIMO Survey")
        self.assertEqual(paper["venue"], "IEEE Transactions on Signal Processing")
        self.assertEqual(paper["content_type"], "IEEE Journals")
        self.assertEqual(paper["doi"], "10.1109/TSP.2023.1")
        self.assertTrue(paper["is_open_access"])
        self.assertEqual(paper["pages"], "10-20")
        self.assertEqual(paper["citations"], 42)

        with patch.object(server, "_ensure_connection", AsyncMock()) as connect:
            bad = await server.call_tool("ieee_search", {"query": "MIMO", "year_from": 2025, "year_to": 2020})
            bad_ct = await server.call_tool("ieee_search", {"query": "MIMO", "content_type": "invalid"})
        self.assertEqual(bad.structuredContent["code"], "INVALID_ARGUMENT")
        self.assertEqual(bad_ct.structuredContent["code"], "INVALID_ARGUMENT")
        connect.assert_not_awaited()

    def test_ieee_api_detail_and_bibtex_fallback(self):
        api_meta = {
            "title": "Test Title",
            "publicationTitle": "IEEE Access",
            "publicationYear": "2024",
            "volume": "12",
            "issue": "3",
            "startPage": "100",
            "endPage": "110",
            "doi": "10.1109/ACCESS.2024.1",
            "issn": [{"format": "Electronic ISSN", "value": "2169-3536"}],
            "authors": [{"name": "Jane Doe", "affiliation": ["Test Univ"]}],
            "keywords": [{"type": "IEEE Keywords", "kwd": ["Radar", "MIMO"]}],
            "contentTypeDisplay": "IEEE Journals",
            "isOpenAccess": True,
        }
        with patch("carsi_search.databases.ieee._http_json_request", return_value=api_meta), patch(
            "carsi_search.databases.ieee.ieee_api_bibtex", return_value="",
        ):
            detail = ieee_api_detail("6151189")
        self.assertTrue(detail["success"])
        self.assertEqual(detail["venue"], "IEEE Access")
        self.assertEqual(detail["volume"], "12")
        self.assertEqual(detail["issue"], "3")
        self.assertEqual(detail["pages"], "100-110")
        self.assertEqual(detail["doi"], "10.1109/ACCESS.2024.1")
        self.assertIn("@ARTICLE{6151189,", detail["bibtex"])
        self.assertIn("volume={12}", detail["bibtex"])

        conf_bib = build_ieee_bibtex({
            "arnumber": "123", "title": "Conf Paper", "authors": ["A. Author"],
            "venue": "2024 IEEE RadarConf", "year": "2024", "content_type": "IEEE Conferences",
        })
        self.assertTrue(conf_bib.startswith("@INPROCEEDINGS{123,"))

    async def test_ieee_batch_download_isolates_failures(self):
        directory = support.temporary_directory(self)
        pdf_bytes = b"%PDF-1.4\nbatch\n%%EOF"
        calls = []

        async def fake_handle_download(db, item_args):
            calls.append(item_args)
            if "999" in item_args["url"]:
                raise ToolError("ACCESS_DENIED", "No subscription")
            return server.CallToolResult(
                content=[server.TextContent(type="text", text="ok")],
                structuredContent={
                    "ok": True, "database": "ieee",
                    "path": str((directory / "ok.pdf").resolve()),
                    "filename": "ok.pdf", "bytes": len(pdf_bytes), "format": "pdf",
                },
            )

        with patch.object(server, "handle_download", side_effect=fake_handle_download):
            res = await server.call_tool("ieee_batch_download", {
                "items": [
                    {"url": "6151189", "title": "Good"},
                    {"url": "https://ieeexplore.ieee.org/document/999", "title": "Denied"},
                ],
                "save_dir": str(directory),
            })
        self.assertFalse(res.isError)
        self.assertEqual(res.structuredContent["total"], 2)
        self.assertEqual(res.structuredContent["succeeded"], 1)
        self.assertEqual(res.structuredContent["failed"], 1)
        self.assertTrue(res.structuredContent["results"][0]["ok"])
        self.assertFalse(res.structuredContent["results"][1]["ok"])
        self.assertEqual(res.structuredContent["results"][1]["error_code"], "ACCESS_DENIED")
        self.assertEqual(calls[0]["save_dir"], str(directory))

    async def test_cnki_and_sciencedirect_download_forward_save_dir(self):
        directory = support.temporary_directory(self) / "papers"
        target = directory / "CustomName.pdf"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"%PDF-1.4\ncustom\n%%EOF")

        current = page()
        button = SimpleNamespace(count=AsyncMock(return_value=1), click=AsyncMock())
        current.locator = lambda selector: (
            SimpleNamespace(count=AsyncMock(return_value=0)) if "notlogged" in selector
            else SimpleNamespace(first=button)
        )
        cnki_adapter = SimpleNamespace(detail=AsyncMock(return_value={"success": True, "title": "CNKI Paper"}))

        with patch.object(server, "_get_page", AsyncMock(return_value=current)), patch.object(
            server, "CnkiAdapter", return_value=cnki_adapter,
        ), patch.object(
            server, "probe_auth", AsyncMock(return_value=AuthStatus(AuthState.AUTHENTICATED, "ok")),
        ), patch.object(
            server, "download_via_cdp", AsyncMock(return_value=target),
        ) as dl_cdp, patch.object(server, "_save_cookies", AsyncMock()):
            res = await server.call_tool("cnki_download", {
                "url": "https://kns.cnki.net/kcms2/article/abstract?filename=TEST",
                "output_path": str(target),
            })
        self.assertFalse(res.isError)
        self.assertEqual(dl_cdp.await_args.kwargs["directory"], directory.resolve())
        self.assertEqual(dl_cdp.await_args.args[2], "CustomName")

    async def test_ieee_official_search_and_detail_mapping(self):
        captured = {}

        def fake_official_req(params, *, api_key, timeout=15.0):
            captured["params"] = params
            captured["api_key"] = api_key
            return {
                "total_records": 1,
                "articles": [{
                    "article_number": "10093112",
                    "title": "Official <i>API</i> Paper",
                    "abstract": "Detailed official abstract.",
                    "publication_title": "IEEE Transactions on Signal Processing",
                    "publication_year": 2024,
                    "publication_date": "March 2024",
                    "content_type": "Journals",
                    "doi": "10.1109/TSP.2024.10093112",
                    "volume": "72",
                    "issue": "4",
                    "start_page": "10",
                    "end_page": "22",
                    "issn": "1053-587X",
                    "access_type": "OPEN_ACCESS",
                    "citing_paper_count": 19,
                    "authors": {"authors": [
                        {"full_name": "Alice Zhang", "affiliation": "Xidian University"},
                        {"full_name": "Bob Li", "affiliation": "Xidian University"},
                    ]},
                    "index_terms": {
                        "ieee_terms": {"terms": ["MIMO", "Radar"]},
                        "author_terms": {"terms": ["Waveform Design"]},
                    },
                }],
            }

        with patch("carsi_search.databases.ieee._official_api_request", side_effect=fake_official_req):
            s = ieee_official_search(
                "MIMO", api_key="SYNTHETIC-KEY-123", page=2, page_size=50,
                year_from=2022, year_to=2025, content_type="journals", sort_by="newest",
                author="Alice Zhang", publication_title="IEEE Transactions on Signal Processing",
                affiliation="Xidian", open_access=True,
            )
        self.assertTrue(s["success"])
        self.assertEqual(s["source"], "official_api")
        self.assertEqual(captured["api_key"], "SYNTHETIC-KEY-123")
        self.assertEqual(captured["params"]["start_record"], 51)
        self.assertEqual(captured["params"]["max_records"], 50)
        self.assertEqual(captured["params"]["start_year"], 2022)
        self.assertEqual(captured["params"]["end_year"], 2025)
        self.assertEqual(captured["params"]["content_type"], "Journals")
        self.assertEqual(captured["params"]["sort_field"], "publication_year")
        self.assertEqual(captured["params"]["sort_order"], "desc")
        self.assertEqual(captured["params"]["author"], "Alice Zhang")
        self.assertEqual(captured["params"]["publication_title"], "IEEE Transactions on Signal Processing")
        self.assertEqual(captured["params"]["affiliation"], "Xidian")
        self.assertEqual(captured["params"]["open_access"], "true")
        paper = s["papers"][0]
        self.assertEqual(paper["title"], "Official API Paper")
        self.assertEqual(paper["authors"], "Alice Zhang; Bob Li")
        self.assertTrue(paper["is_open_access"])
        self.assertEqual(paper["citations"], 19)

        captured.clear()
        with patch("carsi_search.databases.ieee._official_api_request", side_effect=fake_official_req), patch(
            "carsi_search.databases.ieee.ieee_api_bibtex", return_value="",
        ):
            d = ieee_official_detail("10093112", api_key="SYNTHETIC-KEY-123")
        self.assertTrue(d["success"])
        self.assertEqual(captured["params"], {"article_number": "10093112"})
        self.assertEqual(d["affiliation"], "Xidian University")
        self.assertEqual(d["keywords"], ["MIMO", "Radar", "Waveform Design"])
        self.assertIn("@ARTICLE{10093112,", d["bibtex"])

        # _ieee_api_detail prefers keyless endpoint first (saves daily quota) and falls back to official API.
        with patch.dict(os.environ, {"IEEE_API_KEY": "SYNTHETIC-KEY-123"}), patch.object(
            server, "ieee_api_detail", return_value={"success": False, "error": "HTTP 403"},
        ) as keyless_detail, patch.object(
            server, "ieee_official_detail", return_value={"success": True, "title": "Official Detail", "source": "official_api"},
        ) as off_detail:
            fallback_d = await server._ieee_api_detail("10093112")
        self.assertTrue(fallback_d["success"])
        self.assertEqual(fallback_d["title"], "Official Detail")
        keyless_detail.assert_called_once()
        off_detail.assert_called_once()

    async def test_official_api_falls_back_to_keyless_without_exposing_secret(self):
        secret = "SYNTHETIC_SECRET_API_KEY_999"
        with patch.dict(os.environ, {"IEEE_API_KEY": secret}):
            with patch.object(server, "ieee_official_search", return_value={
                "success": False, "error": "HTTP 429", "status": 429,
            }) as off_search, patch("carsi_search.databases.ieee._http_json_request", return_value={
                "totalRecords": 1,
                "records": [{
                    "articleTitle": "Fallback Paper",
                    "articleNumber": "123",
                    "publicationTitle": "IEEE Access",
                    "publicationYear": "2024",
                }],
            }) as keyless_search:
                res = await server.call_tool("ieee_search", {
                    "query": "MIMO", "author": "Alice", "open_access": True,
                })
                status_res = await server.call_tool("status", {})

        self.assertFalse(res.isError)
        off_search.assert_called_once()
        keyless_search.assert_called_once()
        self.assertEqual(res.structuredContent["papers"][0]["title"], "Fallback Paper")
        self.assertEqual(res.structuredContent["api_source"], "api")
        self.assertTrue(status_res.structuredContent["ieee_api_key_configured"])
        self.assertNotIn(secret, str(res))
        self.assertNotIn(secret, str(status_res))

        # sort_by="citations" without official-only filters prefers keyless /rest/search directly.
        with patch.dict(os.environ, {"IEEE_API_KEY": secret}), patch.object(
            server, "ieee_official_search",
        ) as off_not_used, patch.object(
            server, "ieee_api_search",
            return_value={"success": True, "papers": [], "total": "0", "page": 1, "source": "api"},
        ) as keyless_cites:
            cites_res = await server.call_tool("ieee_search", {"query": "MIMO", "sort_by": "citations"})
        self.assertFalse(cites_res.isError)
        off_not_used.assert_not_called()
        keyless_cites.assert_called_once()

    async def test_ieee_search_validates_new_filter_arguments_before_network(self):
        with patch.object(server, "_ieee_api_search", AsyncMock()) as api_mock:
            for bad_args in (
                {"query": "MIMO", "open_access": "true"},
                {"query": "MIMO", "page_size": 201},
                {"query": "MIMO", "author": 123},
            ):
                res = await server.call_tool("ieee_search", bad_args)
                self.assertTrue(res.isError)
                self.assertEqual(res.structuredContent["code"], "INVALID_ARGUMENT")
        api_mock.assert_not_awaited()


class AdapterTests(unittest.IsolatedAsyncioTestCase):
    async def test_english_pagination_changes_requests(self):
        for adapter_type, parameter, second in ((IeeeAdapter, "pageNumber", "2"), (ScienceDirectAdapter, "offset", "25")):
            fake = SimpleNamespace(
                locator=lambda selector: SimpleNamespace(first=SimpleNamespace(is_visible=AsyncMock(return_value=False))),
                wait_for_function=AsyncMock(),
                evaluate=AsyncMock(side_effect=lambda script: {"success": True, "papers": []}),
            )
            adapter = adapter_type(fake)
            adapter._navigate = AsyncMock()
            if isinstance(adapter, ScienceDirectAdapter):
                adapter._check_and_notify_captcha = AsyncMock(return_value=None)
            first_result = await adapter.search("A & B", page=1)
            second_result = await adapter.search("A & B", page=2)
            urls = [call.args[0] for call in adapter._navigate.await_args_list]
            self.assertNotEqual(urls[0], urls[1])
            self.assertEqual(parse_qs(urlsplit(urls[1]).query)[parameter], [second])
            self.assertEqual(first_result["page"], 1)
            self.assertEqual(second_result["page"], 2)

    async def test_invalid_page_never_navigates(self):
        for adapter_type in (IeeeAdapter, ScienceDirectAdapter, CnkiAdapter):
            adapter = adapter_type(page())
            adapter._navigate = AsyncMock()
            with self.assertRaises(ToolError):
                await adapter.search("x", page=-1)
            adapter._navigate.assert_not_awaited()

    async def test_cnki_missing_pagination_control_is_error(self):
        adapter = CnkiAdapter(SimpleNamespace(
            evaluate=AsyncMock(return_value="first-page"),
            query_selector=AsyncMock(return_value=None),
        ))
        with self.assertRaises(ToolError) as raised:
            await adapter._go_to_page(2)
        self.assertEqual(raised.exception.code, "PAGINATION_FAILED")

    async def test_cnki_pagination_waits_for_changed_results(self):
        control = SimpleNamespace(fill=AsyncMock(), press=AsyncMock())
        fake = SimpleNamespace(
            evaluate=AsyncMock(return_value="first-page-links"),
            query_selector=AsyncMock(return_value=control),
            wait_for_function=AsyncMock(),
        )
        await CnkiAdapter(fake)._go_to_page(2)
        control.fill.assert_awaited_once_with("2")
        self.assertEqual(fake.wait_for_function.await_args.kwargs["arg"], "first-page-links")

    def test_cnki_expert_query_and_metadata_helpers(self):
        q = build_cnki_expert_query(
            "MIMO雷达 波形设计",
            author="张三",
            journal="系统工程与电子技术",
            year_start="2023",
            year_end="2026",
        )
        self.assertEqual(
            q,
            "SU%='MIMO雷达' AND SU%='波形设计' AND AU='张三' AND LY='系统工程与电子技术' AND YE BETWEEN ('2023','2026')",
        )
        passthrough = build_cnki_expert_query("TI='雷达'", year_start="2024", year_end="2025")
        self.assertEqual(passthrough, "(TI='雷达') AND YE BETWEEN ('2024','2025')")

        pub = parse_cnki_pub_info("国防科技大学学报 . 2026 ,48 (02) : 349-366 查看该刊数据库收录来源", "国防科技大学学报 .")
        self.assertEqual(pub["journal"], "国防科技大学学报")
        self.assertEqual(pub["year"], "2026")
        self.assertEqual(pub["volume"], "48")
        self.assertEqual(pub["issue"], "02")
        self.assertEqual(pub["pages"], "349-366")

        meta = {
            "title": "雷达通信一体化波形设计综述",
            "authors": ["唐波", "吴文俊", "夏学成", "王雄鹏"],
            "doc_type": "学术期刊",
            "doi": "10.1000/test",
            **pub,
        }
        gbt = build_cnki_gbt7714(meta)
        self.assertEqual(gbt, "唐波, 吴文俊, 夏学成, 等. 雷达通信一体化波形设计综述[J]. 国防科技大学学报, 2026, 48(02): 349-366.")
        bib = build_cnki_bibtex(meta)
        self.assertIn("@article{cnki_2026,", bib)
        self.assertIn("volume = {48}", bib)

        thesis_bib = build_cnki_bibtex({
            "title": "测试学位论文", "authors": ["王明"], "journal": "内蒙古大学", "year": "2026", "doc_type": "硕士",
        })
        self.assertTrue(thesis_bib.startswith("@mastersthesis{"))

    async def test_cnki_new_sort_and_pagination_controls(self):
        sort_btn = SimpleNamespace(get_attribute=AsyncMock(return_value=""), click=AsyncMock())
        cur_sort_btn = SimpleNamespace(get_attribute=AsyncMock(return_value="DESC cur"), click=AsyncMock())
        fake_sort = SimpleNamespace(
            evaluate=AsyncMock(return_value="818|url1"),
            query_selector=AsyncMock(side_effect=[sort_btn, cur_sort_btn]),
            wait_for_function=AsyncMock(),
        )
        await CnkiAdapter(fake_sort)._apply_sort("CF")
        sort_btn.click.assert_awaited_once()
        await CnkiAdapter(fake_sort)._apply_sort("PT")
        cur_sort_btn.click.assert_not_awaited()

        page_link = SimpleNamespace(click=AsyncMock())
        async def qsel(sel):
            if sel == 'a[data-curpage="2"]':
                return page_link
            return None
        fake_page = SimpleNamespace(
            evaluate=AsyncMock(return_value="url1"),
            query_selector=AsyncMock(side_effect=qsel),
            wait_for_function=AsyncMock(),
        )
        await CnkiAdapter(fake_page)._go_to_page(2)
        page_link.click.assert_awaited_once()

    async def test_cnki_validation_reuse_and_batch_download(self):
        with patch.object(server, "_ensure_connection", AsyncMock()) as connect:
            for bad in (
                {"query": "雷达", "doc_type": "invalid"},
                {"query": "雷达", "page_size": 25},
            ):
                res = await server.call_tool("cnki_search", bad)
                self.assertEqual(res.structuredContent["code"], "INVALID_ARGUMENT")
        connect.assert_not_awaited()

        directory = support.temporary_directory(self)
        target = directory / "reuse.pdf"
        target.write_bytes(b"%PDF-1.4\nreuse\n%%EOF")
        url = "https://kns.cnki.net/kcms2/article/abstract?v=TEST"
        reused_page = page(url)
        reused_page.evaluate = AsyncMock(return_value="已打开详情标题")
        button = SimpleNamespace(count=AsyncMock(return_value=1), click=AsyncMock())
        reused_page.locator = lambda sel: (
            SimpleNamespace(count=AsyncMock(return_value=0)) if "notlogged" in sel
            else (SimpleNamespace(count=AsyncMock(return_value=1)) if sel == ".brief" else SimpleNamespace(first=button))
        )
        with patch.object(server, "_get_page", AsyncMock(return_value=reused_page)), patch.object(
            server, "probe_auth", AsyncMock(return_value=AuthStatus(AuthState.AUTHENTICATED, "ok")),
        ), patch.object(
            server, "download_via_cdp", AsyncMock(return_value=target),
        ) as dl_cdp, patch.object(server, "_save_cookies", AsyncMock()):
            res_dl = await server.call_tool("cnki_download", {"url": url, "save_dir": str(directory)})
        self.assertFalse(res_dl.isError)
        reused_page.goto.assert_not_awaited()
        self.assertEqual(dl_cdp.await_args.args[2], "已打开详情标题")

        async def fake_cnki_dl(item_args):
            if "CAJ" in item_args["url"]:
                raise ToolError("UNSUPPORTED_FORMAT", "仅提供 CAJ")
            return server.CallToolResult(
                content=[server.TextContent(type="text", text="ok")],
                structuredContent={
                    "ok": True, "database": "cnki",
                    "path": str(target.resolve()), "filename": target.name, "bytes": target.stat().st_size, "format": "pdf",
                },
            )

        with patch.object(server, "handle_cnki_download", side_effect=fake_cnki_dl):
            batch_res = await server.call_tool("cnki_batch_download", {
                "items": [
                    {"url": "https://kns.cnki.net/kcms2/article/abstract?v=PDF1"},
                    {"url": "https://kns.cnki.net/kcms2/article/abstract?v=CAJ1"},
                ],
                "save_dir": str(directory),
            })
        self.assertFalse(batch_res.isError)
        self.assertEqual(batch_res.structuredContent["succeeded"], 1)
        self.assertEqual(batch_res.structuredContent["failed"], 1)
        self.assertEqual(batch_res.structuredContent["results"][1]["error_code"], "UNSUPPORTED_FORMAT")


if __name__ == "__main__":
    unittest.main()
