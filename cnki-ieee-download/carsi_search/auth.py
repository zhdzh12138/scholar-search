"""Conservative, read-only authentication probes."""

import asyncio
import json
import math
import re
import time
import urllib.request
from dataclasses import dataclass
from enum import Enum
from urllib.parse import urlsplit

from .registry import database_url, domain_matches, session_domains

_pending_snapshots = {}

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)

_AUTH_COOKIE_MARKERS = {
    "ieee": ("ERIGHTS", "WLSESSION", "xpluserinfo"),
    "cnki": ("Ecp_LoginStuts", "LID", "c_m_LinID"),
    "sciencedirect": ("SD_REMOTEACCESS", "EUID", "wasShibboleth"),
}


class AuthState(str, Enum):
    AUTHENTICATED = "authenticated"
    UNAUTHENTICATED = "unauthenticated"
    EXPIRED = "expired"
    CHALLENGE = "challenge"
    DISCONNECTED = "disconnected"
    UNKNOWN = "unknown"
    REDIRECT_LOOP = "redirect_loop"


@dataclass(frozen=True)
class AuthStatus:
    state: AuthState
    reason: str
    access: str = "unknown"


_POSITIVE = {
    "ieee": (
        r"\baccess provided by\b", r"\baccess through\b",
        r"\bsign out\b", r"\blog out\b",
    ),
    "sciencedirect": (
        r"\binstitutional access via\b", r"\baccess provided by\b",
        r"\bsign out\b", r"\blog out\b",
    ),
    "cnki": (
        "\u9000\u51fa\u767b\u5f55", "\u673a\u6784\u7528\u6237\\s*[:\uff1a]\\s*\\S+",
    ),
}
_NEGATIVE = {
    "ieee": (r"\binstitutional sign in\b", r"\bsign in\b"),
    "sciencedirect": (r"\bsign in\b",),
    "cnki": ("\u673a\u6784\u767b\u5f55", "\u6821\u5916\u8bbf\u95ee"),
}

_SNAPSHOT_JS = """() => {
    const visibleElements = selector => Array.from(document.querySelectorAll(selector))
        .filter(el => {
            const rect = el.getBoundingClientRect();
            const style = getComputedStyle(el);
            return rect.width > 0 && rect.height > 0 && rect.bottom > 0
                && rect.right > 0 && style.visibility !== 'hidden'
                && style.display !== 'none';
        });
    const visible = selector => visibleElements(selector).length > 0;
    const cnkiInstitution = visibleElements('.ecp_header_login_status .ecp_header_unitName')
        .some(el => {
            const text = (el.innerText || '').trim();
            return text.length > 1 && !/^(\\u673a\\u6784\\u767b\\u5f55|\\u6821\\u5916\\u8bbf\\u95ee|\\u672a\\u767b\\u5f55)$/.test(text);
        });
    return {
        text: document.body?.innerText?.slice(0, 16000) || '',
        challenge: visible('#tcaptcha_transform_dy, #challenge-running, #challenge-stage'),
        notLogged: visible('.downloadlink.icon-notlogged'),
        institutional: {
            cnki: cnkiInstitution,
            ieee: visible('.reg-inst-signout'),
        }
    };
}"""


def login_url(url: str) -> bool:
    parsed = urlsplit(url)
    path = parsed.path.lower()
    host = (parsed.hostname or "").lower()
    return (
        host in ("id.elsevier.com", "login.elsevier.com")
        or host.startswith(("auth.", "authserver.", "idp.", "fsso."))
        or bool(re.search(r"/(?:login|signin|sign-in|cas|authserver|wayf)(?:[/.]|$)", path))
        or "/institutionlogin" in path
    )


