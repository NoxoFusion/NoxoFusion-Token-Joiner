"""core/join_attempt.py: Single attempt of joining an invite.

This module encapsulates the 10008 invariant:
 - The body session_id and the x-captcha-session-id header MUST match.
 - session_id is sourced from JoinAttemptContext; never synthesized.
 - A 10008 response carries no flag-token decision; it triggers a refresh
   of identity/context for retry.
 - Errors are classified into FailureKind via response status/code.
"""
from __future__ import annotations

# Module-level context cache: invite_code -> (context_b64, guild_meta, timestamp)
import time as _time
_CONTEXT_CACHE: dict = {}
_CONTEXT_CACHE_TTL = 300  # 5 minutes

import asyncio
import base64
import json
import random
from typing import Optional, Dict, Any

from .contracts import (
    FailureKind,
    GatewayIdentity,
    CaptchaChallenge,
    JoinAttemptContext,
    JoinOutcome,
)
from .proxy_utils import proxy_id_for
from .utils import get_timeout, is_cloudflare_block
from .fingerprints import human_delay


async def _fetch_context(
    session,
    invite_code: str,
    header_builder,
    fingerprint: str,
) -> Optional[Dict[str, Any]]:
    """Fetch invite preview. Returns dict with context_b64 + guild info or None."""
    # Check cache first.
    cached = _CONTEXT_CACHE.get(invite_code)
    if cached is not None:
        cached_result, cached_ts = cached
        if _time.time() - cached_ts < _CONTEXT_CACHE_TTL:
            return cached_result
        _CONTEXT_CACHE.pop(invite_code, None)

    try:
        url = (
            f"https://discord.com/api/v9/invites/{invite_code}"
            f"?inputValue={invite_code}&with_counts=true"
            f"&with_expiration=true&with_permissions=true"
        )
        headers = await header_builder.build(
            fp=fingerprint or "",
            context={"location": "Accept Invite Page"},
            referrer=f"https://discord.com/invite/{invite_code}",
        )
        resp = await session.get(url, headers=headers, timeout=get_timeout(15))
        if resp.status_code != 200:
            return None
        data = resp.json()
        guild_id = data.get("guild", {}).get("id")
        channel_id = data.get("channel", {}).get("id")
        invite_type = data.get("type", 0)
        guild_name = data.get("guild", {}).get("name", "Unknown")
        member_count = data.get("approximate_member_count", 0)
        context_props = {
            "location": "Join Guild",
            "location_guild_id": str(guild_id),
            "location_channel_id": str(channel_id),
            "location_channel_type": int(invite_type) if str(invite_type).isdigit() else 0,
        }
        context_b64 = base64.b64encode(
            json.dumps(context_props, separators=(",", ":")).encode()
        ).decode()
        result = {
            "context_b64": context_b64,
            "guild_id": guild_id,
            "channel_id": channel_id,
            "guild_name": guild_name,
            "member_count": member_count,
        }
        _CONTEXT_CACHE[invite_code] = (result, _time.time())
        return result
    except Exception:
        return None


