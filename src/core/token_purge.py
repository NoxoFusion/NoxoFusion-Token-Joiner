"""Purge confirmed-dead tokens from the source tokens file during a farm run.

Scope (confirmed):
  - GET /users/@me == 401          -> invalid/expired  ("401")
  - GET /users/@me/library == 403  -> locked or banned ("locked/banned")
                                      (same rule token_checker uses)
  - gateway IDENTIFY close 4004    -> callers surface it as a dead hint;
                                      still re-confirmed via the API checks
                                      above before anything is deleted.

Anything transient (429/5xx/network) returns None — never purge on doubt.

Companion writes are unchanged: callers still flag to flagged_tokens.txt.
purge_dead_token() only removes the line from the source file; no backup
record is written.
"""
from __future__ import annotations

import os
import threading
from typing import Optional

from .utils import is_cloudflare_block

_PURGE_LOCK = threading.Lock()

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36"
)


def _line_token(line: str) -> Optional[str]:
    """Extract the token from a file line.

    Mirrors token_checker.parse_token_line (kept as a local copy to avoid a
    checker <-> purge import cycle): plain "token" or "email:pass:token".
    """
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    if ":" in line:
        token = line.split(":")[-1]
        if "." in token and len(token) > 50:
            return token
    if "." in line and len(line) > 50 and "@" not in line:
        return line
    return None


def _is_discord_json(resp) -> bool:
    """True only for a real Discord JSON body, not an HTML block/auth page.

    A 401/403 status alone is not proof: Cloudflare serves 403 HTML, proxies
    serve 401 HTML with a WWW-Authenticate challenge, and both can appear on
    any endpoint. Purging on those would delete live tokens.
    """
    try:
        content_type = (getattr(resp, "headers", None) or {}).get(
            "content-type", ""
        )
        if "application/json" not in str(content_type).lower():
            return False
        return isinstance(resp.json(), dict)
    except Exception:
        return False


def _has_auth_challenge(resp) -> bool:
    """True when the response asks for proxy/origin authentication."""
    try:
        headers = getattr(resp, "headers", None) or {}
        names = {str(key).lower() for key in headers}
        return (
            "www-authenticate" in names or "proxy-authenticate" in names
        )
    except Exception:
        return False


async def confirm_dead(token: str, proxy: Optional[str] = None) -> Optional[str]:
    """Return a reason string only when the token is confirmed unusable.

    "401"           — /users/@me says invalid/expired
    "locked/banned" — /users/@me/library says 403 (locked or banned)
    None            — live, restricted, rate-limited, or network error:
                      do NOT delete on uncertainty.
    """
    if not token:
        return None
    try:
        import httpx
        from .proxy_utils import to_httpx_proxy

        headers = {"authorization": token, "User-Agent": _UA}
        async with httpx.AsyncClient(
            timeout=12, proxy=to_httpx_proxy(proxy)
        ) as client:
            r = await client.get(
                "https://discord.com/api/v9/users/@me", headers=headers
            )
            if r.status_code == 401:
                # Proxy-auth 401 HTML is not Discord rejecting the token.
                return "401" if _is_discord_json(r) else None
            # Deviation from the D:\ reference: a transient @me (429/5xx)
            # must NEVER reach the library check. The reference called
            # /users/@me/library for every non-401 status, so a 429/5xx @me
            # followed by a 403 library would purge a live token.
            if r.status_code not in (200, 403):
                return None
            # Only the library endpoint distinguishes locked/banned
            # (token_checker rule); /users/@me 200 does not. A 403 on @me is
            # a restriction signal (not transient), so the library
            # double-check keeps the decision safe.
            r2 = await client.get(
                "https://discord.com/api/v9/users/@me/library", headers=headers
            )
            if r2.status_code == 403:
                # Cloudflare 403 HTML / proxy-auth 403 HTML say nothing
                # about the token; require a Discord JSON body.
                if not _is_discord_json(r2):
                    return None
                if is_cloudflare_block(r2) or _has_auth_challenge(r2):
                    return None
                return "locked/banned"
            return None
    except Exception:
        return None


def purge_dead_token(
    token: str,
    tokens_path: Optional[str],
    *,
    reason: str = "dead",
) -> bool:
    """Delete `token`'s line from tokens_path.

    Idempotent; returns True only when a line was actually removed.
    tokens_path None/missing -> False (caller keeps flag-only behavior).
    Thread-safe: lock + atomic tmp/os.replace rewrite.
    """
    if not token or not tokens_path:
        return False
    with _PURGE_LOCK:
        try:
            with open(tokens_path, "r", encoding="utf-8") as f:
                lines = f.readlines()
        except (FileNotFoundError, OSError):
            return False

        keep: list = []
        removed = False
        for line in lines:
            if not removed and _line_token(line) == token:
                removed = True
                continue
            keep.append(line)
        if not removed:
            return False

        tmp = tokens_path + ".purge.tmp"
        try:
            with open(tmp, "w", encoding="utf-8", newline="") as f:
                f.writelines(keep)
            os.replace(tmp, tokens_path)
        except OSError:
            try:
                os.remove(tmp)
            except OSError:
                pass
            return False
    return True


async def sweep_dead_tokens(
    tokens_path: Optional[str],
    proxy_for=None,
    *,
    concurrency: int = 10,
) -> dict:
    """Check EVERY token line in the source file (flagged ones included)
    and purge confirmed-dead lines (401 / locked+banned).

    Why: dead tokens from previous runs are excluded from active lists up
    front, so failure-time purge hooks never see them again — they ride
    along in tokens.txt forever. This startup sweep closes that gap.

    Returns {token: reason} for tokens actually removed from the file.
    Flag bookkeeping stays with the caller — this only guarantees the file
    stops carrying dead weight between runs.
    """
    import asyncio

    if not tokens_path:
        return {}
    try:
        with open(tokens_path, "r", encoding="utf-8") as f:
            candidates = []
            for line in f:
                tok = _line_token(line)
                if tok:
                    candidates.append(tok)
    except (FileNotFoundError, OSError):
        return {}
    if not candidates:
        return {}

    sem = asyncio.Semaphore(concurrency)

    async def _one(tok: str):
        async with sem:
            proxy = None
            if proxy_for is not None:
                try:
                    proxy = proxy_for(tok)
                except Exception:
                    proxy = None
            reason = await confirm_dead(tok, proxy)
            if not reason:
                return None
            if purge_dead_token(tok, tokens_path, reason=reason):
                return (tok, reason)
            return None

    results = await asyncio.gather(*(_one(t) for t in candidates))
    return {tok: reason for r in results if r is not None for tok, reason in (r,)}
