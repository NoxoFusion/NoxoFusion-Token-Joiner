"""ui/log.py: Structured logging with category prefixes for rotate mode.

Uses a single RichUI singleton shared with main.py.
"""
from ui.rich_ui import RichUI
from ui.color import NexusColor

# Singleton — main.py sets this via set_ui() before any logging.
_ui = RichUI()


def set_ui(ui: RichUI):
    """Set the shared UI instance (called by main.py at startup)."""
    global _ui
    _ui = ui


def get_ui() -> RichUI:
    """Get the shared UI instance."""
    return _ui


class Log:
    """Structured logging with category prefixes.

    Each log line: [HH:MM:SS] [EMOJI CATEGORY] message
    The [EMOJI CATEGORY] message portion is colored per CATEGORY_COLORS;
    the timestamp stays uncolored.
    Categories: INIT, WARMUP, JOIN, FAIL, HTTP, CAPTCHA, HEARTBEAT,
    CLOUDFLARE, WAIT, REST, EVICT, WARN, DEBUG, BYPASS.
    """

    CATEGORIES = {
        "INIT":       "⚙️ ",
        "WARMUP":     "🔄",
        "JOIN":       "✓ ",
        "FAIL":       "✗ ",
        "HTTP":       "🌐",
        "CAPTCHA":    "🤖",
        "HEARTBEAT":  "💓",
        "CLOUDFLARE": "☁️ ",
        "WAIT":       "⏳",
        "REST":       "💤",
        "EVICT":      "🚫",
        "WARN":       "⚠ ",
        "DEBUG":      "🔍",
        "BYPASS":     "🛠️",
    }

    # Category → ANSI color. White = neutral/info, yellow = caution,
    # red = hard failure, green = verified success.
    CATEGORY_COLORS = {
        "INIT":       NexusColor.WHITE,
        "WARMUP":     NexusColor.WHITE,
        "WAIT":       NexusColor.WHITE,
        "REST":       NexusColor.WHITE,
        "HEARTBEAT":  NexusColor.WHITE,
        "DEBUG":      NexusColor.WHITE,
        "BYPASS":     NexusColor.WHITE,
        "HTTP":       NexusColor.WHITE,
        "JOIN":       NexusColor.GREEN,
        "WARN":       NexusColor.YELLOW,
        "CAPTCHA":    NexusColor.YELLOW,
        "CLOUDFLARE": NexusColor.YELLOW,
        "EVICT":      NexusColor.YELLOW,
        "FAIL":       NexusColor.RED,
    }

    @classmethod
    def emit(cls, category: str, message: str) -> None:
        emoji = cls.CATEGORIES.get(category, "  ")
        color = cls.CATEGORY_COLORS.get(category, "")
        _ui.add_log(f"{color}[{emoji} {category}] {message}{NexusColor.RESET}")

    # ============ Convenience methods ============

    @classmethod
    def init(cls, msg: str):
        cls.emit("INIT", msg)

    @classmethod
    def warmup(cls, idx: int, total: int, token_preview: str, msg: str):
        cls.emit("WARMUP", f"[{idx+1}/{total}] {token_preview} {msg}")

    @classmethod
    def warmup_extended_start(cls, duration: int):
        cls.emit("WARMUP", f"extended burst starting ({duration}s)")

    @classmethod
    def warmup_extended_progress(cls, elapsed: int, total: int, calls: int):
        cls.emit("WARMUP", f"burst progress: {elapsed}s/{total}s ({calls} calls)")

    @classmethod
    def warmup_extended_done(cls, calls: int, elapsed: float):
        cls.emit("WARMUP", f"burst done: {calls} calls in {elapsed:.1f}s")

    @classmethod
    def warmup_extended_error(cls, err: str):
        cls.emit("WARMUP", f"burst call failed: {err}")

    @classmethod
    def build_start(cls, token_preview: str, full_burst: bool):
        cls.emit("WARMUP", f"{token_preview} build START (burst={full_burst})")

    @classmethod
    def build_burst_start(cls, duration: int):
        cls.emit("WARMUP", f"running burst {duration}s")

    @classmethod
    def build_burst_done(cls):
        cls.emit("WARMUP", "burst finished, starting heartbeat")

    @classmethod
    def build_burst_error(cls, err: str):
        cls.emit("WARMUP", f"burst error: {err}")

    @classmethod
    def build_heartbeat_started(cls):
        cls.emit("WARMUP", "heartbeat started, validating WS...")

    @classmethod
    def build_validate_failed(cls):
        cls.emit("WARMUP", "WS validation FAILED — build aborted")

    @classmethod
    def build_complete(cls):
        cls.emit("WARMUP", "build COMPLETE, env ready")

    @classmethod
    def validate_ws_alive_start(cls, ws_alive: bool, has_session_id):
        cls.emit("WARMUP", f"validate: ws_alive={ws_alive} sid={has_session_id}")

    @classmethod
    def validate_send_presence_failed(cls, err: str):
        cls.emit("WARMUP", f"validate: send_presence failed: {err}")

    @classmethod
    def validate_ready_received(cls, sid_prefix: str):
        cls.emit("WARMUP", f"validate: READY received (sid={sid_prefix}...)")

    @classmethod
    def validate_waiting_for_ready(cls, secs: float):
        cls.emit("WARMUP", f"validate: waiting {secs:.1f}s for READY...")

    @classmethod
    def validate_sleep_error(cls, err: str):
        cls.emit("WARMUP", f"validate: sleep error: {err}")

    @classmethod
    def validate_result(cls, has_ready: bool):
        cls.emit("WARMUP", f"validate result: READY={'received' if has_ready else 'NOT received'}")

    @classmethod
    def join_start(cls, invite: str, fast_mode: bool):
        cls.emit("JOIN", f"start: invite={invite} fast_mode={fast_mode}")

    @classmethod
    def join_success(cls, idx: int, total: int, token_preview: str,
                     guild_name: str, captcha: bool = False,
                     source: str = "api"):
        """Log a verified join.

        source="api"     → green (Discord returned 2xx on the join POST).
        source="browser" → yellow + [browser] tag (browser-side join, no
                           verified API response).
        """
        tag = " [captcha]" if captcha else ""
        msg = f"[{idx+1}/{total}] {token_preview} → {guild_name}{tag}"
        if source == "browser":
            _ui.add_log(
                f"{NexusColor.YELLOW}[✓ JOIN] {msg} [browser]{NexusColor.RESET}"
            )
        else:
            cls.emit("JOIN", msg)

    @classmethod
    def join_fail(cls, token_preview: str, err_kind: str, raw: str = ""):
        msg = f"{token_preview} — {err_kind}"
        if raw:
            msg += f": {raw[:80]}"
        cls.emit("FAIL", msg)

    @classmethod
    def join_retry(cls, attempt: int, max_attempts: int):
        cls.emit("JOIN", f"Attempt {attempt}/{max_attempts}: retrying...")

    @classmethod
    def wait(cls, token_preview: str, secs: float, kind: str = "normal"):
        cat = "REST" if kind == "rest" else "WAIT"
        cls.emit(cat, f"{token_preview} {secs:.0f}s")

    @classmethod
    def http_request(cls, method: str, url: str, timeout: int = None):
        t = f" (timeout {timeout}s)" if timeout else ""
        cls.emit("HTTP", f"{method} {url}{t}")

    @classmethod
    def http_response(cls, status: int):
        level = "error" if status >= 400 else "step"
        cls.emit("HTTP", f"response: {status}")

    @classmethod
    def http_context(cls, msg: str):
        cls.emit("HTTP", msg)

    @classmethod
    def heartbeat(cls, token_preview: str, action: str, detail: str = ""):
        msg = f"{token_preview} {action}"
        if detail:
            msg += f" ({detail})"
        cls.emit("HEARTBEAT", msg)

    @classmethod
    def heartbeat_dead(cls, token_preview: str):
        cls.emit("HEARTBEAT", f"{token_preview} WS dead — reconnecting")

    @classmethod
    def heartbeat_reconnect_failed(cls, token_preview: str, err_type: str, attempt: int):
        cls.emit("HEARTBEAT",
                 f"{token_preview} reconnect failed ({attempt}/3): {err_type}")

    @classmethod
    def heartbeat_flagged(cls, token_preview: str):
        cls.emit("HEARTBEAT", f"{token_preview} flagged after 3 fails")

    @classmethod
    def cloudflare(cls, token_preview: str):
        cls.emit("CLOUDFLARE", f"{token_preview} blocked (HTTP 403 + cf-ray)")
        cls.emit("CLOUDFLARE", "→ use proxy or wait 15-60 min")

    @classmethod
    def evict(cls, token_preview: str, reason: str):
        cls.emit("EVICT", f"{token_preview} — {reason}")

    @classmethod
    def bypass(cls, msg: str):
        cls.emit("BYPASS", msg)

    @classmethod
    def captcha_start(cls):
        cls.emit("CAPTCHA", "launching browser solver...")

    @classmethod
    def captcha_done(cls, secs: float):
        cls.emit("CAPTCHA", f"solved in {secs:.1f}s")

    @classmethod
    def captcha_fail(cls, err: str):
        cls.emit("CAPTCHA", f"failed: {err[:80]}")

    @classmethod
    def rebuild(cls, token_preview: str, reason: str = ""):
        msg = f"{token_preview} rebuilding env"
        if reason:
            msg += f" ({reason})"
        cls.emit("WARMUP", msg)

    @classmethod
    def phase(cls, name: str, msg: str):
        cls.emit("INIT", f"Phase {name} — {msg}")

    @classmethod
    def debug(cls, msg: str):
        cls.emit("DEBUG", msg)

    @classmethod
    def warn(cls, msg: str):
        cls.emit("WARN", msg)

    @classmethod
    def token_event(cls, token_preview: str, state: str, detail: str = ""):
        msg = f"{token_preview} → {state}"
        if detail:
            msg += f" ({detail})"
        cls.emit("WARMUP", msg)

    @classmethod
    def cursor_decision(cls, reason: str, token_preview: str = ""):
        msg = reason
        if token_preview:
            msg += f": {token_preview}"
        cls.emit("DEBUG", msg)

    @classmethod
    def token_phase(cls, token_preview: str, phase: str, detail: str = ""):
        msg = f"{token_preview} → PHASE: {phase}"
        if detail:
            msg += f" ({detail})"
        cls.emit("WARMUP", msg)
