"""core/contracts.py: Domain types and error classification.

Centralizes all classification so callers no longer parse error strings
to decide what to do (retry, evict token, drop invite, etc.).
"""
from __future__ import annotations

import enum
from dataclasses import dataclass, field
from typing import Optional, Dict, Any


class FailureKind(str, enum.Enum):
    """Categorized reasons a join attempt can fail.

    Membership in RETRYABLE determines whether a join attempt may be retried.
    """
    TOKEN_INVALID = "token_invalid"        # 401 -> verify @me before flag
    TOKEN_UNVERIFIED = "token_unverified"  # 403 + verify/40002 -> flag
    TOKEN_LOCKED = "token_locked"          # reserved: confirmed account-level lock
    JOIN_FORBIDDEN = "join_forbidden"      # 403 generic -> NOT token fault
    INVITE_INVALID = "invite_invalid"      # 10006 / expired
    CAPTCHA_REQUIRED = "captcha_required"  # captcha_key missing -> solve
    CAPTCHA_FAILED = "captcha_failed"      # captcha solve itself failed
    RATE_LIMITED = "rate_limited"          # 429
    CLOUDFLARE = "cloudflare"              # 403/503 + cf-ray
    UNKNOWN_MESSAGE_10008 = "unknown_message_10008"  # 10008 - retryable
    NETWORK = "network"                    # transport/timeout
    MAX_GUILDS = "max_guilds"              # 30001
    MFA_REQUIRED = "mfa_required"          # mfa required
    SERVER_ERROR = "server_error"          # 5xx
    CANCELLED = "cancelled"                # asyncio CancelledError
    UNKNOWN = "unknown"                    # unclassified


# Failure kinds where the failure is on the token itself (immediate flag).
# Only TOKEN_INVALID (verified via @me=401) and TOKEN_UNVERIFIED (explicit
# verification requirement) are safe to flag. MFA_REQUIRED and JOIN_FORBIDDEN
# are NOT token faults — they are request/guild-level issues.
TOKEN_FATAL_KINDS = frozenset({
    FailureKind.TOKEN_INVALID,
    FailureKind.TOKEN_UNVERIFIED,
})

# Failure kinds that should not auto-flag the token; may evict the env.
ENV_BAD_KINDS = frozenset({
    FailureKind.RATE_LIMITED,
    FailureKind.UNKNOWN_MESSAGE_10008,
    FailureKind.CLOUDFLARE,
    FailureKind.NETWORK,
    FailureKind.SERVER_ERROR,
    FailureKind.UNKNOWN,
    FailureKind.JOIN_FORBIDDEN,
    FailureKind.MFA_REQUIRED,
})

# Failure kinds the caller should retry (backoff/refresh + new attempt).
RETRYABLE_KINDS = frozenset({
    FailureKind.RATE_LIMITED,
    FailureKind.UNKNOWN_MESSAGE_10008,
    FailureKind.NETWORK,
    FailureKind.SERVER_ERROR,
    FailureKind.CAPTCHA_REQUIRED,
    FailureKind.CAPTCHA_FAILED,
})


@dataclass
class GatewayIdentity:
    """Identity captured from Discord Gateway READY event.

    The only source of truth for session_id used to advertise an active
    WebSocket connection. session_id must NEVER be synthesized.
    """
    session_id: Optional[str] = None
    analytics_token: Optional[str] = None
    sequence: Optional[int] = None  # Gateway sequence 's' for heartbeat
    ws_connected: bool = False


@dataclass
class CaptchaChallenge:
    """One captcha challenge issued by Discord.

    All fields are populated from the captcha_required response; none
    should be reused across attempts.
    """
    rqdata: Optional[str] = None
    rqtoken: Optional[str] = None
    session_id: Optional[str] = None
    sitekey: Optional[str] = None


@dataclass
class JoinAttemptContext:
    """Snapshot identity for a single join attempt.

    Frozen so the attempt cannot accidentally mutate values mid-flight.
    """
    invite_code: str
    gateway: GatewayIdentity
    token: Optional[str] = None
    captcha: Optional[CaptchaChallenge] = None
    captcha_key: Optional[str] = None
    build_number: Optional[int] = None
    context_b64: Optional[str] = None
    fingerprint: Optional[str] = None
    attempt_index: int = 0

    def body_session_id(self) -> Optional[str]:
        """Decide which session_id to send in the join POST body.

        Policy:
          - If a captcha challenge issued a session_id, that session_id
            MUST be used (Discord requires header/body consistency).
          - Otherwise, the Gateway READY session_id is used.
          - Never synthesize a UUID.
        """
        if self.captcha and self.captcha.session_id:
            return self.captcha.session_id
        return self.gateway.session_id

    def captcha_header_session_id(self) -> Optional[str]:
        """Session id sent in x-captcha-session-id header (if any)."""
        return self.captcha.session_id if self.captcha else None


@dataclass
class JoinOutcome:
    """Result of a join attempt, classification included."""
    success: bool
    kind: FailureKind = FailureKind.UNKNOWN
    http_status: Optional[int] = None
    discord_code: Optional[int] = None
    error: Optional[str] = None
    raw: Optional[Dict[str, Any]] = None
    guild: Optional[Dict[str, Any]] = None
    used_captcha: bool = False
    captcha_challenge: Optional[CaptchaChallenge] = None
    should_retry: bool = False
    flag_token: bool = False
    evict_env: bool = False
    retry_after: Optional[float] = None
    extras: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def ok(cls, raw: Dict[str, Any], *, used_captcha: bool = False,
           guild: Optional[Dict[str, Any]] = None) -> "JoinOutcome":
        return cls(success=True, raw=raw, used_captcha=used_captcha, guild=guild)

    @classmethod
    def fail(cls, kind: FailureKind, *, http_status: Optional[int] = None,
             discord_code: Optional[int] = None, error: Optional[str] = None,
             raw: Optional[Dict[str, Any]] = None,
             used_captcha: bool = False,
             retry_after: Optional[float] = None,
             captcha_challenge: Optional[CaptchaChallenge] = None) -> "JoinOutcome":
        out = cls(
            success=False,
            kind=kind,
            http_status=http_status,
            discord_code=discord_code,
            error=error,
            raw=raw,
            used_captcha=used_captcha,
            captcha_challenge=captcha_challenge,
            flag_token=kind in TOKEN_FATAL_KINDS,
            evict_env=kind in ENV_BAD_KINDS,
            retry_after=retry_after,
        )
        out.should_retry = kind in RETRYABLE_KINDS
        return out

    def to_dict(self) -> Dict[str, Any]:
        return {
            "success": self.success,
            "error": self.error,
            "http_status": self.http_status,
            "code": self.discord_code,
            "kind": self.kind.value,
            "used_captcha": self.used_captcha,
            "guild": self.guild,
            "should_retry": self.should_retry,
            "flag_token": self.flag_token,
            "evict_env": self.evict_env,
            "retry_after": self.retry_after,
            **self.extras,
        }