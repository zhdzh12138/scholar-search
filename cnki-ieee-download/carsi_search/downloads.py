"""PDF storage and event-correlated CDP downloads."""

import asyncio
import io
import os
import re
import shutil
from pathlib import Path
from uuid import uuid4

from .errors import ToolError


def downloads_directory() -> Path:
    path = Path(os.environ.get("SCHOLAR_DOWNLOAD_DIR", str(Path.cwd() / "downloads"))).resolve()
    path.mkdir(parents=True, exist_ok=True)
    return path


def safe_stem(title: str) -> str:
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", title).strip().rstrip(". ")
    if stem.lower().endswith(".pdf"):
        stem = stem[:-4]
    stem = stem[:80].rstrip(". ") or "paper"
    if re.fullmatch(r"(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?", stem, re.IGNORECASE):
        stem = "_" + stem
    return stem


def resolve_download_target(
    save_dir: str | None = None,
    output_path: str | None = None,
) -> tuple[Path | None, str | None]:
    """Validate optional save_dir / output_path and resolve to (directory, filename_stem)."""
    if save_dir is not None and output_path is not None:
        raise ToolError("INVALID_ARGUMENT", "Specify either save_dir or output_path, not both.")
    if save_dir is not None:
        if not isinstance(save_dir, str) or not save_dir.strip() or "\x00" in save_dir:
            raise ToolError("INVALID_ARGUMENT", "save_dir must be a nonempty path string.")
        directory = Path(save_dir.strip()).expanduser().resolve()
        if directory.exists() and not directory.is_dir():
            raise ToolError("INVALID_ARGUMENT", "save_dir must be a directory path, not an existing file.")
        return directory, None
    if output_path is not None:
        if not isinstance(output_path, str) or not output_path.strip() or "\x00" in output_path:
            raise ToolError("INVALID_ARGUMENT", "output_path must be a nonempty path string.")
        target = Path(output_path.strip()).expanduser().resolve()
        if target.exists() and target.is_dir():
            raise ToolError("INVALID_ARGUMENT", "output_path must be a file path, not an existing directory. Use save_dir instead.")
        if target.parent.exists() and not target.parent.is_dir():
            raise ToolError("INVALID_ARGUMENT", "output_path parent path is not a directory.")
        return target.parent, safe_stem(target.name)
    return None, None


def _save_stream(stream, title: str, directory: Path) -> Path:
    if stream.read(5) != b"%PDF-":
        raise ToolError(
            "INVALID_PDF",
            "The server did not return a PDF. Check article access or sign-in in the browser.",
            action="check_article_access",
        )
    stream.seek(0)
    directory.mkdir(parents=True, exist_ok=True)
    stem = safe_stem(title)
    for index in range(10000):
        suffix = f" ({index + 1})" if index else ""
        target = directory / f"{stem}{suffix}.pdf"
        try:
            output = target.open("xb")
        except FileExistsError:
            continue
        try:
            with output:
                shutil.copyfileobj(stream, output)
            return target
        except BaseException:
            target.unlink(missing_ok=True)
            raise
    raise ToolError("FILENAME_CONFLICT", "Too many downloads share this filename.")


def save_pdf(data: bytes, title: str, directory: Path | None = None) -> Path:
    return _save_stream(io.BytesIO(data), title, directory or downloads_directory())


async def download_via_cdp(page, trigger, title: str, *, directory: Path | None = None, timeout: float = 90) -> Path:
    """Accept only a download from this page/its popup and its matching CDP GUID.

    Unrelated files, including downloads redirected by the browser-wide setting,
    are never scanned, renamed, or removed. A navigation trigger may alternatively
    return PDF bytes fetched from an inline viewer.
    """
    directory = directory or downloads_directory()
    staging = directory / ".pending" / uuid4().hex
    staging.mkdir(parents=True)
    browser = page.context.browser
    if browser is None:
        raise ToolError("DISCONNECTED", "The browser is no longer connected.")
    cdp = await browser.new_browser_cdp_session()
    changed = asyncio.Event()
    owned_download = asyncio.get_running_loop().create_future()
    starts = {}
    progress = {}
    watched = []
    tasks = set()
    matched_guid = None
    configured = False
    completed = False

    async def accept_download(download):
        candidate = download.page
        visited = set()
        while candidate and candidate not in visited:
            if candidate == page:
                if not owned_download.done():
                    owned_download.set_result(download)
                return
            visited.add(candidate)
            candidate = await candidate.opener()

    def on_download(download):
        task = asyncio.create_task(accept_download(download))
        tasks.add(task)

    def watch_page(candidate):
        if candidate not in watched:
            candidate.on("download", on_download)
            watched.append(candidate)

    def on_begin(event):
        starts[event["guid"]] = event
        changed.set()

    def on_progress(event):
        progress[event["guid"]] = event
        changed.set()

    async def wait_for_download():
        nonlocal matched_guid
        download = await owned_download
        while True:
            changed.clear()
            candidates = [
                event for event in starts.values()
                if event.get("url") == download.url
                and event.get("suggestedFilename") == download.suggested_filename
            ]
            if len(candidates) > 1:
                raise ToolError("AMBIGUOUS_DOWNLOAD", "Concurrent matching downloads were detected; no file was selected.")
            if candidates:
                guid = candidates[0]["guid"]
                if not re.fullmatch(r"[A-Za-z0-9_-]+", guid):
                    raise ToolError("INVALID_DOWNLOAD_ID", "The browser returned an invalid download identifier.")
                matched_guid = guid
                state = progress.get(guid, {}).get("state")
                if state == "canceled":
                    raise ToolError("DOWNLOAD_CANCELED", "The browser canceled the download.")
                if state == "completed":
                    return staging / guid, download.suggested_filename
            await changed.wait()

    try:
        watch_page(page)
        page.context.on("page", watch_page)
        cdp.on("Browser.downloadWillBegin", on_begin)
        cdp.on("Browser.downloadProgress", on_progress)
        await cdp.send("Browser.setDownloadBehavior", {
            "behavior": "allowAndName",
            "downloadPath": str(staging.resolve()),
            "eventsEnabled": True,
        })
        configured = True

        async def run():
            inline = await trigger()
            if isinstance(inline, bytes):
                return inline, ""
            return await wait_for_download()

        source, suggested = await asyncio.wait_for(run(), timeout=timeout)
        completed = True
        if isinstance(source, bytes):
            return save_pdf(source, title, directory)
        if source.is_symlink() or not source.is_file():
            raise ToolError("DOWNLOAD_FILE_MISSING", "The completed browser download is not available on this machine.")
        with source.open("rb") as stream:
            target = _save_stream(stream, title or suggested, directory)
        source.unlink()
        return target
    except asyncio.TimeoutError:
        raise ToolError(
            "DOWNLOAD_TIMEOUT",
            "The download did not complete. Check the browser for sign-in or verification, then retry.",
            action="check_browser",
        ) from None
    finally:
        page.context.remove_listener("page", watch_page)
        for candidate in watched:
            candidate.remove_listener("download", on_download)
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if not owned_download.done():
            owned_download.cancel()
        try:
            if matched_guid and not completed:
                await cdp.send("Browser.cancelDownload", {"guid": matched_guid})
        except Exception:
            pass
        try:
            if configured:
                await cdp.send("Browser.setDownloadBehavior", {"behavior": "default"})
        except Exception:
            pass
        finally:
            try:
                await cdp.detach()
            except Exception:
                pass
        # Only remove an empty directory, never recurse over browser-created files.
        try:
            staging.rmdir()
        except OSError:
            pass
