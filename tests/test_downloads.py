import asyncio
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from support import temporary_directory
from carsi_search.downloads import download_via_cdp, resolve_download_target, safe_stem, save_pdf
from carsi_search.errors import ToolError

PDF = b"%PDF-1.4\nsynthetic fixture\n%%EOF\n"


class Emitter:
    def __init__(self):
        self.listeners = {}

    def on(self, event, callback):
        self.listeners.setdefault(event, []).append(callback)

    def remove_listener(self, event, callback):
        if callback in self.listeners.get(event, []):
            self.listeners[event].remove(callback)

    def emit(self, event, value):
        for callback in list(self.listeners.get(event, [])):
            callback(value)


class FakePage(Emitter):
    def __init__(self, context, opener=None):
        super().__init__()
        self.context = context
        self.opener = AsyncMock(return_value=opener)


class DownloadTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = temporary_directory(self)
        self.cdp = Emitter()
        self.cdp.send = AsyncMock(side_effect=self.send)
        self.cdp.detach = AsyncMock()
        self.context = Emitter()
        self.context.browser = SimpleNamespace(new_browser_cdp_session=AsyncMock(return_value=self.cdp))
        self.page = FakePage(self.context)
        self.staging = None

    async def send(self, method, params):
        if method == "Browser.setDownloadBehavior" and "downloadPath" in params:
            self.staging = Path(params["downloadPath"])

    def emit_download(self, page=None, guid="owned-guid", data=PDF, state="completed", url=None):
        page = page or self.page
        url = url or "https://kns.cnki.net/test.pdf"
        if data is not None:
            (self.staging / guid).write_bytes(data)
        self.cdp.emit("Browser.downloadWillBegin", {
            "guid": guid, "url": url, "suggestedFilename": "test.pdf",
        })
        self.cdp.emit("Browser.downloadProgress", {"guid": guid, "state": state})
        page.emit("download", SimpleNamespace(page=page, url=url, suggested_filename="test.pdf"))

    async def capture(self, trigger, **kwargs):
        return await download_via_cdp(self.page, trigger, "Article", directory=self.directory, timeout=0.2, **kwargs)

    async def test_owned_download_is_saved_after_completion(self):
        async def trigger():
            self.emit_download()
        target = await self.capture(trigger)
        self.assertEqual(target.read_bytes(), PDF)
        self.assertEqual(target.name, "Article.pdf")
        self.cdp.detach.assert_awaited_once()
        self.assertEqual(self.context.listeners["page"], [])

    async def test_inline_pdf_bytes_use_same_safe_storage(self):
        async def trigger():
            return PDF
        target = await self.capture(trigger)
        self.assertEqual(target.read_bytes(), PDF)
        self.cdp.detach.assert_awaited_once()

    async def test_unrelated_new_file_is_never_deleted_or_renamed(self):
        unrelated = self.directory / "notes.txt"
        async def trigger():
            unrelated.write_text("private notes", encoding="utf-8")
            (self.staging / "other-download").write_text("unrelated", encoding="utf-8")
            self.cdp.emit("Browser.downloadWillBegin", {
                "guid": "other-download", "url": "https://unrelated.invalid/file", "suggestedFilename": "notes.txt",
            })
            self.emit_download()
        await self.capture(trigger)
        self.assertEqual(unrelated.read_text(encoding="utf-8"), "private notes")
        self.assertEqual((self.staging / "other-download").read_text(encoding="utf-8"), "unrelated")

    async def test_unrelated_page_does_not_satisfy_download(self):
        unrelated = FakePage(self.context)
        async def trigger():
            self.context.emit("page", unrelated)
            self.emit_download(unrelated, guid="unrelated-guid")
        with self.assertRaises(ToolError) as raised:
            await self.capture(trigger)
        self.assertEqual(raised.exception.code, "DOWNLOAD_TIMEOUT")
        self.assertTrue((self.staging / "unrelated-guid").exists())
        self.assertEqual(list(self.directory.glob("*.pdf")), [])

    async def test_popup_download_is_correlated(self):
        popup = FakePage(self.context, opener=self.page)
        async def trigger():
            self.context.emit("page", popup)
            self.emit_download(popup)
        target = await self.capture(trigger)
        self.assertEqual(target.read_bytes(), PDF)

    async def test_ambiguous_guids_do_not_select_any_file(self):
        async def trigger():
            self.emit_download(guid="one")
            self.emit_download(guid="two")
        with self.assertRaises(ToolError) as raised:
            await self.capture(trigger)
        self.assertEqual(raised.exception.code, "AMBIGUOUS_DOWNLOAD")
        self.assertEqual(list(self.directory.glob("*.pdf")), [])
        self.assertTrue((self.staging / "one").exists())
        self.assertTrue((self.staging / "two").exists())

    async def test_invalid_pdf_is_preserved_for_diagnosis(self):
        async def trigger():
            self.emit_download(data=b"<html>private account info</html>")
        with self.assertRaises(ToolError) as raised:
            await self.capture(trigger)
        self.assertEqual(raised.exception.code, "INVALID_PDF")
        self.assertNotIn("private account info", str(raised.exception))
        self.assertTrue((self.staging / "owned-guid").exists())

    async def test_canceled_download_is_not_success(self):
        async def trigger():
            self.emit_download(state="canceled", data=None)
        with self.assertRaises(ToolError) as raised:
            await self.capture(trigger)
        self.assertEqual(raised.exception.code, "DOWNLOAD_CANCELED")

    async def test_trigger_error_still_restores_behavior_and_detaches(self):
        async def trigger():
            raise RuntimeError("click failed")
        with self.assertRaises(RuntimeError):
            await self.capture(trigger)
        self.cdp.send.assert_any_await("Browser.setDownloadBehavior", {"behavior": "default"})
        self.cdp.detach.assert_awaited_once()

    async def test_completion_does_not_use_other_file_when_guid_is_missing(self):
        async def trigger():
            (self.staging / "different-file").write_bytes(PDF)
            self.emit_download(data=None)
        with self.assertRaises(ToolError) as raised:
            await self.capture(trigger)
        self.assertEqual(raised.exception.code, "DOWNLOAD_FILE_MISSING")
        self.assertTrue((self.staging / "different-file").exists())

    def test_same_title_never_overwrites(self):
        one = save_pdf(PDF, "same", self.directory)
        two = save_pdf(PDF + b"second", "same", self.directory)
        self.assertNotEqual(one, two)
        self.assertEqual(one.read_bytes(), PDF)
        self.assertEqual(two.read_bytes(), PDF + b"second")

    def test_safe_filenames(self):
        self.assertEqual(safe_stem("CON"), "_CON")
        self.assertEqual(safe_stem(".. /"), "paper")
        self.assertEqual(safe_stem("test.pdf"), "test")
        self.assertNotIn("\x00", safe_stem("test\x00"))
        self.assertLessEqual(len(safe_stem("a" * 200)), 80)

    def test_invalid_bytes_create_no_pdf(self):
        with self.assertRaises(ToolError):
            save_pdf(b"login page", "invalid", self.directory)
        self.assertEqual(list(self.directory.glob("*.pdf")), [])

    def test_resolve_download_target_save_dir_and_output_path(self):
        nested = self.directory / "sub" / "papers"
        target_dir, stem = resolve_download_target(save_dir=str(nested))
        self.assertEqual(target_dir, nested.resolve())
        self.assertIsNone(stem)

        saved = save_pdf(PDF, "Custom Paper", directory=target_dir)
        self.assertEqual(saved.parent, nested.resolve())
        self.assertEqual(saved.read_bytes(), PDF)

        out_file = self.directory / "custom" / "My:Paper?.pdf"
        out_dir, out_stem = resolve_download_target(output_path=str(out_file))
        self.assertEqual(out_dir, out_file.parent.resolve())
        self.assertEqual(out_stem, "MyPaper")

        with self.assertRaises(ToolError) as raised:
            resolve_download_target(save_dir=str(nested), output_path=str(out_file))
        self.assertEqual(raised.exception.code, "INVALID_ARGUMENT")

        with self.assertRaises(ToolError) as raised_empty:
            resolve_download_target(save_dir="   ")
        self.assertEqual(raised_empty.exception.code, "INVALID_ARGUMENT")

        existing_file = self.directory / "file.txt"
        existing_file.write_text("x", encoding="utf-8")
        with self.assertRaises(ToolError) as raised_file:
            resolve_download_target(save_dir=str(existing_file))
        self.assertEqual(raised_file.exception.code, "INVALID_ARGUMENT")

        with self.assertRaises(ToolError) as raised_dir:
            resolve_download_target(output_path=str(self.directory))
        self.assertEqual(raised_dir.exception.code, "INVALID_ARGUMENT")


if __name__ == "__main__":
    unittest.main()
