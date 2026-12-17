"""Opt-in local-fixture tests. Never use the user's CDP endpoint or profile."""

import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from support import temporary_directory
from carsi_search.auth import AuthState, probe_auth
from carsi_search.downloads import download_via_cdp
from carsi_search.engine import CarsiAuth, _find_browser
from carsi_search.login import observe_login
from carsi_search.databases.ieee import IeeeAdapter
from playwright.async_api import async_playwright
from server import _sd_navigate_and_fetch

PDF = b"%PDF-1.4\nlocal integration fixture\n%%EOF\n"


class FixtureHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/paper.pdf"):
            data = PDF
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Disposition", 'attachment; filename="fixture.pdf"')
        else:
            data = (
                b'<html><body><a id="direct" href="/paper.pdf">Download</a>'
                b'<a id="popup" target="_blank" href="/paper.pdf">Popup</a>'
                b'</body></html>'
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


@unittest.skipUnless(os.environ.get("SCHOLAR_BROWSER_TESTS") == "1", "Set SCHOLAR_BROWSER_TESTS=1 for isolated browser fixtures")
class BrowserIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = temporary_directory(self, cleanup_timeout=15)
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), FixtureHandler)
        self.thread = threading.Thread(target=self.http.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.http.server_close)
        self.addCleanup(self.http.shutdown)
        self.runtime = await async_playwright().start()
        self.addAsyncCleanup(self.runtime.stop)
        profile = self.directory / "profile"
        profile.mkdir(parents=True, exist_ok=True)
        pw_chromium = getattr(self.runtime.chromium, "executable_path", None)
        pw_available = bool(pw_chromium and Path(pw_chromium).exists())
        if os.environ.get("CI") == "true" and pw_available:
            executable = pw_chromium
        else:
            executable = _find_browser() or (pw_chromium if pw_available else None)
        if executable:
            self.owner_browser = None
            launch_args = [
                executable, "--headless=new", "--no-first-run",
                "--disable-extensions", "--disable-background-networking",
                "--remote-debugging-port=0", f"--user-data-dir={profile}",
            ]
            if sys.platform.startswith("linux"):
                launch_args.extend(["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"])
            launch_args.append("about:blank")
            stderr_path = self.directory / "browser-stderr.log"
            with stderr_path.open("wb") as stderr_file:
                self.owner_process = subprocess.Popen(
                    launch_args,
                    stdout=subprocess.DEVNULL,
                    stderr=stderr_file,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
            self.addAsyncCleanup(self._close_owned_browser)
            # Installed Edge on Windows can hand off to another process. Wait for CDP,
            # not the launcher process, just as the production connection does.
            async def wait_for_endpoint():
                endpoint = profile / "DevToolsActivePort"
                while True:
                    try:
                        lines = endpoint.read_text(encoding="utf-8").splitlines()
                        if lines and lines[0].isdigit():
                            return lines[0]
                    except FileNotFoundError:
                        pass
                    if os.name != "nt":
                        rc = self.owner_process.poll()
                        if rc is not None and not endpoint.exists():
                            err_tail = ""
                            try:
                                err_tail = stderr_path.read_text(encoding="utf-8", errors="replace")[-1000:]
                            except OSError:
                                pass
                            raise RuntimeError(f"Browser exited early (code={rc}): {err_tail}")
                    await asyncio.sleep(0.1)

            port = await asyncio.wait_for(wait_for_endpoint(), timeout=15)
            self.owner_browser = await self.runtime.chromium.connect_over_cdp(
                f"http://127.0.0.1:{port}",
            )
            self.owner_context = self.owner_browser.contexts[0]
        else:
            extra_args = ["--remote-debugging-port=0"]
            if sys.platform.startswith("linux"):
                extra_args.extend(["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"])
            self.owner_context = await self.runtime.chromium.launch_persistent_context(
                str(profile), headless=True, args=extra_args,
            )
            self.addAsyncCleanup(self.owner_context.close)
        port = (profile / "DevToolsActivePort").read_text(encoding="utf-8").splitlines()[0]
        self.client_runtime = await async_playwright().start()
        self.addAsyncCleanup(self.client_runtime.stop)
        self.browser = await self.client_runtime.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
        self.context = self.browser.contexts[0]
        self.page = await self.context.new_page()
        await self.page.goto(f"http://127.0.0.1:{self.http.server_port}/")

    async def _close_owned_browser(self):
        try:
            if self.owner_browser and self.owner_browser.is_connected():
                session = await self.owner_browser.new_browser_cdp_session()
                await session.send("Browser.close")
        finally:
            if self.owner_process.poll() is None:
                self.owner_process.terminate()
            await asyncio.to_thread(self.owner_process.wait, timeout=5)

    async def test_direct_attachment(self):
        target = await download_via_cdp(
            self.page, self.page.locator("#direct").click, "Direct",
            directory=self.directory / "downloads", timeout=15,
        )
        self.assertEqual(target.read_bytes(), PDF)

    async def test_ieee_detail_waits_for_article_not_unrelated_heading(self):
        await self.context.route("https://ieeexplore.ieee.org/**", lambda route: route.fulfill(
            status=200, content_type="text/html",
            body=(
                '<html><body><h1>Alerts</h1><script>setTimeout(() => {'
                'document.body.insertAdjacentHTML("beforeend", '
                '`<h1 class="document-title">Delayed article</h1>'
                '<div class="abstract-text">Abstract:'
                '<div class="abstract-text-content">Actual abstract</div></div>'
                '<div class="stats-document-abstract-doi">DOI: 10.0/synthetic</div>'
                '<div class="stats-document-abstract-publishedIn">Published in: Test journal</div>`);'
                '}, 600);</script></body></html>'
            ),
        ))
        result = await IeeeAdapter(self.page).detail("https://ieeexplore.ieee.org/document/123")
        self.assertTrue(result["success"])
        self.assertEqual(result["title"], "Delayed article")
        self.assertEqual(result["abstract"], "Actual abstract")
        self.assertEqual(result["doi"], "10.0/synthetic")
        self.assertEqual(result["venue"], "Test journal")

    async def test_ieee_search_metadata_is_not_an_abstract(self):
        await self.context.route("https://ieeexplore.ieee.org/**", lambda route: route.fulfill(
            status=200, content_type="text/html",
            body=(
                '<div class="List-results-items"><div class="result-item">'
                '<h3><a href="/document/123">Synthetic search paper</a></h3>'
                '<div class="description">Test Conference Year: 2024 | Conference Paper</div>'
                '</div></div>1 Results'
            ),
        ))
        result = await IeeeAdapter(self.page).search("synthetic")
        self.assertTrue(result["success"])
        self.assertEqual(result["papers"][0]["year"], "2024")
        self.assertEqual(result["papers"][0]["abstract"], "")

    async def test_popup_attachment(self):
        target = await download_via_cdp(
            self.page, self.page.locator("#popup").click, "Popup",
            directory=self.directory / "downloads", timeout=15,
        )
        self.assertEqual(target.read_bytes(), PDF)

    async def test_sciencedirect_attachment_uses_native_download_events(self):
        url = "https://www.sciencedirect.com/science/article/pii/TEST/pdfft"
        await self.page.route(url, lambda route: route.fulfill(
            status=200, body=PDF,
            headers={"Content-Type": "application/pdf", "Content-Disposition": 'attachment; filename="fixture.pdf"'},
        ))
        target = await download_via_cdp(
            self.page, lambda: _sd_navigate_and_fetch(self.page, url), "ScienceDirect fixture",
            directory=self.directory / "downloads", timeout=15,
        )
        self.assertEqual(target.read_bytes(), PDF)

    async def test_disconnect_keeps_browser_and_pages_alive(self):
        auth = CarsiAuth()
        auth.browser = self.browser
        auth.context = self.context
        auth._playwright = self.client_runtime
        await auth.stop()
        self.assertFalse(auth.is_connected())
        self.assertFalse(self.owner_context.pages[0].is_closed())
        self.assertEqual(await self.owner_context.pages[-1].title(), "")

    async def test_clear_preserves_other_publishers_and_clears_browser_storage(self):
        await self.context.route("https://kns.cnki.net/**", lambda route: route.fulfill(
            status=200, content_type="text/html", body="<html><body>Local fixture</body></html>",
        ))
        await self.page.goto("https://kns.cnki.net/fixture")
        await self.page.evaluate("() => { localStorage.setItem('test', 'value'); sessionStorage.setItem('test', 'value'); }")
        await self.context.add_cookies([
            {"name": "synthetic", "value": "cnki-fixture", "domain": ".cnki.net", "path": "/"},
            {"name": "synthetic", "value": "ieee-fixture", "domain": ".ieee.org", "path": "/"},
        ])
        auth = CarsiAuth()
        auth.browser, auth.context = self.browser, self.context
        auth.STATE_FILE = self.directory / "synthetic-state.json"
        await auth.save_state()
        await auth.clear_state("cnki")
        cookies = await self.context.cookies()
        self.assertTrue(any(cookie["domain"] == ".ieee.org" for cookie in cookies))
        self.assertFalse(any(cookie["domain"].endswith("cnki.net") for cookie in cookies))
        self.assertIsNone(await self.page.evaluate("() => localStorage.getItem('test')"))
        self.assertIsNone(await self.page.evaluate("() => sessionStorage.getItem('test')"))

    async def test_explicit_restore_uses_structured_local_storage_arguments(self):
        await self.context.route("https://kns.cnki.net/**", lambda route: route.fulfill(
            status=200, content_type="text/html", body="<html><body>Local fixture</body></html>",
        ))
        auth = CarsiAuth()
        auth.browser, auth.context = self.browser, self.context
        auth.STATE_FILE = self.directory / "synthetic-state.json"
        item = {"name": "quoted'key\\", "value": "quoted'line\nslash\\"}
        auth.STATE_FILE.write_text(json.dumps({
            "cookies": [],
            "origins": [{"origin": "https://kns.cnki.net", "localStorage": [item]}],
        }), encoding="utf-8")
        await auth.restore_state("cnki")
        await self.page.goto("https://kns.cnki.net/fixture")
        self.assertEqual(await self.page.evaluate("(key) => localStorage.getItem(key)", item["name"]), item["value"])

    async def test_cnki_visible_institution_header_not_hidden_menu_or_placeholder(self):
        await self.context.route("https://kns.cnki.net/**", lambda route: route.fulfill(
            status=200, content_type="text/html",
            body=(
                '<div class="ecp_header_login_status ecp_header_login_status1">'
                '<div class="ecp_header_unitName">Test University Library</div>'
                '<div>Personal Sign In</div></div>'
                '<div style="display:none">Sign out</div>'
            ),
        ))
        await self.page.goto("https://kns.cnki.net/fixture")
        status = await probe_auth("cnki", self.page)
        self.assertEqual(status.state, AuthState.AUTHENTICATED)
        self.assertEqual(status.access, "institutional")
        await self.page.evaluate("() => document.querySelector('.ecp_header_unitName').style.display = 'none'")
        self.assertNotEqual((await probe_auth("cnki", self.page)).state, AuthState.AUTHENTICATED)
        await self.page.evaluate("""() => {
            const el = document.querySelector('.ecp_header_unitName');
            el.style.display = '';
            el.textContent = '\\u673a\\u6784\\u767b\\u5f55';
        }""")
        self.assertEqual((await probe_auth("cnki", self.page)).state, AuthState.UNAUTHENTICATED)

    async def test_real_top_level_refresh_loop_is_detected_without_navigation(self):
        await self.context.route("https://id.elsevier.com/**", lambda route: route.fulfill(
            status=200, content_type="text/html",
            body='<html><body>Find your organization<script>setTimeout(() => location.reload(), 250);</script></body></html>',
        ))
        await self.page.goto("https://id.elsevier.com/as/SYNTHETIC_SECRET/resume/as/authorization.ping")
        status, diagnostics = await observe_login("sciencedirect", self.page, seconds=5)
        self.assertEqual(status.state, AuthState.REDIRECT_LOOP)
        self.assertGreaterEqual(diagnostics["navigation_count"], 4)
        self.assertNotIn("SYNTHETIC_SECRET", str(diagnostics))
        await self.page.goto("about:blank")


if __name__ == "__main__":
    unittest.main()