def classify_snapshot(db: str, snapshot: dict) -> AuthStatus:
    text = snapshot.get("text", "").strip()
    if snapshot.get("challenge") or re.search(
        r"are you a robot|just a moment|verify (?:you are|that you are) human",
        text, re.IGNORECASE,
    ):
        return AuthStatus(AuthState.CHALLENGE, "Manual browser verification is required.")
    if not text:
        return AuthStatus(AuthState.UNKNOWN, "The page is empty or still loading.")
    if snapshot.get("notLogged"):
        return AuthStatus(AuthState.UNAUTHENTICATED, "The download control requires sign-in.")
    if snapshot.get("institutional", {}).get(db) is True:
        return AuthStatus(
            AuthState.AUTHENTICATED,
            "A visible institutional account control was found; article entitlement is checked at download time.",
            "institutional",
        )
    if db in ("ieee", "sciencedirect") and re.search(
        r"\b(?:access provided by|access through|institutional access via)\s+\S", text, re.IGNORECASE,
    ):
        return AuthStatus(
            AuthState.AUTHENTICATED,
            "An institutional access indicator was found; article entitlement is checked at download time.",
            "institutional",
        )
    if any(re.search(pattern, text, re.IGNORECASE) for pattern in _POSITIVE.get(db, ())):
        return AuthStatus(
            AuthState.AUTHENTICATED,
            "A sign-in/access indicator was found; article entitlement is checked at download time.",
        )
    if any(re.search(pattern, text, re.IGNORECASE) for pattern in _NEGATIVE.get(db, ())):
        return AuthStatus(AuthState.UNAUTHENTICATED, "The page offers sign-in without an access indicator.")
    return AuthStatus(AuthState.UNKNOWN, "No reliable sign-in indicator was found.")


async def probe_auth(db: str, page, *, timeout: float = 5) -> AuthStatus:
    if page is None:
        return AuthStatus(AuthState.UNKNOWN, "No database page is open.")
    if page.is_closed():
        return AuthStatus(AuthState.DISCONNECTED, "The database page is closed.")
    try:
        key = id(page)
        pending = _pending_snapshots.get(key)
        if pending is None or pending[2].done():
            location = page.url
            task = asyncio.create_task(page.evaluate(_SNAPSHOT_JS))
            _pending_snapshots[key] = (page, location, task)

            def completed(done):
                current = _pending_snapshots.get(key)
                if current is not None and current[2] is done:
                    _pending_snapshots.pop(key)
                if not done.cancelled():
                    done.exception()

            task.add_done_callback(completed)
        else:
            _, location, task = pending
        # A timed-out browser command can still reply after a navigation.
        # Keep one outstanding probe per page and consume its eventual result.
        done, _ = await asyncio.wait({task}, timeout=timeout)
        if not done:
            return AuthStatus(AuthState.UNKNOWN, "The browser could not complete the authentication probe.")
        snapshot = task.result()
        if page.url != location:
            return AuthStatus(AuthState.UNKNOWN, "The page navigated during the authentication probe.")
        status = classify_snapshot(db, snapshot)
        if status.state == AuthState.CHALLENGE:
            return status
        if login_url(page.url):
            return AuthStatus(AuthState.UNAUTHENTICATED, "The browser is on a sign-in page.")
        if not database_url(db, page.url):
            return AuthStatus(AuthState.UNKNOWN, "The page is outside this database.")
        return status
    except Exception:
        state = AuthState.DISCONNECTED if page.is_closed() else AuthState.UNKNOWN
        return AuthStatus(state, "The browser could not complete the authentication probe.")


def _cookie_domain_matches(target_host: str, cookie_domain: str) -> bool:
    host = target_host.lower().lstrip(".").rstrip(".")
    dom = cookie_domain.lower().strip().rstrip(".")
    if not host or not dom:
        return False
    if dom.startswith("."):
        base = dom.lstrip(".")
        return host == base or host.endswith("." + base)
    return host == dom


def build_cookie_header(cookies: list[dict], target_host: str, target_path: str = "/") -> str:
    """Build an HTTP Cookie header for target_host/target_path from unexpired Playwright cookies."""
    now = time.time()
    matched = []
    for cookie in cookies or ():
        if not isinstance(cookie, dict):
            continue
        name = cookie.get("name")
        value = cookie.get("value")
        domain = cookie.get("domain")
        path = cookie.get("path") or "/"
        if not isinstance(name, str) or not name or not isinstance(value, str) or not isinstance(domain, str):
            continue
        if any(ch in name or ch in value for ch in ("\r", "\n")):
            continue
        expires = cookie.get("expires", -1)
        if not isinstance(expires, (int, float)) or not math.isfinite(expires) or (expires != -1 and expires <= now):
            continue
        if not _cookie_domain_matches(target_host, domain):
            continue
        if not target_path.startswith(path):
            continue
        matched.append((len(path), name, value))
    matched.sort(key=lambda item: item[0], reverse=True)
    return "; ".join(f"{name}={value}" for _, name, value in matched)


