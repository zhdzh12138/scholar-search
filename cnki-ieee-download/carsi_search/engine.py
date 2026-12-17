"""CDP connections and explicit, scoped session snapshots."""

import asyncio
import json
import logging
import math
import os
import shutil
import subprocess
import sys
import tempfile
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import urlsplit
from playwright.async_api import async_playwright, Browser

from .errors import ToolError
from .registry import database_url, domain_matches, session_domains

CDP_URL = os.environ.get("CHROME_CDP_URL", "http://127.0.0.1:9222")
_CDP_PROFILE = Path(os.environ.get("CARSI_PROFILE_DIR", str(Path.home() / ".carsi_chrome_profile")))

LOG_FILE = Path(os.environ.get("SCHOLAR_LOG_FILE", str(Path(__file__).parent.parent / "carsi.log")))
log = logging.getLogger("carsi")


def configure_logging():
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[
            RotatingFileHandler(LOG_FILE, maxBytes=2_000_000, backupCount=2, encoding="utf-8"),
            logging.StreamHandler(sys.stderr),
        ],
    )


def _find_browser() -> str | None:
    """Find Chrome or Edge executable on the system."""
    env_path = os.environ.get("CHROME_PATH")
    if env_path and Path(env_path).exists():
        return env_path

    if sys.platform == "win32":
        candidates = [
            # Edge (preferred on Windows)
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            # Chrome
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        ]
    elif sys.platform == "darwin":
        candidates = [
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        ]
    else:
        candidates = []

    for p in candidates:
        if Path(p).exists():
            return p

    # Fallback: search PATH
    for name in ["msedge", "microsoft-edge", "chrome", "google-chrome", "chromium"]:
        found = shutil.which(name)
        if found:
            return found

    return None


