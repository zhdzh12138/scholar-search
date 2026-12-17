#!/usr/bin/env python3
"""
学术论文搜索下载 MCP Server — IEEE / ScienceDirect / CNKI 统一入口。

通过 CDP 连接用户真实 Chrome/Edge，自动启动浏览器（如未运行）。
用户手动登录，优先复用浏览器会话；快照恢复须显式调用。

MCP tools (格式: {数据库}_{操作}):
  ieee_login / ieee_search / ieee_detail / ieee_download / ieee_batch_download
  sciencedirect_login / sciencedirect_search / sciencedirect_detail / sciencedirect_download
  cnki_login / cnki_search / cnki_detail / cnki_download / cnki_batch_download
  status / diagnose_login / logout / disconnect / clear_session / restore_session

添加新数据库: 编辑 registry.py + 在 databases/ 下创建适配器
"""

import asyncio
import base64
import binascii
import re
import sys
import time
from pathlib import Path
from typing import NoReturn
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).parent))

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, Tool, TextContent

from carsi_search.auth import AuthState, AuthStatus, login_url, probe_auth, probe_auth_from_context
from carsi_search.downloads import download_via_cdp, resolve_download_target, save_pdf
from carsi_search.engine import CarsiAuth, configure_logging, log
from carsi_search.errors import ToolError
from carsi_search.login import observe_login
from carsi_search.registry import database_url, list_dbs, get_db, get_adapter
from carsi_search.databases.cnki import CNKI_DOC_TYPES, CNKI_PAGE_SIZES, CnkiAdapter
from carsi_search.databases.ieee import (
    IEEE_CONTENT_TYPES,
    IEEE_SORT_TYPES,
    ieee_api_detail,
    ieee_api_key,
    ieee_api_search,
    ieee_http_download_pdf,
    ieee_official_detail,
    ieee_official_search,
    normalize_ieee_url,
)

from playwright.async_api import Error as PwError, TimeoutError as PwTimeoutError

app = Server("cnki-ieee-download")

_auth: CarsiAuth | None = None
_pages: dict = {}
DB_LIST = ", ".join(list_dbs())
# Navigation and CDP download behavior share one browser context.
_operation_lock = asyncio.Lock()
_connection_lock = asyncio.Lock()
_ieee_api_semaphore = asyncio.Semaphore(6)
LOGIN_SCHEMA = {
    "type": "object",
    "properties": {
        "restart": {
            "type": "boolean", "default": False,
            "description": "Explicitly restart this tab from the publisher home page. Preserves cookies; never submits credentials.",
        },
    },
    "additionalProperties": False,
}


# ══════════════════════════════════════════════════════════════════════
# Helper Functions
# ══════════════════════════════════════════════════════════════════════

async def _ensure_connection(*, launch_if_missing: bool = True) -> str | None:
    """Ensure CDP connection exists. Returns error message or None."""
    global _auth, _pages
    async with _connection_lock:
        if _auth and await _auth.healthy():
            return None
        if _auth:
            try:
                await _auth.stop()
            except Exception:
                pass
        _pages = {}
        _auth = CarsiAuth()
        try:
            await _auth.start(launch_if_missing=launch_if_missing)
            return None
        except Exception as error:
            log.warning("CDP connection failed (%s)", type(error).__name__)
            _auth = None
            return "无法连接浏览器，请检查 CDP 端口和浏览器配置。"


async def _recover_after_browser_error(name: str):
    """Evict broken cached pages and reset unhealthy CDP connections after a browser error."""
    global _auth, _pages
    for db_key, cached_page in list(_pages.items()):
        try:
            if cached_page is None or cached_page.is_closed() or name.startswith(f"{db_key}_"):
                _pages.pop(db_key, None)
        except Exception:
            _pages.pop(db_key, None)
    if _auth is not None:
        try:
            if not await _auth.healthy():
                await _auth.stop()
                _auth = None
                _pages = {}
        except Exception:
            try:
                await _auth.stop()
            except Exception:
                pass
            _auth = None
            _pages = {}


async def _existing_page(db: str):
    """Prefer a verified session, then preserve an existing authentication flow."""
    cached = _pages.get(db)
    candidates = []
    if cached and not cached.is_closed() and (
        database_url(db, cached.url) or login_url(cached.url) or cached.url == "about:blank"
    ):
        candidates.append(cached)
    for candidate in _auth.context.pages:
        if not candidate.is_closed() and database_url(db, candidate.url) and candidate not in candidates:
            candidates.append(candidate)
    for candidate in candidates:
        if not login_url(candidate.url):
            status = await probe_auth(db, candidate)
            if status.state == AuthState.AUTHENTICATED:
                return candidate
    return next(
        (candidate for candidate in candidates if login_url(candidate.url)),
        candidates[0] if candidates else None,
    )


async def _ensure_page(db: str):
    """Get or create a page for the database. Returns (page, error_or_None)."""
    err = await _ensure_connection()
    if err:
        return None, err

    ctx = _auth.context
    if not ctx:
        return None, "CDP 连接已断开"

    page = await _existing_page(db)

    if not page:
        page = await ctx.new_page()

    _pages[db] = page
    return page, None


async def _get_page(db: str, *, for_login: bool = False):
    page, error = await _ensure_page(db)
    if error or page is None:
        raise ToolError("DISCONNECTED", error or "无法获取数据库页面。", action="check_browser")
    if login_url(page.url) and not for_login:
        raise ToolError(
            "AUTH_IN_PROGRESS", "机构认证页面仍在进行中，未用搜索或下载覆盖该页面。请先完成登录或运行 diagnose_login。",
            action="complete_institution_login",
        )
    return page


def _need_login_response(db: str) -> NoReturn:
    """Create standardized login-required response with action prompt."""
    db_config = get_db(db)
    label = db_config["label"] if db_config else db
    home = db_config["home_url"] if db_config else ""

    guides = {
        "cnki": (
            "1. 打开已启动的 Chrome/Edge 浏览器\n"
            "2. 访问 https://kns.cnki.net\n"
            "3. 点击「机构登录」→「校外访问」\n"
            "4. 选择学校并完成认证"
        ),
        "sciencedirect": (
            "1. 打开已启动的 Chrome/Edge 浏览器\n"
            "2. 访问 https://www.sciencedirect.com\n"
            "3. 点击 Sign in → Sign in via your institution\n"
            "4. 完成机构认证"
        ),
        "ieee": (
            "1. 打开已启动的 Chrome/Edge 浏览器\n"
            f"2. 访问 {home}\n"
            "3. 点击 Institutional Sign In\n"
            "4. 完成机构认证"
        ),
    }
    steps = guides.get(db, guides["ieee"])

    raise ToolError(
        "AUTH_REQUIRED",
        f"需要登录 {label}。\n\n{steps}\n\n完成后重试当前操作。",
        action="login",
    )


def _need_action_response(db: str, action: str) -> NoReturn:
    """Create standardized action-required response (Cloudflare, captcha)."""
    db_config = get_db(db)
    label = db_config["label"] if db_config else db
    raise ToolError(
        "CHALLENGE_REQUIRED",
        f"{label} {action}\n请在浏览器中手动完成验证，然后重试当前操作。",
        action="complete_browser_verification",
    )


def _require_authenticated(db: str, status: AuthStatus):
    if status.state == AuthState.AUTHENTICATED:
        return
    if status.state == AuthState.CHALLENGE:
        _need_action_response(db, "需要人工验证。")
    if status.state == AuthState.REDIRECT_LOOP:
        raise ToolError(
            "AUTH_REDIRECT_LOOP",
            "检测到认证页面反复跳转；工具没有提交表单，也没有清理 Cookie。"
            "可显式调用该站点的 login(restart=true) 从主页重新开始，再手动选择机构；若仍循环，请联系机构或站点支持。",
            action="restart_login",
        )
    if status.state in (AuthState.UNAUTHENTICATED, AuthState.EXPIRED):
        _need_login_response(db)
    raise ToolError(
        "DISCONNECTED" if status.state == AuthState.DISCONNECTED else "AUTH_UNKNOWN",
        status.reason,
        action="check_browser",
    )


def _check_result(db: str, result: dict, operation: str):
    if result.get("success"):
        return
    error = str(result.get("error") or "").strip() or "unknown error"
    if error.startswith("captcha"):
        _need_action_response(db, "需要人工验证。")
    if error == "not_logged_in":
        _need_login_response(db)
    raise ToolError(f"{operation.upper()}_FAILED", f"{db} {operation} failed: {error}")


async def _save_cookies() -> bool:
    if _auth:
        try:
            return await _auth.save_state()
        except Exception as error:
            log.warning("Session snapshot failed (%s)", type(error).__name__)
    return False


