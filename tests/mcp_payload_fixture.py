"""Offline stdio fixture exercising production search/detail result handlers."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import support
import server


async def main():
    paper = {
        "title": "Synthetic protocol paper",
        "url": "https://ieeexplore.ieee.org/document/123",
        "authors": ["Test Author"],
        "doi": "10.0/synthetic",
    }
    adapter = SimpleNamespace(
        search=AsyncMock(return_value={"success": True, "papers": [paper], "total": "1", "page": 1}),
        detail=AsyncMock(return_value={"success": True, **paper}),
    )
    with patch.object(server, "_get_page", AsyncMock(return_value=object())), patch.object(
        server, "get_adapter", AsyncMock(return_value=adapter),
    ), patch.object(server, "CnkiAdapter", return_value=adapter), patch.object(
        server, "_ieee_api_search", AsyncMock(return_value={"success": True, "papers": [paper], "total": "1", "page": 1}),
    ), patch.object(
        server, "_ieee_api_detail", AsyncMock(return_value={"success": True, **paper}),
    ), patch.object(
        server, "_save_cookies", AsyncMock(return_value=True),
    ):
        await server.main()


if __name__ == "__main__":
    asyncio.run(main())