def _is_cdp_available() -> bool:
    """Quick check if CDP port is already listening."""
    import urllib.request
    try:
        with urllib.request.urlopen(f"{CDP_URL.rstrip('/')}/json/version", timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def _valid_cookies(cookies, domains):
    now = time.time()
    result = []
    for cookie in cookies:
        if not isinstance(cookie, dict):
            continue
        if not all(isinstance(cookie.get(key), str) for key in ("name", "value", "domain", "path")):
            continue
        expires = cookie.get("expires", -1)
        if not isinstance(expires, (int, float)) or not math.isfinite(expires) or (expires != -1 and expires <= now):
            continue
        if not domain_matches(cookie["domain"], domains):
            continue
        # Preserve partitioned cookie metadata when supported by the installed browser.
        allowed = ("name", "value", "domain", "path", "expires", "httpOnly", "secure", "sameSite", "partitionKey")
        result.append({key: cookie[key] for key in allowed if key in cookie})
    return result


def _filter_state(state: dict, domains) -> dict:
    if not isinstance(state, dict) or not isinstance(state.get("cookies", []), list) or not isinstance(state.get("origins", []), list):
        raise ValueError("Invalid session snapshot structure")
    origins = []
    for origin in state.get("origins", []):
        if not isinstance(origin, dict):
            continue
        origin_url = origin.get("origin", "")
        if not isinstance(origin_url, str):
            continue
        try:
            parsed = urlsplit(origin_url)
            valid = (
                parsed.scheme == "https" and not parsed.username and not parsed.password
                and parsed.port in (None, 443) and not parsed.path and not parsed.query and not parsed.fragment
                and domain_matches(parsed.hostname or "", domains)
            )
        except ValueError:
            continue
        if not valid or not isinstance(origin.get("localStorage", []), list):
            continue
        items = [
            item for item in origin.get("localStorage", [])
            if isinstance(item, dict)
            and isinstance(item.get("name"), str)
            and isinstance(item.get("value"), str)
        ]
        origins.append({"origin": origin["origin"], "localStorage": items})
    return {"cookies": _valid_cookies(state.get("cookies", []), domains), "origins": origins}


def _write_state(path: Path, state: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    temporary = Path(temporary)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(state, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


class CarsiAuth:
    """Use the browser profile normally; snapshots are an explicit recovery option."""

    STATE_FILE = Path(os.environ.get(
        "SCHOLAR_STATE_FILE", str(Path(__file__).parent.parent / ".carsi_state.json"),
    ))

    def __init__(self):
        self.browser: Browser | None = None
        self.context = None
        self._playwright = None
        self._browser_process: subprocess.Popen | None = None
        self._state_lock = asyncio.Lock()

    def is_connected(self) -> bool:
        return bool(self.browser and self.browser.is_connected() and self.context is not None)

    async def healthy(self) -> bool:
        if not self.is_connected():
            return False
        try:
            await asyncio.wait_for(self.context.cookies(), timeout=5)
            return True
        except Exception:
            return False

    async def start(self, *, launch_if_missing: bool = True):
        parsed = urlsplit(CDP_URL)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise RuntimeError("CHROME_CDP_URL must be an HTTP(S) CDP endpoint.")
        if not await asyncio.to_thread(_is_cdp_available):
            if not launch_if_missing:
                raise ToolError("DISCONNECTED", "The configured browser is not running. No browser was launched.")
            if parsed.hostname not in ("localhost", "127.0.0.1", "::1"):
                raise RuntimeError("Remote CDP is unavailable; no local browser was launched.")
            await self._launch_browser()
        try:
            self._playwright = await async_playwright().start()
            for attempt in range(3):
                try:
                    self.browser = await self._playwright.chromium.connect_over_cdp(CDP_URL, timeout=10000)
                    break
                except Exception:
                    if attempt == 2:
                        raise RuntimeError("Cannot connect to Chrome/Edge CDP. Check the browser and CDP endpoint.") from None
                    await asyncio.sleep(1)
            if not self.browser or not self.browser.contexts:
                raise RuntimeError("CDP has no persistent browser context.")
            self.context = self.browser.contexts[0]
            log.info("[CDP] Connected; existing browser storage was preserved")
            return self
        except BaseException:
            await self.stop()
            raise

    async def _launch_browser(self):
        browser_path = _find_browser()
        if not browser_path:
            raise RuntimeError(
                "找不到 Chrome/Edge 浏览器。请安装 Chrome 或 Edge，或设置 CHROME_PATH 环境变量。"
            )

        browser_name = "Edge" if "edge" in browser_path.lower() else "Chrome"
        log.info(f"[CDP] 自动启动 {browser_name}...")
        _CDP_PROFILE.mkdir(parents=True, exist_ok=True)

        parsed = urlsplit(CDP_URL)
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        cmd = [
            browser_path,
            f"--remote-debugging-port={port}",
            f"--user-data-dir={_CDP_PROFILE}",
        ]

        try:
            self._browser_process = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            log.info(f"[CDP] {browser_name} 已启动 (PID={self._browser_process.pid})")
            for _ in range(20):
                if await asyncio.to_thread(_is_cdp_available):
                    return
                await asyncio.sleep(0.25)
            raise RuntimeError("Browser CDP did not become available. Check the configured port/profile.")
        except Exception as e:
            raise RuntimeError(f"启动 {browser_name} 失败: {e}")

    async def save_state(self) -> bool:
        if not self.is_connected():
            return False
        async with self._state_lock:
            try:
                state = _filter_state(await self.context.storage_state(), session_domains())
                _write_state(self.STATE_FILE, state)
                log.info("[CDP] Saved scoped session snapshot (%d cookies)", len(state["cookies"]))
                return True
            except Exception as error:
                log.warning("[CDP] Session snapshot was not saved (%s)", type(error).__name__)
                return False

    async def restore_state(self, db: str) -> int:
        """Never mix a saved snapshot into an existing site session."""
        domains = session_domains(db)
        if not self.is_connected():
            raise ToolError("DISCONNECTED", "Connect the browser before restoring a session.")
        async with self._state_lock:
            current_state = await self.context.storage_state(indexed_db=True)
            current = _filter_state(current_state, domains)
            scoped_origins = {origin["origin"] for origin in current["origins"]}
            has_indexed_db = any(
                isinstance(origin, dict) and origin.get("origin") in scoped_origins and origin.get("indexedDB")
                for origin in current_state.get("origins", [])
            )
            if current["cookies"] or any(origin["localStorage"] for origin in current["origins"]) or has_indexed_db:
                raise ToolError(
                    "SESSION_EXISTS",
                    "This database already has browser storage. It was not overwritten. "
                    "Snapshot recovery requires an empty profile; clear_session also deletes the selected backup.",
                )
            try:
                state = json.loads(self.STATE_FILE.read_text(encoding="utf-8"))
                if not isinstance(state, dict):
                    raise ValueError("Invalid snapshot")
                state = _filter_state(state, domains)
            except (OSError, ValueError, TypeError):
                raise ToolError("SNAPSHOT_UNAVAILABLE", "No readable session snapshot is available.") from None
            if not state["cookies"] and not state["origins"]:
                raise ToolError("SNAPSHOT_EMPTY", "No unexpired session data is available for this database.")
            await self.context.add_cookies(state["cookies"])
            for origin in state["origins"]:
                if not origin["localStorage"]:
                    continue
                page = await self.context.new_page()
                try:
                    await page.goto(origin["origin"], wait_until="domcontentloaded", timeout=15000)
                    current_url = urlsplit(page.url)
                    if f"{current_url.scheme}://{current_url.netloc}" != origin["origin"]:
                        continue
                    await page.evaluate(
                        "(items) => { for (const {name, value} of items) "
                        "{ if (localStorage.getItem(name) === null) localStorage.setItem(name, value); } }",
                        origin["localStorage"],
                    )
                finally:
                    await page.close()
            return len(state["cookies"])

    async def clear_state(self, db: str):
        """Clear one publisher's storage, not unrelated sites or university SSO."""
        domains = session_domains(db)
        if not self.is_connected():
            raise ToolError("DISCONNECTED", "Connect the browser before clearing a session.")
        async with self._state_lock:
            state = _filter_state(await self.context.storage_state(indexed_db=True), domains)
            origins = {item["origin"] for item in state["origins"]}
            origins.update(
                f"{urlsplit(page.url).scheme}://{urlsplit(page.url).netloc}"
                for page in self.context.pages if database_url(db, page.url)
            )
            anchor = next(
                (page for page in self.context.pages if not page.is_closed() and database_url(db, page.url)),
                None,
            )
            temporary = None
            cdp = None
            try:
                if anchor is None:
                    temporary = anchor = await self.context.new_page()
                # Storage commands need a target session to select the right storage partition.
                cdp = await self.context.new_cdp_session(anchor)
                for origin in origins:
                    await cdp.send("Storage.clearDataForOrigin", {
                        "origin": origin, "storageTypes": "local_storage,indexeddb,cache_storage,service_workers",
                    })
                for cookie in state["cookies"]:
                    await self.context.clear_cookies(
                        name=cookie["name"], domain=cookie["domain"], path=cookie["path"],
                    )
                for page in self.context.pages:
                    if database_url(db, page.url) and not page.is_closed():
                        await page.evaluate("() => sessionStorage.clear()")
            finally:
                try:
                    if cdp:
                        await cdp.detach()
                finally:
                    if temporary:
                        await temporary.close()
            if self.STATE_FILE.exists():
                try:
                    snapshot = json.loads(self.STATE_FILE.read_text(encoding="utf-8"))
                    other_domains = tuple(d for d in session_domains() if d not in domains)
                    _write_state(self.STATE_FILE, _filter_state(snapshot, other_domains))
                except (ValueError, TypeError):
                    raise ToolError("INVALID_SNAPSHOT", "Browser storage cleared, but the malformed snapshot was preserved.") from None

    async def stop(self):
        """Disconnect without terminating any browser or clearing browser storage."""
        playwright = self._playwright
        self._playwright = None
        self.browser = None
        self.context = None
        self._browser_process = None
        if playwright:
            await playwright.stop()