async def _ieee_api_search(args: dict) -> dict:
    year_from = _parse_year(args.get("year_from"), "year_from") if args.get("year_from") is not None else None
    year_to = _parse_year(args.get("year_to"), "year_to") if args.get("year_to") is not None else None
    common_kwargs = {
        "page": args.get("page", 1),
        "page_size": args.get("page_size", 25),
        "year_from": year_from,
        "year_to": year_to,
        "content_type": args.get("content_type"),
        "sort_by": args.get("sort_by"),
        "author": args.get("author"),
        "publication_title": args.get("publication_title"),
        "affiliation": args.get("affiliation"),
        "open_access": args.get("open_access"),
    }
    has_key = bool(ieee_api_key())
    has_official_filters = any(
        args.get(k) is not None for k in ("author", "publication_title", "affiliation", "open_access")
    )
    async with _ieee_api_semaphore:
        if has_key and (args.get("sort_by") != "citations" or has_official_filters):
            official = await asyncio.to_thread(ieee_official_search, args["query"], **common_kwargs)
            if official.get("success"):
                return official
            log.warning("IEEE official API search fallback (%s)", official.get("error", "unknown"))
        return await asyncio.to_thread(ieee_api_search, args["query"], **common_kwargs)


async def _ieee_api_detail(url_or_id: str, *, include_bibtex: bool = True) -> dict:
    async with _ieee_api_semaphore:
        detail = await asyncio.to_thread(ieee_api_detail, url_or_id, include_bibtex=include_bibtex)
        if detail.get("success"):
            return detail
        if ieee_api_key():
            log.warning("IEEE keyless detail fallback to official API (%s)", detail.get("error", "unknown"))
            official = await asyncio.to_thread(
                ieee_official_detail, url_or_id, include_bibtex=include_bibtex,
            )
            if official.get("success"):
                return official
            log.warning("IEEE official API detail fallback (%s)", official.get("error", "unknown"))
        return detail


# ══════════════════════════════════════════════════════════════════════
# Tool Definitions
# ══════════════════════════════════════════════════════════════════════

