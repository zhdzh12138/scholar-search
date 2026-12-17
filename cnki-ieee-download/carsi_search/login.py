"""Bounded, read-only login observation. Never retain tickets or cookie values."""

import asyncio
import hashlib
import re
from collections import Counter
from urllib.parse import urlsplit

from .auth import AuthState, AuthStatus, login_url, probe_auth


def safe_location(url: str) -> str:
    """Authentication tickets may occur in paths as well as queries."""
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return "other"
        origin = f"{parsed.scheme}://{parsed.hostname}"
        path = parsed.path
        if parsed.hostname == "id.elsevier.com" and path.endswith("/authorization.ping"):
            path = "/[redacted]/authorization.ping"
        elif path not in ("/", "/kns8s/search", "/Xplore/home.jsp", "/ps/"):
            path = "/[redacted]" if path else ""
        return origin + path
    except ValueError:
        return "other"


async def observe_login(db: str, page, *, seconds: float = 5) -> tuple[AuthStatus, dict]:
    """Observe one page without navigating, submitting forms, or changing storage."""
    navigations = Counter()
    events = []

    def record(event):
        if len(events) < 20:
            events.append(event)

    def on_navigation(frame):
        if frame == page.main_frame:
            location = safe_location(frame.url)
            parsed = urlsplit(frame.url)
            # Distinct IdP steps must not collapse into one redacted endpoint.
            fingerprint = hashlib.sha256(
                f"{parsed.scheme}://{parsed.hostname}{parsed.path}".encode(),
            ).digest()
            navigations[fingerprint] += 1
            record({"kind": "navigation", "location": location})

    def on_response(response):
        try:
            if response.request.is_navigation_request() and response.request.frame == page.main_frame:
                record({"kind": "document", "location": safe_location(response.url), "status": response.status})
        except Exception:
            pass

    def on_failed(request):
        failure = request.failure or ""
        match = re.search(r"\bnet::ERR_[A-Z_]+\b", failure)
        record({
            "kind": "request_failed", "location": safe_location(request.url),
            "reason": match.group(0) if match else "NETWORK_ERROR",
        })

    listeners = (
        ("framenavigated", on_navigation),
        ("response", on_response),
        ("requestfailed", on_failed),
    )
    for event, callback in listeners:
        page.on(event, callback)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + seconds
    try:
        while True:
            remaining = max(0, deadline - loop.time())
            status = await probe_auth(db, page, timeout=max(0.05, min(1, remaining)))
            if status.state in (AuthState.AUTHENTICATED, AuthState.CHALLENGE, AuthState.DISCONNECTED):
                break
            # Four returns to one endpoint within this bounded observation
            # window distinguish rapid loops from a normal multi-hop SSO flow.
            if navigations and max(navigations.values()) >= 4 and login_url(page.url):
                status = AuthStatus(
                    AuthState.REDIRECT_LOOP,
                    "Repeated top-level authentication navigation was observed. No form was submitted by this tool.",
                )
                break
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            if status.state == AuthState.UNAUTHENTICATED and not login_url(page.url) and not navigations:
                break
            await asyncio.sleep(min(0.25, remaining))
    finally:
        for event, callback in listeners:
            page.remove_listener(event, callback)
    return status, {
        "location": safe_location(page.url),
        "navigation_count": sum(navigations.values()),
        "events": events,
    }
