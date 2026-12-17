"""Opt-in, sequential live checks through a fresh copy of the MCP server.

Reuses an already-running browser. Never submits credentials, restores cookies,
or clears sessions. Run while no other client is operating the same browser.
"""

import argparse
import asyncio
import json
import sys
from datetime import datetime
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parents[1]


async def check(args):
    directory = ROOT / "logs" / f"live-acceptance-{datetime.now():%Y-%m-%d}"
    directory.mkdir(parents=True, exist_ok=True)
    parameters = StdioServerParameters(
        command=sys.executable,
        args=["-B", str(ROOT / "cnki-ieee-download/server.py")],
        cwd=str(ROOT),
        env={
            "SCHOLAR_LOG_FILE": str(directory / "source-mcp.log"),
            "SCHOLAR_STATE_FILE": str(directory / ".carsi_state.validation.json"),
            "SCHOLAR_DOWNLOAD_DIR": str(ROOT / "downloads"),
        },
    )
    async with stdio_client(parameters) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            diagnosis = await session.call_tool(
                "diagnose_login", {"database": args.database, "observation_seconds": 2},
            )
            result = diagnosis
            if args.action != "diagnose" and not diagnosis.isError:
                if args.action == "search":
                    arguments = {"query": args.query, "page": args.page}
                else:
                    arguments = {"url": args.url}
                result = await session.call_tool(f"{args.database}_{args.action}", arguments)
            record = {
                "checked_at": datetime.now().astimezone().isoformat(),
                "source": "fresh_source_mcp",
                "database": args.database, "action": args.action,
                "is_error": result.isError, "result": result.structuredContent,
            }
            output = directory / f"{datetime.now():%H%M%S-%f}-{args.database}-{args.action}.json"
            output.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
            summary = dict(result.structuredContent or {})
            if "papers" in summary:
                summary["paper_count"] = len(summary["papers"])
                summary["papers"] = summary["papers"][:3]
            print(json.dumps({"record": str(output), **summary}, ensure_ascii=True, indent=2))
            return 1 if result.isError else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("diagnose", "search", "detail", "download"))
    parser.add_argument("database", choices=("ieee", "cnki", "sciencedirect"))
    parser.add_argument("--query")
    parser.add_argument("--page", type=int, default=1)
    parser.add_argument("--url")
    args = parser.parse_args()
    if args.action == "search" and not args.query:
        parser.error("search requires --query")
    if args.action in ("detail", "download") and not args.url:
        parser.error("detail/download requires --url")
    return asyncio.run(asyncio.wait_for(check(args), timeout=150))


if __name__ == "__main__":
    raise SystemExit(main())