def _classify_response(
    status: int,
    data: Dict[str, Any],
    retry_after: Optional[float] = None,
) -> JoinOutcome:
    """Map HTTP status + Discord error code to JoinOutcome.

    Order matters:
      1. Rate limit (429)
      2. MFA (must be before generic 403)
      3. 401 → TOKEN_INVALID (caller verifies via @me)
      4. 403 + verification → TOKEN_UNVERIFIED
      5. 403 generic → JOIN_FORBIDDEN (NOT token fault)
      6. 5xx → SERVER_ERROR
      7. Discord error codes
      8. Unknown
    """
    code = data.get("code") if isinstance(data, dict) else None
    msg = (data.get("message", "") if isinstance(data, dict) else "") or ""

    # 1. Rate limit
    if status == 429:
        return JoinOutcome.fail(
            FailureKind.RATE_LIMITED, http_status=429,
            discord_code=code, error=msg, retry_after=retry_after,
        )

    # 2. MFA — MUST be before generic 403
    if isinstance(data, dict) and data.get("mfa"):
        return JoinOutcome.fail(
            FailureKind.MFA_REQUIRED, http_status=status,
            error="MFA required",
        )

    # 3. 401 → TOKEN_INVALID (caller will verify via @me before flagging)
    if status == 401:
        return JoinOutcome.fail(
            FailureKind.TOKEN_INVALID, http_status=401,
            discord_code=code, error=msg,
        )

    # 4-5. 403
    if status == 403:
        # 4. Explicit verification requirement
        if "verify" in msg.lower() or code == 40002:
            return JoinOutcome.fail(
                FailureKind.TOKEN_UNVERIFIED, http_status=403,
                discord_code=code, error=msg,
            )
        # Guild restricted invite links — skip invite immediately
        if code == 400002:
            return JoinOutcome.fail(
                FailureKind.INVITE_INVALID, http_status=403,
                discord_code=code, error=msg,
            )
        # 5. Generic 403 → JOIN_FORBIDDEN (guild/invite denied, NOT token fault)
        return JoinOutcome.fail(
            FailureKind.JOIN_FORBIDDEN, http_status=403,
            discord_code=code, error=msg,
        )

    # 6. 5xx
    if 500 <= status < 600:
        return JoinOutcome.fail(
            FailureKind.SERVER_ERROR, http_status=status,
            discord_code=code, error=msg,
        )

    # 7. Discord error codes
    if code == 10008:
        return JoinOutcome.fail(
            FailureKind.UNKNOWN_MESSAGE_10008, http_status=status,
            discord_code=code, error=msg,
        )

    if code == 10006:
        return JoinOutcome.fail(
            FailureKind.INVITE_INVALID, http_status=status,
            discord_code=code, error=msg,
        )

    # Invite expired / unknown invite without code → also permanent invalid
    low = msg.lower()
    if "expired" in low or "unknown invite" in low or "invalid invite" in low:
        return JoinOutcome.fail(
            FailureKind.INVITE_INVALID, http_status=status,
            discord_code=code, error=msg,
        )

    if code == 30001:
        return JoinOutcome.fail(
            FailureKind.MAX_GUILDS, http_status=status,
            discord_code=code, error=msg,
        )

    # 8. Generic join failure.
    return JoinOutcome.fail(
        FailureKind.UNKNOWN, http_status=status,
        discord_code=code, error=msg, raw=data if isinstance(data, dict) else None,
    )


def describe_failure(
    outcome,
    *,
    mode: str = "safe",
    attempt_index: int = 0,
    proxy: Optional[str] = None,
    has_gateway: bool = False,
    used_captcha: bool = False,
) -> Dict[str, Any]:
    """Log-safe summary of a failed JoinOutcome.

    Returns only structured fields (kind, http_status, discord_code,
    attempt_index, mode, proxy_id, has_gateway, used_captcha,
    retry_after). Never includes the token, the raw proxy, or the
    outcome's error text — callers log their own previews if needed.
    Unknown Discord codes (e.g. 10080) keep their discord_code here
    even though their kind is UNKNOWN/JOIN_FORBIDDEN.
    """
    kind = getattr(outcome, "kind", None)
    if hasattr(kind, "value"):
        kind_value = kind.value
    elif kind is not None:
        kind_value = str(kind)
    else:
        kind_value = FailureKind.UNKNOWN.value
    return {
        "kind": kind_value,
        "http_status": getattr(outcome, "http_status", None),
        "discord_code": getattr(outcome, "discord_code", None),
        "attempt_index": attempt_index,
        "mode": mode,
        "proxy_id": proxy_id_for(proxy),
        "has_gateway": bool(has_gateway),
        "used_captcha": bool(used_captcha),
        "retry_after": getattr(outcome, "retry_after", None),
    }


