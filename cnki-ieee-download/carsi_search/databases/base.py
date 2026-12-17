"""
Base class for database adapters.
"""

from playwright.async_api import Page

from ..auth import AuthState, login_url, probe_auth
from ..errors import ToolError


class BaseAdapter:
    name: str = "base"
    home_url: str = ""

    def __init__(self, page: Page):
        self.page = page

    async def search(self, query: str, **kwargs) -> dict:
        raise NotImplementedError

    async def detail(self, url: str, **kwargs) -> dict:
        raise NotImplementedError

    async def _navigate(self, url: str, timeout: int = 30000):
        await self.page.goto(url, wait_until="domcontentloaded", timeout=timeout)
        status = await probe_auth(self.name, self.page)
        if status.state == AuthState.CHALLENGE:
            raise ToolError("CHALLENGE_REQUIRED", "Complete browser verification, then retry.", action="complete_browser_verification")
        if login_url(self.page.url):
            raise ToolError("AUTH_REQUIRED", "Sign in manually in the browser, then retry.", action="login")

    @staticmethod
    def _page_number(kwargs) -> int:
        page = kwargs.get("page", 1)
        if type(page) is not int or page < 1:
            raise ToolError("INVALID_ARGUMENT", "page must be a positive integer.")
        return page
