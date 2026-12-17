import asyncio
import sys
import unittest

from support import ROOT, temporary_directory
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


class ProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def test_stdio_search_and_detail_payloads_survive_structured_only_clients(self):
        directory = temporary_directory(self)
        parameters = StdioServerParameters(
            command=sys.executable,
            args=["-B", str(ROOT / "tests/mcp_payload_fixture.py")],
            cwd=str(directory),
            env={"SCHOLAR_LOG_FILE": str(directory / "server.log")},
        )

        async def exercise():
            async with stdio_client(parameters) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    for db, url in (
                        ("ieee", "https://ieeexplore.ieee.org/document/123"),
                        ("sciencedirect", "https://www.sciencedirect.com/science/article/pii/TEST"),
                        ("cnki", "https://kns.cnki.net/kcms2/article/abstract?filename=TEST"),
                    ):
                        result = await session.call_tool(f"{db}_search", {"query": "synthetic"})
                        self.assertFalse(result.isError)
                        self.assertEqual(result.structuredContent["papers"][0]["title"], "Synthetic protocol paper")
                        self.assertEqual(result.structuredContent["total"], "1")
                        detail = await session.call_tool(f"{db}_detail", {"url": url})
                        self.assertFalse(detail.isError)
                        self.assertEqual(detail.structuredContent["paper"]["doi"], "10.0/synthetic")
                        self.assertEqual(detail.structuredContent["url"], url)
                    disconnected = await session.call_tool("disconnect", {})
                    self.assertTrue(disconnected.structuredContent["message"])

        await asyncio.wait_for(exercise(), timeout=20)

    async def test_stdio_initialize_tools_status_and_validation(self):
        directory = temporary_directory(self)
        parameters = StdioServerParameters(
            command=sys.executable,
            args=["-B", str(ROOT / "cnki-ieee-download/server.py")],
            cwd=str(directory),
            env={"SCHOLAR_LOG_FILE": str(directory / "server.log")},
        )

        async def exercise():
            async with stdio_client(parameters) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    tools = await session.list_tools()
                    names = {tool.name for tool in tools.tools}
                    self.assertEqual(len(tools.tools), 20)
                    self.assertIn("diagnose_login", names)
                    self.assertIn("ieee_batch_download", names)
                    self.assertIn("cnki_batch_download", names)
                    status = await session.call_tool("status", {})
                    self.assertFalse(status.isError)
                    self.assertFalse(status.structuredContent["connected"])
                    unknown = await session.call_tool("not_a_tool", {})
                    self.assertTrue(unknown.isError)
                    self.assertEqual(unknown.structuredContent["code"], "UNKNOWN_TOOL")
                    invalid = await session.call_tool("ieee_search", {"query": "x", "page": 0})
                    self.assertTrue(invalid.isError)
                    unconfirmed = await session.call_tool("clear_session", {"database": "cnki", "confirm": False})
                    self.assertTrue(unconfirmed.isError)

        await asyncio.wait_for(exercise(), timeout=20)


if __name__ == "__main__":
    unittest.main()