@app.list_tools()
async def list_tools() -> list[Tool]:
    return [
        # ── IEEE ──
        Tool(
            name="ieee_login",
            description="Reuse Edge/Chrome and check IEEE access. Preserves in-progress SSO; restart=true explicitly restarts from the publisher home page.",
            inputSchema=LOGIN_SCHEMA,
        ),
        Tool(
            name="ieee_search",
            description=(
                "Search IEEE Xplore for papers with optional year range, content type, author, venue, affiliation, "
                "open-access, and sort filters. Uses official Metadata API v1 automatically when IEEE_API_KEY is set, "
                "falling back seamlessly to keyless endpoints. Public search does not require prior login."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search keywords"},
                    "page": {"type": "integer", "description": "Page number", "default": 1, "minimum": 1},
                    "page_size": {"type": "integer", "description": "Results per page (1-200 with IEEE_API_KEY, up to 100 on keyless fallback)", "default": 25, "minimum": 1, "maximum": 200},
                    "year_from": {"type": "integer", "description": "Start publication year (inclusive), e.g. 2020", "minimum": 1800, "maximum": 2100},
                    "year_to": {"type": "integer", "description": "End publication year (inclusive), e.g. 2025", "minimum": 1800, "maximum": 2100},
                    "content_type": {
                        "type": "string",
                        "enum": list(IEEE_CONTENT_TYPES.keys()),
                        "description": "Filter by publication type (default: all)",
                    },
                    "sort_by": {
                        "type": "string",
                        "enum": ["relevance", "newest", "oldest", "citations"],
                        "description": "Sort order (default: relevance)",
                    },
                    "author": {"type": "string", "description": "Optional author name filter"},
                    "publication_title": {"type": "string", "description": "Optional journal or conference publication title filter"},
                    "affiliation": {"type": "string", "description": "Optional author affiliation/institution filter"},
                    "open_access": {"type": "boolean", "description": "Optional Open Access filter (true for Open Access articles only)"},
                },
                "required": ["query"]
            }
        ),
        Tool(
            name="ieee_detail",
            description="Get structured paper metadata (venue, volume, issue, pages, DOI, BibTeX) from an IEEE Xplore paper URL, stamp URL, or numeric arnumber.",
            inputSchema={
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "IEEE paper detail URL, stamp/getPDF URL, or numeric arnumber"},
                },
                "required": ["url"]
            }
        ),
        Tool(
            name="ieee_download",
            description="Download a paper PDF from IEEE Xplore. Accepts detail URL, stamp.jsp, getPDF.jsp, direct PDF URL, or numeric arnumber. Saves to save_dir/output_path or default downloads/.",
            inputSchema={
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "IEEE paper detail URL, stamp/getPDF URL, or numeric arnumber"},
                    "title": {"type": "string", "description": "Paper title (used as filename)."},
                    "save_dir": {"type": "string", "description": "Optional target directory path (created automatically if missing)."},
                    "output_path": {"type": "string", "description": "Optional explicit target PDF file path (mutually exclusive with save_dir)."},
                },
                "required": ["url"]
            }
        ),
        Tool(
            name="ieee_batch_download",
            description="Download multiple IEEE Xplore paper PDFs sequentially on the server with per-item error isolation and summary.",
            inputSchema={
                "type": "object",
                "properties": {
                    "items": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 50,
                        "description": "List of IEEE papers to download.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "url": {"type": "string", "description": "IEEE paper detail URL, stamp/getPDF URL, or numeric arnumber"},
                                "title": {"type": "string", "description": "Optional paper title (used as filename)"},
                            },
                            "required": ["url"],
                        },
                    },
                    "save_dir": {"type": "string", "description": "Optional target directory path for all downloaded PDFs."},
                },
                "required": ["items"],
            },
        ),
        # ── ScienceDirect ──
        Tool(
            name="sciencedirect_login",
            description="Check ScienceDirect access and detect authentication loops. Preserves SSO; restart=true explicitly restarts from the home page without clearing cookies.",
            inputSchema=LOGIN_SCHEMA,
        ),
        Tool(
            name="sciencedirect_search",
            description="Search ScienceDirect for papers. Public search does not require prior login.",
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search keywords"},
                    "page": {"type": "integer", "description": "Page number", "default": 1, "minimum": 1},
                },
                "required": ["query"]
            }
        ),
        Tool(
            name="sciencedirect_detail",
            description="Get full paper metadata from a ScienceDirect article page.",
            inputSchema={
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "ScienceDirect article URL"},
                },
                "required": ["url"]
            }
        ),
        Tool(
            name="sciencedirect_download",
            description="Download a paper PDF from ScienceDirect. Cloudflare may require manual verification. Saves to save_dir/output_path or default downloads/.",
            inputSchema={
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "ScienceDirect article URL or pdfft URL"},
                    "title": {"type": "string", "description": "Paper title (used as filename)."},
                    "save_dir": {"type": "string", "description": "Optional target directory path (created automatically if missing)."},
                    "output_path": {"type": "string", "description": "Optional explicit target PDF file path (mutually exclusive with save_dir)."},
                },
                "required": ["url"]
            }
        ),
        # ── CNKI ──
        Tool(
            name="cnki_login",
            description="Check CNKI institutional access separately from personal sign-in. Reuses Edge/Chrome; credentials and verification remain manual.",
            inputSchema=LOGIN_SCHEMA,
        ),
        Tool(
            name="cnki_search",
            description=(
                "Search CNKI (中国知网) for papers. "
                "For basic search, only 'query' is needed. "
                "Optional filters (author, journal, year_start, year_end) trigger professional search (专业检索) "
                "using CNKI query syntax: SU%='topic' AND AU='author' AND LY='journal'. "
                "Supports doc_type (all/journal/thesis/doctoral/master/conference) and page_size (10/20/50)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search keywords (Chinese or English). Required."},
                    "author": {"type": "string", "description": "(Optional) Filter by author name"},
                    "journal": {"type": "string", "description": "(Optional) Filter by journal/source name"},
                    "year_start": {"type": "string", "description": "(Optional) Start year e.g. '2020'"},
                    "year_end": {"type": "string", "description": "(Optional) End year e.g. '2025'"},
                    "doc_type": {
                        "type": "string",
                        "enum": list(CNKI_DOC_TYPES.keys()),
                        "description": "(Optional) Filter by document type: all, journal, thesis, doctoral, master, conference",
                    },
                    "page": {"type": "integer", "description": "Page number (default 1)", "default": 1, "minimum": 1},
                    "page_size": {"type": "integer", "enum": list(CNKI_PAGE_SIZES), "default": 20, "description": "Results per page (10, 20, or 50)"},
                    "sort": {"type": "string", "enum": ["relevance", "date", "citations", "downloads"]},
                },
                "required": ["query"]
            }
        ),
        Tool(
            name="cnki_detail",
            description="Get full paper metadata (including volume/issue/pages, DOI, GB/T 7714, BibTeX) from a CNKI paper detail page.",
            inputSchema={
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "CNKI paper detail URL (contains kcms2/article/abstract)"},
                },
                "required": ["url"]
            }
        ),
        Tool(
            name="cnki_download",
            description="Download a CNKI PDF using the browser's access. CAJ-only articles are reported as unsupported. Saves to save_dir/output_path or default downloads/.",
            inputSchema={
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "CNKI paper detail URL"},
                    "title": {"type": "string", "description": "Optional paper title (used as filename)."},
                    "save_dir": {"type": "string", "description": "Optional target directory path (created automatically if missing)."},
                    "output_path": {"type": "string", "description": "Optional explicit target PDF file path (mutually exclusive with save_dir)."},
                },
                "required": ["url"]
            }
        ),
        Tool(
            name="cnki_batch_download",
            description="Download multiple CNKI paper PDFs sequentially on the server with per-item error isolation and summary.",
            inputSchema={
                "type": "object",
                "properties": {
                    "items": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 50,
                        "description": "List of CNKI papers to download.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "url": {"type": "string", "description": "CNKI paper detail URL"},
                                "title": {"type": "string", "description": "Optional paper title (used as filename)"},
                            },
                            "required": ["url"],
                        },
                    },
                    "save_dir": {"type": "string", "description": "Optional target directory path for all downloaded PDFs."},
                },
                "required": ["items"],
            },
        ),
        # ── Generic ──
        Tool(
            name="status",
            description="Check CDP connection status and database login states via open pages or browser cookies.",
            inputSchema={"type": "object", "properties": {}, "required": []}
        ),
        Tool(
            name="diagnose_login",
            description="Read-only login diagnostics on an existing browser: access signals, redacted navigation and network failures. Never launches, navigates, clears storage, or submits forms.",
            inputSchema={
                "type": "object",
                "properties": {
                    "database": {"type": "string", "enum": list_dbs()},
                    "observation_seconds": {"type": "integer", "minimum": 1, "maximum": 15, "default": 5},
                },
                "required": ["database"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="logout",
            description="Compatibility alias for disconnect. Preserves the browser and its login state; does not clear credentials.",
            inputSchema={"type": "object", "properties": {}, "required": []}
        ),
        Tool(
            name="disconnect",
            description="Save the scoped session snapshot and disconnect CDP without closing the browser or clearing credentials.",
            inputSchema={"type": "object", "properties": {}, "required": []},
        ),
        Tool(
            name="clear_session",
            description="Explicitly clear one database's browser storage and saved snapshot. Does not sign out university SSO. Requires user confirmation.",
            inputSchema={
                "type": "object",
                "properties": {
                    "database": {"type": "string", "enum": list_dbs()},
                    "confirm": {"type": "boolean", "const": True},
                },
                "required": ["database", "confirm"],
            },
        ),
        Tool(
            name="restore_session",
            description="Explicitly restore a saved snapshot into an empty database session. Never overwrites existing browser storage; requires user confirmation.",
            inputSchema={
                "type": "object",
                "properties": {
                    "database": {"type": "string", "enum": list_dbs()},
                    "confirm": {"type": "boolean", "const": True},
                },
                "required": ["database", "confirm"],
            },
        ),
    ]


# ══════════════════════════════════════════════════════════════════════
# Tool Dispatch
# ══════════════════════════════════════════════════════════════════════

def _parse_year(value: object, field: str) -> int:
    if type(value) is bool or not isinstance(value, (int, str)):
        raise ToolError("INVALID_ARGUMENT", f"{field} must be a four-digit year.")
    raw = str(value).strip()
    if not re.fullmatch(r"\d{4}", raw):
        raise ToolError("INVALID_ARGUMENT", f"{field} must be a four-digit year.")
    year = int(raw)
    if not 1800 <= year <= 2100:
        raise ToolError("INVALID_ARGUMENT", f"{field} must be between 1800 and 2100.")
    return year


def _validate_arguments(name: str, args: dict):
    if not isinstance(args, dict):
        raise ToolError("INVALID_ARGUMENT", "Tool arguments must be an object.")
    if name.endswith("_login") and name != "diagnose_login":
        if set(args) - {"restart"} or type(args.get("restart", False)) is not bool:
            raise ToolError("INVALID_ARGUMENT", "Login accepts only an optional boolean restart flag, never credentials.")
    if name == "diagnose_login":
        seconds = args.get("observation_seconds", 5)
        if args.get("database") not in list_dbs() or type(seconds) is not int or not 1 <= seconds <= 15:
            raise ToolError("INVALID_ARGUMENT", "Select a database and an observation_seconds integer between 1 and 15.")
        if set(args) - {"database", "observation_seconds"}:
            raise ToolError("INVALID_ARGUMENT", "Unknown diagnostic argument.")
    if "page" in args and (type(args["page"]) is not int or args["page"] < 1):
        raise ToolError("INVALID_ARGUMENT", "page must be a positive integer.")
    if name.endswith("_search") and not isinstance(args.get("query"), str):
        raise ToolError("INVALID_ARGUMENT", "query must be a nonempty string.")
    if "query" in args and not args["query"].strip():
        raise ToolError("INVALID_ARGUMENT", "query must be a nonempty string.")

    if name == "ieee_search":
        if "page_size" in args and args["page_size"] is not None:
            ps = args["page_size"]
            if type(ps) is not int or not 1 <= ps <= 200:
                raise ToolError("INVALID_ARGUMENT", "page_size must be an integer between 1 and 200.")
        y_from = _parse_year(args["year_from"], "year_from") if args.get("year_from") is not None else None
        y_to = _parse_year(args["year_to"], "year_to") if args.get("year_to") is not None else None
        if y_from is not None and y_to is not None and y_from > y_to:
            raise ToolError("INVALID_ARGUMENT", "year_from must not exceed year_to.")
        if args.get("content_type") is not None and args["content_type"] not in IEEE_CONTENT_TYPES:
            raise ToolError("INVALID_ARGUMENT", f"Unsupported content_type. Choose from: {', '.join(IEEE_CONTENT_TYPES)}.")
        if args.get("sort_by") is not None and args["sort_by"] not in IEEE_SORT_TYPES:
            raise ToolError("INVALID_ARGUMENT", "Unsupported sort_by. Choose from: relevance, newest, oldest, citations.")
        for str_key in ("author", "publication_title", "affiliation"):
            if args.get(str_key) is not None and not isinstance(args[str_key], str):
                raise ToolError("INVALID_ARGUMENT", f"{str_key} must be a string.")
        if args.get("open_access") is not None and type(args["open_access"]) is not bool:
            raise ToolError("INVALID_ARGUMENT", "open_access must be a boolean.")

    if name == "cnki_search":
        if args.get("doc_type") is not None and args["doc_type"] not in CNKI_DOC_TYPES:
            raise ToolError("INVALID_ARGUMENT", f"Unsupported doc_type. Choose from: {', '.join(CNKI_DOC_TYPES)}.")
        if args.get("page_size") is not None:
            ps = args["page_size"]
            if type(ps) is not int or ps not in CNKI_PAGE_SIZES:
                raise ToolError("INVALID_ARGUMENT", "cnki_search page_size must be 10, 20, or 50.")

    if name in ("ieee_detail", "ieee_download"):
        normalize_ieee_url(args.get("url", ""))
    elif not name.endswith("_batch_download") and name.endswith(("_detail", "_download")):
        db = name.split("_", 1)[0]
        if not database_url(db, args.get("url", "")):
            raise ToolError("INVALID_URL", "Use an HTTPS URL belonging to the selected database.")

    if name.endswith("_download") and not name.endswith("_batch_download"):
        if args.get("title") is not None and not isinstance(args["title"], str):
            raise ToolError("INVALID_ARGUMENT", "title must be a string.")
        resolve_download_target(args.get("save_dir"), args.get("output_path"))

    if name in ("ieee_batch_download", "cnki_batch_download"):
        items = args.get("items")
        if not isinstance(items, list) or not 1 <= len(items) <= 50:
            raise ToolError("INVALID_ARGUMENT", "items must be a non-empty list of at most 50 entries.")
        for idx, item in enumerate(items):
            if not isinstance(item, dict):
                raise ToolError("INVALID_ARGUMENT", f"items[{idx}] must be an object with a url field.")
            if name == "ieee_batch_download":
                normalize_ieee_url(item.get("url", ""))
            elif not database_url("cnki", item.get("url", "")):
                raise ToolError("INVALID_URL", f"items[{idx}].url must be an HTTPS URL belonging to CNKI.")
            if item.get("title") is not None and not isinstance(item["title"], str):
                raise ToolError("INVALID_ARGUMENT", f"items[{idx}].title must be a string.")
        if args.get("save_dir") is not None:
            resolve_download_target(save_dir=args["save_dir"])

    for key in ("year_start", "year_end"):
        if key in args and not re.fullmatch(r"\d{4}", str(args[key])):
            raise ToolError("INVALID_ARGUMENT", f"{key} must be a four-digit year.")
    if args.get("year_start") and args.get("year_end") and int(args["year_start"]) > int(args["year_end"]):
        raise ToolError("INVALID_ARGUMENT", "year_start must not exceed year_end.")
    if args.get("sort") not in (None, "relevance", "date", "citations", "downloads"):
        raise ToolError("INVALID_ARGUMENT", "Unknown sort order.")
    if name in ("clear_session", "restore_session"):
        if args.get("confirm") is not True or args.get("database") not in list_dbs():
            raise ToolError("CONFIRMATION_REQUIRED", "Select a database and confirm the session operation explicitly.")


async def _dispatch(name: str, args: dict) -> list[TextContent] | CallToolResult:
    if name == "ieee_login":             return await handle_login("ieee", restart=args.get("restart", False))
    if name == "ieee_search":            return await handle_ieee_search(args)
    if name == "ieee_detail":            return await handle_ieee_detail(args)
    if name == "ieee_download":          return await handle_download("ieee", args)
    if name == "ieee_batch_download":    return await handle_ieee_batch_download(args)
    if name == "sciencedirect_login":    return await handle_login("sciencedirect", restart=args.get("restart", False))
    if name == "sciencedirect_search":   return await handle_search("sciencedirect", args)
    if name == "sciencedirect_detail":   return await handle_detail("sciencedirect", args)
    if name == "sciencedirect_download": return await handle_download("sciencedirect", args)
    if name == "cnki_login":             return await handle_login("cnki", restart=args.get("restart", False))
    if name == "cnki_search":            return await handle_cnki_search(args)
    if name == "cnki_detail":            return await handle_cnki_detail(args)
    if name == "cnki_download":          return await handle_cnki_download(args)
    if name == "cnki_batch_download":    return await handle_cnki_batch_download(args)
    if name == "status":                 return await handle_status()
    if name == "diagnose_login":         return await handle_diagnose_login(args)
    if name in ("logout", "disconnect"): return await handle_logout()
    if name == "clear_session":          return await handle_clear_session(args)
    if name == "restore_session":        return await handle_restore_session(args)
    raise ToolError("UNKNOWN_TOOL", f"Unknown tool: {name}")


@app.call_tool()
async def call_tool(name: str, args: dict) -> CallToolResult:
    t0 = time.monotonic()
    try:
        _validate_arguments(name, args)
        if name in ("ieee_search", "ieee_detail", "ieee_batch_download", "cnki_batch_download"):
            result = await _dispatch(name, args)
        else:
            async with _operation_lock:
                result = await _dispatch(name, args)
        elapsed = round(time.monotonic() - t0, 2)
        if isinstance(result, CallToolResult):
            result.structuredContent = {**(result.structuredContent or {}), "elapsed_seconds": elapsed}
            return result
        return CallToolResult(
            content=result,
            structuredContent={
                "ok": True, "tool": name, "elapsed_seconds": elapsed,
                "message": "\n".join(item.text for item in result if isinstance(item, TextContent)),
            },
        )
    except ToolError as error:
        msg = str(error).strip() or f"{error.code} error."
        log.warning("Tool %s returned %s", name, error.code)
        return CallToolResult(
            isError=True,
            content=[TextContent(type="text", text=f"[{error.code}] {msg}")],
            structuredContent={
                "ok": False, "code": error.code, "action": error.action, "message": msg,
                **({"diagnostics": error.details} if error.details is not None else {}),
            },
        )
    except (PwTimeoutError, asyncio.TimeoutError):
        msg = "操作超时，请检查网络或浏览器连接后重试。"
        log.warning("Tool %s timed out", name)
        return CallToolResult(
            isError=True,
            content=[TextContent(type="text", text=f"[TIMEOUT] {msg}")],
            structuredContent={"ok": False, "code": "TIMEOUT", "action": "check_browser", "message": msg},
        )
    except PwError as error:
        # Browser exceptions can contain signed URLs or page content.
        log.error("Tool %s browser error (%s)", name, type(error).__name__)
        await _recover_after_browser_error(name)
        msg = "浏览器操作异常（已自动重置页面/连接状态），请重试当前操作。"
        return CallToolResult(
            isError=True,
            content=[TextContent(type="text", text=f"[BROWSER_ERROR] {msg}")],
            structuredContent={"ok": False, "code": "BROWSER_ERROR", "action": "check_browser", "message": msg},
        )
    except Exception as error:
        log.error("Tool %s failed (%s)", name, type(error).__name__)
        msg = "操作失败，请检查浏览器连接后重试。"
        return CallToolResult(
            isError=True,
            content=[TextContent(type="text", text=f"[INTERNAL_ERROR] {msg}")],
            structuredContent={"ok": False, "code": "INTERNAL_ERROR", "action": "check_browser", "message": msg},
        )


# ══════════════════════════════════════════════════════════════════════
# Shared & IEEE Handlers
# ══════════════════════════════════════════════════════════════════════

async def handle_login(db: str, *, restart: bool = False) -> CallToolResult:
    page = await _get_page(db, for_login=True)
    if restart or (not database_url(db, page.url) and not login_url(page.url)):
        await page.goto(get_db(db)["home_url"], wait_until="domcontentloaded", timeout=30000)
    status, diagnostics = await observe_login(db, page)
    try:
        _require_authenticated(db, status)
    except ToolError as error:
        error.details = diagnostics
        raise
    saved = await _save_cookies()
    snapshot_message = "会话快照已保存。" if saved else "会话快照保存失败；浏览器中的登录仍保留。"
    return CallToolResult(
        content=[TextContent(type="text", text=(
            f"已检测到 {get_db(db)['label']} 登录/访问标识。\n"
            f"{snapshot_message}\n具体论文的下载权限仍以服务器响应为准。"
        ))],
        structuredContent={
            "ok": True, "database": db, "state": status.state.value, "access": status.access,
            "authenticated": True, "snapshot_saved": saved, "diagnostics": diagnostics,
        },
    )


def _format_search_result(db: str, query: str, result: dict, args: dict) -> CallToolResult:
    papers = result.get("papers", [])
    page_num = result.get("page", args.get("page", 1))
    payload = {
        "ok": True, "database": db, "query": query,
        "papers": papers, "total": result.get("total", ""),
        "page": page_num,
    }
    if result.get("page_size") is not None:
        payload["page_size"] = result["page_size"]
    if result.get("source"):
        payload["api_source"] = result["source"]
    if db == "ieee":
        filters = {
            k: args[k]
            for k in (
                "year_from", "year_to", "content_type", "sort_by", "page_size",
                "author", "publication_title", "affiliation", "open_access",
            )
            if args.get(k) is not None
        }
        if filters:
            payload["filters"] = filters

    if not papers:
        return CallToolResult(
            content=[TextContent(type="text", text="No papers found.")],
            structuredContent=payload,
        )

    total = result.get("total", "")
    total_str = f" (total: {total})" if total else ""
    text = f"Page {page_num}, {len(papers)} papers{total_str}:\n\n"
    for i, p in enumerate(papers, 1):
        text += f"{i}. **{p.get('title', 'No title')}**\n"
        if p.get("authors"): text += f"   Authors: {p['authors']}\n"
        if p.get("venue"): text += f"   Venue: {p['venue']}\n"
        elif p.get("source"): text += f"   Source: {p['source']}\n"
        meta_parts = []
        if p.get("year"): meta_parts.append(f"Year: {p['year']}")
        if p.get("content_type"): meta_parts.append(f"Type: {p['content_type']}")
        if p.get("is_open_access"): meta_parts.append("Open Access")
        if p.get("citations") is not None: meta_parts.append(f"Citations: {p['citations']}")
        if meta_parts:
            text += f"   {' | '.join(meta_parts)}\n"
        if p.get("doi"): text += f"   DOI: {p['doi']}\n"
        if p.get("abstract"): text += f"   Abstract: {p['abstract'][:200]}...\n"
        if p.get("url"): text += f"   URL: {p['url']}\n"
        text += "\n"
    text += f"-> Use {db}_detail(url=URL) for full metadata"
    return CallToolResult(content=[TextContent(type="text", text=text)], structuredContent=payload)


def _format_detail_result(db: str, url: str, result: dict) -> CallToolResult:
    text = f"**{result['title']}**\n\n" if result.get("title") else ""
    if result.get("abstract"): text += f"**Abstract**\n{result['abstract']}\n\n"
    if result.get("authors"):
        authors = result["authors"] if isinstance(result["authors"], list) else [result["authors"]]
        text += f"**Authors**: {', '.join(authors)}\n"
    if result.get("affiliation"): text += f"**Affiliation**: {result['affiliation']}\n"
    if result.get("year"): text += f"**Year**: {result['year']}\n"
    if result.get("venue"): text += f"**Publication**: {result['venue']}\n"
    elif result.get("journal"): text += f"**Publication**: {result['journal']}\n"
    if result.get("content_type"): text += f"**Content Type**: {result['content_type']}\n"
    if result.get("is_open_access") is not None and db == "ieee":
        text += f"**Open Access**: {'Yes' if result['is_open_access'] else 'No'}\n"
    if result.get("volume"): text += f"**Volume**: {result['volume']}\n"
    if result.get("issue"): text += f"**Issue**: {result['issue']}\n"
    if result.get("pages"): text += f"**Pages**: {result['pages']}\n"
    if result.get("doi"): text += f"**DOI**: {result['doi']}\n"
    if result.get("issn"): text += f"**ISSN**: {result['issn']}\n"
    if result.get("citations") is not None: text += f"**Citations**: {result['citations']}\n"
    if result.get("pubDate"): text += f"**Published**: {result['pubDate']}\n"
    if result.get("keywords"):
        kws = result["keywords"] if isinstance(result["keywords"], list) else [result["keywords"]]
        text += f"**Keywords**: {', '.join(kws)}\n"
    if result.get("pdfUrl"):
        text += f"**PDF**: {result['pdfUrl']}\n"
        text += f"**Download**: use {db}_download(url=\"{result['pdfUrl']}\")\n"
    if result.get("bibtex"):
        text += f"\n**BibTeX**\n```bibtex\n{result['bibtex']}\n```\n"
    if result.get("citation"): text += f"\n**Citation**\n{result['citation']}\n"

    return CallToolResult(
        content=[TextContent(type="text", text=text or "No details extracted.")],
        structuredContent={
            "ok": True, "database": db, "url": url,
            "paper": {key: value for key, value in result.items() if key not in ("success", "source")},
        },
    )


async def handle_ieee_search(args: dict) -> CallToolResult:
    """Fast REST search for IEEE Xplore with automatic browser DOM fallback."""
    result = await _ieee_api_search(args)
    if not result.get("success"):
        log.warning("IEEE API search fallback (%s)", result.get("error", "unknown"))
        async with _operation_lock:
            page = await _get_page("ieee")
            adapter = await get_adapter("ieee", page)
            result = await adapter.search(
                args["query"],
                page=args.get("page", 1),
                **{
                    k: args[k]
                    for k in ("page_size", "year_from", "year_to", "content_type", "sort_by")
                    if args.get(k) is not None
                },
            )
            _check_result("ieee", result, "search")
            await _save_cookies()
    return _format_search_result("ieee", args["query"], result, args)


async def handle_ieee_detail(args: dict) -> CallToolResult:
    """Fast REST metadata + BibTeX lookup for IEEE Xplore with browser fallback."""
    raw_url = args["url"]
    norm = normalize_ieee_url(raw_url)
    target_url = norm["detail_url"] or raw_url
    result = await _ieee_api_detail(raw_url)
    if not result.get("success"):
        log.warning("IEEE API detail fallback (%s)", result.get("error", "unknown"))
        async with _operation_lock:
            page = await _get_page("ieee")
            adapter = await get_adapter("ieee", page)
            result = await adapter.detail(target_url)
            _check_result("ieee", result, "detail")
            await _save_cookies()
    return _format_detail_result("ieee", raw_url, result)


async def handle_search(db: str, args: dict) -> CallToolResult:
    """Search papers in ScienceDirect (or generic adapter)."""
    page = await _get_page(db)

    adapter = await get_adapter(db, page)
    result = await adapter.search(args["query"], page=args.get("page", 1))

    _check_result(db, result, "search")
    await _save_cookies()
    return _format_search_result(db, args["query"], result, args)


async def handle_detail(db: str, args: dict) -> CallToolResult:
    """Get paper details from ScienceDirect (or generic adapter)."""
    page = await _get_page(db)

    adapter = await get_adapter(db, page)
    result = await adapter.detail(args["url"])

    _check_result(db, result, "detail")
    await _save_cookies()
    return _format_detail_result(db, args["url"], result)


# ══════════════════════════════════════════════════════════════════════
# Download Helpers
# ══════════════════════════════════════════════════════════════════════

async def _resolve_pdf_url(db: str, page, url: str, title: str):
    """Resolve URL to a direct PDF link. Returns (pdf_url, title, error_or_None)."""
    path = urlsplit(url).path
    if path.lower().endswith(".pdf") or any(kw in path for kw in ["stamp.jsp", "/pdf/", "getPDF.jsp", "pdfft"]):
        return url, title, None

    adapter = await get_adapter(db, page)
    detail_result = await adapter.detail(url)
    _check_result(db, detail_result, "detail")
    if detail_result.get("pdfUrl"):
        url = detail_result["pdfUrl"]
    if not title and detail_result.get("title"):
        title = detail_result["title"]
    if not database_url(db, url):
        raise ToolError("INVALID_URL", "The page returned a PDF URL outside the selected database.")
    return url, title, None


def _ieee_pdf_url(url: str) -> str:
    """Convert IEEE document/stamp URLs or numeric IDs to getPDF.jsp endpoint."""
    try:
        normalized = normalize_ieee_url(url)
        return normalized["pdf_url"] or url
    except ToolError:
        return url


_FETCH_PDF_JS = """
    async (targetUrl) => {
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), 45000);
        try {
            const resp = await fetch(targetUrl, {credentials: 'include', signal: controller.signal});
            const contentType = (resp.headers.get('content-type') || '').toLowerCase();
            if (!resp.ok) return {ok: false, status: resp.status, contentType, error: 'HTTP ' + resp.status};
            if (Number(resp.headers.get('content-length')) > 104857600) {
                return {ok: false, status: resp.status, contentType, error: 'ERROR:PDF_TOO_LARGE'};
            }
            const buf = await resp.arrayBuffer();
            const bytes = new Uint8Array(buf);
            if (bytes.length > 104857600) {
                return {ok: false, status: resp.status, contentType, error: 'ERROR:PDF_TOO_LARGE'};
            }
            const isPdfMagic = bytes.length >= 5
                && bytes[0] === 0x25 && bytes[1] === 0x50 && bytes[2] === 0x44
                && bytes[3] === 0x46 && bytes[4] === 0x2D;
            if (!isPdfMagic) {
                return {ok: false, status: resp.status, contentType, error: 'ERROR:NOT_PDF'};
            }
            let binary = '';
            for (let i = 0; i < bytes.length; i += 32768)
                binary += String.fromCharCode(...bytes.subarray(i, i + 32768));
            return {ok: true, status: resp.status, contentType, data: btoa(binary)};
        } catch(e) {
            return {ok: false, status: 0, contentType: '', error: 'ERROR:' + (e && e.name ? e.name : 'FETCH_ERROR')};
        } finally {
            clearTimeout(timer);
        }
    }
"""


def _raise_pdf_fetch_error(err: str, status: int = 0) -> NoReturn:
    if status in (401, 403) or err in ("HTTP 401", "HTTP 403"):
        raise ToolError("ACCESS_DENIED", "服务器拒绝下载，请检查登录或该论文的访问权限。", action="check_article_access")
    if status == 404 or err == "HTTP 404":
        raise ToolError("NOT_FOUND", "未找到该论文或 PDF 资源（HTTP 404），请检查链接或 arnumber。")
    if err == "ERROR:PDF_TOO_LARGE" or err == "PDF_TOO_LARGE":
        raise ToolError("PDF_TOO_LARGE", "PDF 文件超过 100MB 限制。")
    if err in ("ERROR:AbortError", "TIMEOUT"):
        raise ToolError("DOWNLOAD_TIMEOUT", "下载 PDF 超时，请检查网络或浏览器后重试。", action="check_browser")
    if err in ("ERROR:NOT_PDF", "NOT_PDF"):
        raise ToolError(
            "INVALID_PDF",
            "服务器返回的内容不是有效的 PDF（可能需要重新完成机构登录或论文无订阅权限）。",
            action="check_article_access",
        )
    detail = f"（{err}）" if err else ""
    raise ToolError("DOWNLOAD_FAILED", f"浏览器未能获取 PDF{detail}，请检查论文页面后重试。", action="check_browser")


def _decode_pdf_response(payload: dict | str | None) -> bytes:
    if isinstance(payload, dict):
        if not payload.get("ok"):
            _raise_pdf_fetch_error(str(payload.get("error") or ""), int(payload.get("status") or 0))
        b64 = payload.get("data")
    else:
        if not payload or payload.startswith(("ERROR:", "HTTP ")):
            _raise_pdf_fetch_error(str(payload or ""))
        b64 = payload
    if not isinstance(b64, str) or not b64:
        raise ToolError("DOWNLOAD_FAILED", "浏览器未能返回 PDF 数据，请检查论文页面后重试。", action="check_browser")
    try:
        return base64.b64decode(b64, validate=True)
    except (binascii.Error, ValueError):
        raise ToolError("INVALID_PDF", "The browser returned invalid PDF data.") from None


async def _sd_navigate_and_fetch(page, url: str) -> bytes | None:
    """Use the browser download event for attachments, fetch only inline PDFs."""
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
    except PwError as error:
        if "download is starting" in str(error).lower() or "net::ERR_ABORTED" in str(error):
            return None
        raise
    status = await probe_auth("sciencedirect", page)
    if status.state == AuthState.CHALLENGE:
        _need_action_response("sciencedirect", "PDF 页面显示了验证。")
    if login_url(page.url):
        _need_login_response("sciencedirect")
    if not database_url("sciencedirect", page.url):
        raise ToolError("INVALID_URL", "The PDF navigation left the allowed publisher domains.")
    return _decode_pdf_response(await page.evaluate(_FETCH_PDF_JS, page.url))


def _save_pdf(pdf_data: bytes, title: str, directory: Path | None = None) -> Path:
    return save_pdf(pdf_data, title, directory=directory)


async def _context_cookies_for(context, urls: list[str]) -> list[dict]:
    try:
        return await context.cookies(urls)
    except TypeError:
        return await context.cookies()


def _find_open_ieee_page():
    """Return an existing open, non-login ieeexplore.ieee.org page without creating or focusing tabs."""
    if not _auth or not _auth.context:
        return None
    candidates = []
    cached = _pages.get("ieee")
    if cached is not None:
        candidates.append(cached)
    for page in getattr(_auth.context, "pages", ()) or ():
        if page not in candidates:
            candidates.append(page)
    for candidate in candidates:
        try:
            if candidate.is_closed():
                continue
            if urlsplit(candidate.url).hostname == "ieeexplore.ieee.org" and not login_url(candidate.url):
                return candidate
        except Exception:
            continue
    return None


async def _download_ieee_pdf(normalized: dict[str, str | None]) -> bytes:
    """Three-tier IEEE PDF fetch with zero-focus-steal preference and strict temp-tab cleanup."""
    pdf_url = normalized["pdf_url"] or ""
    detail_url = normalized["detail_url"] or "https://ieeexplore.ieee.org/"
    stamp_url = normalized["stamp_url"] or detail_url

    err = await _ensure_connection()
    if err or not _auth or not _auth.context:
        raise ToolError("DISCONNECTED", err or "无法连接浏览器。", action="check_browser")

    last_error: ToolError | None = None

    # Tier 1: reuse an already-open ieeexplore.ieee.org tab via in-page fetch (no navigation, no focus steal).
    existing = _find_open_ieee_page()
    if existing is not None:
        try:
            status = await probe_auth("ieee", existing)
            if status.state == AuthState.CHALLENGE:
                _need_action_response("ieee", "显示了验证页面。")
            raw = await existing.evaluate(_FETCH_PDF_JS, pdf_url)
            return _decode_pdf_response(raw)
        except ToolError as error:
            if error.code in ("CHALLENGE_REQUIRED", "PDF_TOO_LARGE"):
                raise
            last_error = error
        except PwError as error:
            log.warning("IEEE Tier 1 in-page fetch error (%s)", type(error).__name__)
            _pages.pop("ieee", None)

    # Tier 2: background HTTP request carrying browser cookies (zero tabs opened, no focus steal).
    try:
        cookies = await _context_cookies_for(_auth.context, ["https://ieeexplore.ieee.org", "https://ieee.org"])
        pdf_bytes, http_reason = await asyncio.to_thread(
            ieee_http_download_pdf,
            pdf_url,
            cookies=cookies,
            referer=detail_url,
        )
        if pdf_bytes is not None:
            return pdf_bytes
        if http_reason == "PDF_TOO_LARGE":
            _raise_pdf_fetch_error(http_reason)
    except ToolError:
        raise
    except Exception as error:
        log.warning("IEEE Tier 2 HTTP fetch error (%s)", type(error).__name__)

    # Tier 3: isolated temporary tab, always closed in finally.
    temp_page = None
    try:
        temp_page = await _auth.context.new_page()
        await temp_page.goto(stamp_url, wait_until="domcontentloaded", timeout=30000)
        if login_url(temp_page.url):
            _need_login_response("ieee")
        status = await probe_auth("ieee", temp_page)
        if status.state == AuthState.CHALLENGE:
            _need_action_response("ieee", "PDF 页面显示了验证。")

        # Try any embedded PDF iframe first if stamp.jsp loaded one, then canonical getPDF.jsp.
        targets = []
        try:
            iframe_src = await temp_page.evaluate(
                "() => document.querySelector('iframe[src*=\"getPDF\"], iframe[src*=\"pdf\"]')?.src || ''"
            )
            if isinstance(iframe_src, str) and iframe_src and database_url("ieee", iframe_src):
                targets.append(iframe_src)
        except Exception:
            pass
        if pdf_url not in targets:
            targets.append(pdf_url)

        for target in targets:
            raw = await temp_page.evaluate(_FETCH_PDF_JS, target)
            try:
                return _decode_pdf_response(raw)
            except ToolError as error:
                last_error = error
                if error.code in ("CHALLENGE_REQUIRED", "PDF_TOO_LARGE"):
                    raise
        if status.state == AuthState.UNAUTHENTICATED:
            _need_login_response("ieee")
        if last_error is not None:
            raise last_error
        raise ToolError("DOWNLOAD_FAILED", "浏览器未能获取 PDF，请检查论文页面后重试。", action="check_browser")
    except PwError as error:
        log.warning("IEEE Tier 3 temp-tab fetch error (%s)", type(error).__name__)
        await _recover_after_browser_error("ieee_download")
        raise ToolError(
            "DOWNLOAD_FAILED",
            "浏览器下载 IEEE PDF 失败（已自动清理临时页面并重置状态），请重试。",
            action="check_browser",
        ) from None
    finally:
        if temp_page is not None:
            try:
                if not temp_page.is_closed():
                    await temp_page.close()
            except Exception:
                pass


# ══════════════════════════════════════════════════════════════════════
# Download Handlers
# ══════════════════════════════════════════════════════════════════════

async def handle_download(db: str, args: dict) -> CallToolResult:
    """Download PDF from IEEE or ScienceDirect."""
    target_dir, explicit_stem = resolve_download_target(args.get("save_dir"), args.get("output_path"))
    title = (args.get("title") or "").strip()

    if db == "ieee":
        norm = normalize_ieee_url(args["url"])
        arnumber = norm.get("arnumber")
        if explicit_stem:
            title = explicit_stem
        elif not title and arnumber:
            try:
                meta = await _ieee_api_detail(arnumber, include_bibtex=False)
                if meta.get("success") and meta.get("title"):
                    title = meta["title"]
            except Exception:
                pass
        if not title:
            title = f"ieee_{arnumber}" if arnumber else "paper"

        pdf_bytes = await _download_ieee_pdf(norm)
        save_path = _save_pdf(pdf_bytes, title, directory=target_dir)
        await _save_cookies()
        size = save_path.stat().st_size
        resolved = str(save_path.resolve())
        return CallToolResult(
            content=[TextContent(type="text", text=f"Downloaded PDF ({size} bytes)\nSaved: {resolved}")],
            structuredContent={
                "ok": True, "database": "ieee", "path": resolved,
                "filename": save_path.name, "bytes": size, "format": "pdf",
                **({"arnumber": arnumber} if arnumber else {}),
            },
        )

    page = await _get_page(db)
    url = args["url"]
    url, resolved_title, resolve_err = await _resolve_pdf_url(db, page, url, title)
    if resolve_err == "captcha":
        return _need_action_response(db, "详情页显示了验证页面。")
    final_title = explicit_stem or resolved_title or title or "paper"

    save_path = await download_via_cdp(
        page, lambda: _sd_navigate_and_fetch(page, url), final_title, directory=target_dir,
    )
    await _save_cookies()
    size = save_path.stat().st_size
    resolved = str(save_path.resolve())
    return CallToolResult(
        content=[TextContent(type="text", text=f"Downloaded PDF ({size} bytes)\nSaved: {resolved}")],
        structuredContent={
            "ok": True, "database": db, "path": resolved,
            "filename": save_path.name, "bytes": size, "format": "pdf",
        },
    )


async def handle_ieee_batch_download(args: dict) -> CallToolResult:
    """Download multiple IEEE papers sequentially with per-item error isolation."""
    items = args["items"]
    save_dir = args.get("save_dir")
    results = []
    succeeded = 0
    failed = 0

    for idx, item in enumerate(items):
        item_args = {"url": item["url"]}
        if item.get("title"):
            item_args["title"] = item["title"]
        if save_dir is not None:
            item_args["save_dir"] = save_dir

        try:
            async with _operation_lock:
                res = await handle_download("ieee", item_args)
            sc = res.structuredContent or {}
            succeeded += 1
            results.append({
                "index": idx,
                "url": item["url"],
                "title": item.get("title", ""),
                "ok": True,
                "path": sc.get("path", ""),
                "filename": sc.get("filename", ""),
                "bytes": sc.get("bytes", 0),
                **({"arnumber": sc["arnumber"]} if sc.get("arnumber") else {}),
            })
        except ToolError as error:
            failed += 1
            msg = str(error).strip() or f"{error.code} error."
            results.append({
                "index": idx,
                "url": item["url"],
                "title": item.get("title", ""),
                "ok": False,
                "error_code": error.code,
                "error_message": msg,
            })
        except (PwTimeoutError, asyncio.TimeoutError):
            failed += 1
            results.append({
                "index": idx,
                "url": item["url"],
                "title": item.get("title", ""),
                "ok": False,
                "error_code": "TIMEOUT",
                "error_message": "下载超时。",
            })
        except PwError as error:
            failed += 1
            log.warning("Batch IEEE item %d browser error (%s)", idx, type(error).__name__)
            await _recover_after_browser_error("ieee_download")
            results.append({
                "index": idx,
                "url": item["url"],
                "title": item.get("title", ""),
                "ok": False,
                "error_code": "BROWSER_ERROR",
                "error_message": "浏览器操作异常（已自动重置状态）。",
            })
        except Exception as error:
            failed += 1
            log.warning("Batch IEEE item %d unexpected error (%s)", idx, type(error).__name__)
            results.append({
                "index": idx,
                "url": item["url"],
                "title": item.get("title", ""),
                "ok": False,
                "error_code": "INTERNAL_ERROR",
                "error_message": "下载失败。",
            })

    lines = [f"IEEE 批量下载完成：成功 {succeeded}/{len(items)}，失败 {failed}/{len(items)}。"]
    for entry in results:
        if entry["ok"]:
            lines.append(f"- [OK] #{entry['index'] + 1}: {entry['path']} ({entry['bytes']} bytes)")
        else:
            lines.append(f"- [FAIL] #{entry['index'] + 1} ({entry['url']}): [{entry['error_code']}] {entry['error_message']}")

    return CallToolResult(
        isError=(succeeded == 0 and failed > 0),
        content=[TextContent(type="text", text="\n".join(lines))],
        structuredContent={
            "ok": succeeded > 0,
            "database": "ieee",
            "total": len(items),
            "succeeded": succeeded,
            "failed": failed,
            "results": results,
        },
    )


# ══════════════════════════════════════════════════════════════════════
# Generic Handlers
# ══════════════════════════════════════════════════════════════════════

async def handle_status() -> CallToolResult:
    connected = bool(_auth and await _auth.healthy())
    has_ieee_key = bool(ieee_api_key())
    lines = [
        "CDP 连接: " + ("已连接" if connected else "未连接"),
        "IEEE Official API Key: " + ("已配置" if has_ieee_key else "未配置（使用内置免 Key 接口）"),
    ]
    states = {}
    for name in list_dbs():
        if not connected:
            status = AuthStatus(AuthState.DISCONNECTED, "CDP is disconnected.")
        else:
            page = await _existing_page(name)
            if page is not None:
                status = await probe_auth(name, page)
                if status.state == AuthState.UNKNOWN and hasattr(_auth.context, "cookies"):
                    ctx_status = await probe_auth_from_context(name, _auth.context)
                    if ctx_status.state != AuthState.UNKNOWN:
                        status = ctx_status
            else:
                status = await probe_auth_from_context(name, _auth.context)
        states[name] = {"state": status.state.value, "reason": status.reason, "access": status.access}
        lines.append(f"{get_db(name)['label']}: {status.state.value} ({status.reason})")
    return CallToolResult(
        content=[TextContent(type="text", text="\n".join(lines))],
        structuredContent={
            "ok": True,
            "connected": connected,
            "ieee_api_key_configured": has_ieee_key,
            "databases": states,
        },
    )


async def handle_diagnose_login(args: dict) -> CallToolResult:
    error = await _ensure_connection(launch_if_missing=False)
    if error:
        raise ToolError("DISCONNECTED", error, action="check_browser")
    db = args["database"]
    page = await _existing_page(db)
    if page is None:
        status = await probe_auth_from_context(db, _auth.context)
        diagnostics = {"navigation_count": 0, "events": []}
    else:
        status, diagnostics = await observe_login(db, page, seconds=args.get("observation_seconds", 5))
    report = {
        "ok": True, "database": db, "state": status.state.value, "reason": status.reason,
        "authenticated": status.state == AuthState.AUTHENTICATED, "access": status.access,
        "diagnostics": diagnostics,
    }
    return CallToolResult(
        content=[TextContent(type="text", text=f"{db}: {status.state.value}. {status.reason}")],
        structuredContent=report,
    )


async def handle_logout() -> list[TextContent]:
    global _auth, _pages
    if _auth:
        await _save_cookies()
        try:
            await _auth.stop()
        except Exception as error:
            log.warning("Disconnect cleanup failed (%s)", type(error).__name__)
    _auth = None
    _pages = {}
    return [TextContent(type="text", text="已断开 CDP 连接。浏览器和登录状态保持不变。")]


async def handle_clear_session(args: dict) -> list[TextContent]:
    db = args["database"]
    await _get_page(db, for_login=True)
    await _auth.clear_state(db)
    _pages.pop(db, None)
    return [TextContent(type="text", text=f"已清除 {db} 的浏览器会话数据和备份。未注销学校统一身份认证；页面显示可能需刷新。")]


async def handle_restore_session(args: dict) -> CallToolResult:
    db = args["database"]
    page = await _get_page(db, for_login=True)
    await _auth.restore_state(db)
    await page.goto(get_db(db)["home_url"], wait_until="domcontentloaded", timeout=30000)
    return await handle_login(db)


# ══════════════════════════════════════════════════════════════════════
# CNKI Handlers
# ══════════════════════════════════════════════════════════════════════

async def handle_cnki_search(args: dict) -> CallToolResult:
    page = await _get_page("cnki")

    adapter = CnkiAdapter(page)
    result = await adapter.search(
        args["query"],
        author=args.get("author"),
        journal=args.get("journal"),
        year_start=args.get("year_start"),
        year_end=args.get("year_end"),
        doc_type=args.get("doc_type"),
        page=args.get("page", 1),
        page_size=args.get("page_size"),
        sort=args.get("sort"),
    )

    _check_result("cnki", result, "search")
    await _save_cookies()

    papers = result.get("papers", [])
    total = result.get("total", "?")
    page_info = result.get("page", "1/1")

    filters = []
    if args.get("author"):    filters.append(f"作者={args['author']}")
    if args.get("journal"):   filters.append(f"期刊={args['journal']}")
    if args.get("doc_type") and args["doc_type"] != "all":
        filters.append(f"类型={CNKI_DOC_TYPES.get(args['doc_type'], args['doc_type'])}")
    if args.get("year_start") or args.get("year_end"):
        filters.append(f"年份={args.get('year_start','?')}-{args.get('year_end','?')}")
    filter_str = f" [{', '.join(filters)}]" if filters else ""
    text = f"CNKI 搜索 \"{args['query']}\"{filter_str}：共 {total} 条结果 (第 {page_info} 页)\n\n"
    for i, p in enumerate(papers):
        text += f"[{i+1}] **{p.get('title', '?')}**\n"
        if p.get("authors"): text += f"    作者: {p['authors']}\n"
        if p.get("journal"): text += f"    来源: {p['journal']}\n"
        meta_parts = []
        if p.get("doc_type"): meta_parts.append(f"类型: {p['doc_type']}")
        if p.get("date"): meta_parts.append(f"日期: {p['date']}")
        if p.get("citations"): meta_parts.append(f"引用: {p['citations']}")
        if p.get("downloads"): meta_parts.append(f"下载: {p['downloads']}")
        if meta_parts:
            text += f"    {' | '.join(meta_parts)}\n"
        if p.get("url"): text += f"    URL: {p['url']}\n"
        text += "\n"
    text += "→ 使用 cnki_detail(url=URL) 获取论文详情"
    return CallToolResult(
        content=[TextContent(type="text", text=text)],
        structuredContent={
            "ok": True, "database": "cnki", "query": args["query"],
            "papers": papers, "total": total, "page": page_info,
            "filters": {
                key: args[key] for key in ("author", "journal", "year_start", "year_end", "doc_type", "page_size", "sort")
                if args.get(key) is not None
            },
        },
    )


async def handle_cnki_detail(args: dict) -> CallToolResult:
    page = await _get_page("cnki")

    adapter = CnkiAdapter(page)
    result = await adapter.detail(args["url"])

    _check_result("cnki", result, "detail")
    await _save_cookies()

    text = ""
    if result.get("title"): text += f"**{result['title']}**\n\n"
    if result.get("authors"): text += f"**作者**: {', '.join(result['authors'])}\n"
    if result.get("affiliations"): text += f"**单位**: {', '.join(result['affiliations'])}\n"
    if result.get("doc_type"): text += f"**类型**: {result['doc_type']}\n"
    if result.get("advisor"): text += f"**导师**: {result['advisor']}\n"
    if result.get("journal"): text += f"**来源**: {result['journal']}\n"
    if result.get("pubInfo"): text += f"**出版信息**: {result['pubInfo']}\n"
    if result.get("year"): text += f"**年份**: {result['year']}\n"
    vol_parts = []
    if result.get("volume"): vol_parts.append(f"卷 {result['volume']}")
    if result.get("issue"): vol_parts.append(f"期 {result['issue']}")
    if result.get("pages"): vol_parts.append(f"页码 {result['pages']}")
    if vol_parts: text += f"**卷期页码**: {', '.join(vol_parts)}\n"
    if result.get("onlineDate"): text += f"**在线公开时间**: {result['onlineDate']}\n"
    if result.get("doi"): text += f"**DOI**: {result['doi']}\n"
    if result.get("abstract"): text += f"\n**摘要**\n{result['abstract']}\n"
    if result.get("keywords"): text += f"\n**关键词**: {', '.join(result['keywords'])}\n"
    if result.get("fund"): text += f"**基金**: {result['fund']}\n"
    if result.get("classification"): text += f"**分类号**: {result['classification']}\n"
    if result.get("isOnlineFirst"): text += "**状态**: 网络首发\n"
    if result.get("citation_gbt7714"): text += f"\n**GB/T 7714**\n{result['citation_gbt7714']}\n"
    if result.get("bibtex"): text += f"\n**BibTeX**\n```bibtex\n{result['bibtex']}\n```\n"
    return CallToolResult(
        content=[TextContent(type="text", text=text or "未提取到详情")],
        structuredContent={
            "ok": True, "database": "cnki", "url": args["url"],
            "paper": {key: value for key, value in result.items() if key != "success"},
        },
    )


async def handle_cnki_download(args: dict) -> CallToolResult:
    target_dir, explicit_stem = resolve_download_target(args.get("save_dir"), args.get("output_path"))
    page = await _get_page("cnki")
    reused = False
    if getattr(page, "url", "") == args["url"]:
        try:
            if await page.locator(".brief").count() > 0:
                reused = True
        except Exception:
            reused = False
    if reused:
        extracted_title = (args.get("title") or "").strip()
        if not extracted_title:
            try:
                extracted_title = await page.evaluate(
                    "() => (document.querySelector('.brief h1')?.innerText?.trim() || '')"
                    ".replace(/\\s*附视频\\s*$/, '').replace(/\\s*网络首发\\s*$/, '')"
                )
            except Exception:
                extracted_title = ""
        result = {"success": True, "title": extracted_title}
    else:
        result = await CnkiAdapter(page).detail(args["url"])
        _check_result("cnki", result, "detail")
    status = await probe_auth("cnki", page)
    if status.state == AuthState.CHALLENGE:
        _need_action_response("cnki", "正在显示验证码。")
    if await page.locator(".downloadlink.icon-notlogged").count():
        _need_login_response("cnki")
    button = page.locator("#pdfDown, .btn-dlpdf a").first
    if not await button.count():
        if await page.locator("#cajDown, .btn-dlcaj a").count():
            raise ToolError("UNSUPPORTED_FORMAT", "该页面仅提供 CAJ；当前自动下载仅支持 PDF。")
        raise ToolError("NO_DOWNLOAD_LINK", "未找到 PDF 下载链接，请检查论文访问权限。")
    final_title = explicit_stem or (args.get("title") or "").strip() or result.get("title", "")
    target = await download_via_cdp(page, button.click, final_title, directory=target_dir)
    await _save_cookies()
    size = target.stat().st_size
    resolved = str(target.resolve())
    return CallToolResult(
        content=[TextContent(type="text", text=f"CNKI PDF 下载成功：{target.name}\n大小: {size} bytes\n保存: {resolved}")],
        structuredContent={
            "ok": True, "database": "cnki", "path": resolved,
            "filename": target.name, "bytes": size, "format": "pdf",
        },
    )


async def handle_cnki_batch_download(args: dict) -> CallToolResult:
    """Download multiple CNKI papers sequentially with per-item error isolation."""
    items = args["items"]
    save_dir = args.get("save_dir")
    results = []
    succeeded = 0
    failed = 0

    for idx, item in enumerate(items):
        item_args = {"url": item["url"]}
        if item.get("title"):
            item_args["title"] = item["title"]
        if save_dir is not None:
            item_args["save_dir"] = save_dir

        try:
            async with _operation_lock:
                res = await handle_cnki_download(item_args)
            sc = res.structuredContent or {}
            succeeded += 1
            results.append({
                "index": idx,
                "url": item["url"],
                "title": item.get("title", ""),
                "ok": True,
                "path": sc.get("path", ""),
                "filename": sc.get("filename", ""),
                "bytes": sc.get("bytes", 0),
            })
        except ToolError as error:
            failed += 1
            msg = str(error).strip() or f"{error.code} error."
            results.append({
                "index": idx,
                "url": item["url"],
                "title": item.get("title", ""),
                "ok": False,
                "error_code": error.code,
                "error_message": msg,
            })
        except (PwTimeoutError, asyncio.TimeoutError):
            failed += 1
            results.append({
                "index": idx,
                "url": item["url"],
                "title": item.get("title", ""),
                "ok": False,
                "error_code": "TIMEOUT",
                "error_message": "下载超时。",
            })
        except PwError as error:
            failed += 1
            log.warning("Batch CNKI item %d browser error (%s)", idx, type(error).__name__)
            await _recover_after_browser_error("cnki_download")
            results.append({
                "index": idx,
                "url": item["url"],
                "title": item.get("title", ""),
                "ok": False,
                "error_code": "BROWSER_ERROR",
                "error_message": "浏览器操作异常（已自动重置状态）。",
            })
        except Exception as error:
            failed += 1
            log.warning("Batch CNKI item %d unexpected error (%s)", idx, type(error).__name__)
            results.append({
                "index": idx,
                "url": item["url"],
                "title": item.get("title", ""),
                "ok": False,
                "error_code": "INTERNAL_ERROR",
                "error_message": "下载失败。",
            })

    lines = [f"CNKI 批量下载完成：成功 {succeeded}/{len(items)}，失败 {failed}/{len(items)}。"]
    for entry in results:
        if entry["ok"]:
            lines.append(f"- [OK] #{entry['index'] + 1}: {entry['path']} ({entry['bytes']} bytes)")
        else:
            lines.append(f"- [FAIL] #{entry['index'] + 1} ({entry['url']}): [{entry['error_code']}] {entry['error_message']}")

    return CallToolResult(
        isError=(succeeded == 0 and failed > 0),
        content=[TextContent(type="text", text="\n".join(lines))],
        structuredContent={
            "ok": succeeded > 0,
            "database": "cnki",
            "total": len(items),
            "succeeded": succeeded,
            "failed": failed,
            "results": results,
        },
    )


# ══════════════════════════════════════════════════════════════════════
# MCP Server Entry
# ══════════════════════════════════════════════════════════════════════

async def main():
    configure_logging()
    try:
        async with stdio_server() as (read_stream, write_stream):
            await app.run(read_stream, write_stream, app.create_initialization_options())
    finally:
        await handle_logout()


if __name__ == "__main__":
    asyncio.run(main())