async def attempt_join_once(
    *,
    session,
    header_builder,
    fingerprint: str,
    ctx: JoinAttemptContext,
    fetch_context: bool = True,
    min_interval_seconds: float = 0.0,
) -> JoinOutcome:
    """Run one POST /invites/<code> using the identity in `ctx`.

    Returns a JoinOutcome. Never raises for HTTP/Discord errors.
    Only asyncio.CancelledError propagates.
    """
    # Fetch context (skip in fast_mode).
    context_b64 = ctx.context_b64
    guild_meta: Optional[Dict[str, Any]] = None
    if fetch_context:
        fetched = await _fetch_context(session, ctx.invite_code, header_builder, fingerprint)
        if fetched:
            context_b64 = fetched["context_b64"]
            guild_meta = fetched

    # Build headers.
    context_dict = {"location": "Join Guild"} if context_b64 else {"location": "Accept Invite Page"}
    headers = await header_builder.build(
        fp=fingerprint or "",
        context=context_dict,
        referrer=f"https://discord.com/invite/{ctx.invite_code}",
    )
    if context_b64:
        headers["x-context-properties"] = context_b64

    # Authorization header — REQUIRED for Discord API.
    if ctx.token:
        headers["authorization"] = ctx.token

    # Captcha headers.
    if ctx.captcha_key:
        headers["x-captcha-key"] = ctx.captcha_key
        if ctx.captcha and ctx.captcha.rqtoken:
            headers["x-captcha-rqtoken"] = ctx.captcha.rqtoken
        cap_sid = ctx.captcha_header_session_id()
        if cap_sid:
            headers["x-captcha-session-id"] = cap_sid

    # Gateway proof.
    if ctx.gateway.session_id:
        headers["x-discord-session-id"] = ctx.gateway.session_id

    # Body session_id MUST match x-captcha-session-id when captcha present,
    # otherwise it's the Gateway READY session_id.
    body_sid = ctx.body_session_id()
    payload: Dict[str, Any] = {}
    if body_sid:
        payload["session_id"] = body_sid

    # Minimum interval (anti-burst).
    if min_interval_seconds > 0:
        await asyncio.sleep(min_interval_seconds + random.uniform(0, 0.1))

    # Human reading invite preview.
    await asyncio.sleep(human_delay(800, 2500))

    url = f"https://discord.com/api/v9/invites/{ctx.invite_code}"
    try:
        resp = await session.post(url, headers=headers, json=payload, timeout=get_timeout(30))
    except asyncio.CancelledError:
        raise
    except Exception as e:
        return JoinOutcome.fail(FailureKind.NETWORK, error=str(e))

    if is_cloudflare_block(resp):
        return JoinOutcome.fail(
            FailureKind.CLOUDFLARE, http_status=resp.status_code,
            error="Cloudflare blocked the request",
        )

    # Parse JSON (allow empty body on some success responses).
    try:
        data = resp.json() if resp.text else {}
    except (ValueError, json.JSONDecodeError):
        return JoinOutcome.fail(
            FailureKind.UNKNOWN, http_status=resp.status_code,
            error=f"non-json response: {(resp.text or '')[:120]}",
        )

    # Captcha required.
    if isinstance(data, dict) and ("captcha_key" in data or data.get("captcha_required")):
        challenge = CaptchaChallenge(
            rqdata=data.get("captcha_rqdata"),
            rqtoken=data.get("captcha_rqtoken"),
            session_id=data.get("captcha_session_id"),
            sitekey=data.get("captcha_sitekey"),
        )
        out = JoinOutcome.fail(
            FailureKind.CAPTCHA_REQUIRED,
            http_status=resp.status_code, error="captcha required",
            captcha_challenge=challenge,
        )
        return out

    # 2xx
    if 200 <= resp.status_code < 300:
        guild = None
        if isinstance(data, dict):
            guild = data.get("guild")
        return JoinOutcome.ok(data, guild=guild, used_captcha=bool(ctx.captcha_key))

    # Rate limit dual-source: body first, then header.
    retry_after = None
    if resp.status_code == 429:
        try:
            retry_after = float(data.get("retry_after", 0)) if isinstance(data, dict) else None
        except (TypeError, ValueError):
            retry_after = None
        if retry_after is None:
            ra_header = resp.headers.get("Retry-After")
            if ra_header:
                try:
                    retry_after = float(ra_header)
                except ValueError:
                    retry_after = None

    outcome = _classify_response(resp.status_code, data, retry_after)
    # Surface last full response for the caller.
    outcome.extras["raw_response"] = json.dumps(data)[:300]
    if guild_meta:
        outcome.extras["guild_name"] = guild_meta.get("guild_name")

    return outcome