def _probe_ieee_userinfo_http(cookies: list[dict], timeout: float = 5.0) -> dict | None:
    """Call IEEE /rest/user/info with browser cookies to verify session state without opening a tab."""
    cookie_header = build_cookie_header(cookies, "ieeexplore.ieee.org", "/")
    if not cookie_header:
        return None
    req = urllib.request.Request(
        "https://ieeexplore.ieee.org/rest/user/info",
        headers={
            "Accept": "application/json, text/plain, */*",
            "Cookie": cookie_header,
            "Origin": "https://ieeexplore.ieee.org",
            "Referer": "https://ieeexplore.ieee.org/Xplore/home.jsp",
            "User-Agent": _USER_AGENT,
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            return data if isinstance(data, dict) else None
    except Exception:
        return None


async def probe_auth_from_context(
    db: str,
    context,
    *,
    probe_network: bool = True,
    timeout: float = 5.0,
) -> AuthStatus:
    """Determine auth status from browser context cookies (and lightweight HTTP probe for IEEE)."""
    if context is None or not hasattr(context, "cookies"):
        return AuthStatus(AuthState.UNKNOWN, "No database page is open.")
    try:
        all_cookies = await asyncio.wait_for(context.cookies(), timeout=min(timeout, 5.0))
    except Exception:
        return AuthStatus(AuthState.UNKNOWN, "Could not inspect browser cookies.")
    if not isinstance(all_cookies, list):
        return AuthStatus(AuthState.UNKNOWN, "Could not inspect browser cookies.")

    domains = session_domains(db)
    scoped = [
        c for c in all_cookies
        if isinstance(c, dict)
        and isinstance(c.get("domain"), str)
        and domain_matches(c["domain"], domains)
    ]
    markers = set(_AUTH_COOKIE_MARKERS.get(db, ()))
    now = time.time()
    active_auth = []
    expired_auth = []
    for cookie in scoped:
        name = cookie.get("name")
        if name not in markers:
            continue
        expires = cookie.get("expires", -1)
        valid_expiry = isinstance(expires, (int, float)) and math.isfinite(expires) and (expires == -1 or expires > now)
        if valid_expiry and cookie.get("value"):
            active_auth.append(cookie)
        elif isinstance(expires, (int, float)) and math.isfinite(expires) and expires != -1 and expires <= now:
            expired_auth.append(cookie)

    if db == "ieee":
        if probe_network and scoped:
            info = await asyncio.to_thread(_probe_ieee_userinfo_http, scoped, timeout)
            if isinstance(info, dict):
                if info.get("institute") is True:
                    return AuthStatus(
                        AuthState.AUTHENTICATED,
                        "Institutional session verified via browser cookies.",
                        "institutional",
                    )
                if any(info.get(k) is True for k in ("subscribedContent", "member", "individual")):
                    return AuthStatus(
                        AuthState.AUTHENTICATED,
                        "Authenticated IEEE session verified via browser cookies.",
                        "personal",
                    )
                if active_auth or expired_auth:
                    return AuthStatus(
                        AuthState.EXPIRED,
                        "IEEE session cookies exist in browser, but server reports the session is expired.",
                    )
                return AuthStatus(
                    AuthState.UNAUTHENTICATED,
                    "No active IEEE session (verified via browser cookies).",
                )
        if active_auth:
            access = "institutional" if any(c.get("name") == "ERIGHTS" for c in active_auth) else "unknown"
            return AuthStatus(
                AuthState.AUTHENTICATED,
                "Active IEEE session cookies detected in browser.",
                access,
            )
        if expired_auth:
            return AuthStatus(AuthState.EXPIRED, "IEEE session cookies have expired.")
        return AuthStatus(AuthState.UNAUTHENTICATED, "No IEEE login cookies found in browser.")

    if active_auth:
        access = (
            "institutional"
            if (db == "cnki" or any(c.get("name") in ("SD_REMOTEACCESS", "wasShibboleth") for c in active_auth))
            else "unknown"
        )
        return AuthStatus(
            AuthState.AUTHENTICATED,
            f"Active {db} session cookies detected in browser.",
            access,
        )
    if expired_auth:
        return AuthStatus(AuthState.EXPIRED, f"{db} session cookies have expired.")
    return AuthStatus(AuthState.UNAUTHENTICATED, f"No {db} login cookies found in browser.")
