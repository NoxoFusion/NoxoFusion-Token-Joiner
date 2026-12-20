import os
import sys
import re
import asyncio
import time
import random
import json
import shutil
import ctypes
import threading
import warnings
from typing import Dict, Optional
from concurrent.futures import ThreadPoolExecutor, as_completed
from threading import Lock

# Suppress ALL asyncio warnings about unclosed resources
warnings.filterwarnings("ignore", category=ResourceWarning)
warnings.filterwarnings("ignore", category=DeprecationWarning)
import logging
logging.getLogger('asyncio').setLevel(logging.CRITICAL)

# Suppress stderr output for subprocess cleanup warnings
if sys.platform == 'win32':
    import msvcrt
    import ctypes.wintypes

_script_dir = os.path.dirname(os.path.abspath(__file__))
_original_cwd = os.getcwd()
_src_dir = os.path.join(_script_dir, "src")
if _src_dir not in sys.path:
    sys.path.insert(0, _src_dir)
from ui.color import NexusColor
from ui.gradient import GradientPrinter
from ui.log import Log, get_ui
from core.joiner import DiscordJoiner
from core.fingerprints import BrowserProfileFactory
from core.env_cache import (
    EnvironmentCache,
    TokenEnvironment,
    load_flagged_tokens,
    load_proxy_assignment,
)
from core.proxy_pool import ProxyPool
from proxy_checker import check_proxies, filter_healthy_proxies, load_proxies
from token_checker import check_tokens, load_tokens
from core.rotation import WarmupScheduler, has_work
from core.token_purge import confirm_dead, purge_dead_token, sweep_dead_tokens


# Shared UI instance (set at startup via ui/log.py singleton)
_ui = get_ui()


# ==================== GEO WARMUP ====================
async def warm_geo_for(proxies):
    """Pre-resolve timezone/locale for every proxy's exit IP.

    Must run BEFORE profiles are created: BrowserProfileFactory falls back to a
    random locale/timezone when the geo cache is cold, which would put e.g. an
    America/New_York browser behind a German IP.
    """
    try:
        from core.geo import warm_geo
        pl = list(proxies or [])
        if not pl:
            pl = [None]  # local IP still gets resolved
        n = await warm_geo(pl)
        if n:
            print(f" {NexusColor.GREEN}✔{NexusColor.RESET} Geo-resolved {NexusColor.LIGHTBLUE}{n}{NexusColor.RESET} exit IP(s) (timezone/locale locked)")
    except Exception as e:
        print(f" {NexusColor.YELLOW}⚠{NexusColor.RESET} Geo warmup skipped: {e}")


# ==================== GLOBAL STATS ====================
class GlobalStats:
    """Global statistics for dynamic title bar."""
    def __init__(self):
        self.joined = 0
        self.failed = 0
        self.start_time = time.time()
        self.lock = asyncio.Lock()
        self._thread_lock = threading.Lock()
        self.title_thread = None
        self.running = False

    async def increment_joined(self):
        async with self.lock:
            self.joined += 1

    async def increment_failed(self):
        async with self.lock:
            self.failed += 1

    def get_stats(self):
        with self._thread_lock:
            elapsed = time.time() - self.start_time
            return self.joined, self.failed, elapsed

    def start_title_updater(self):
        """Start dynamic title bar updater thread."""
        if os.name == 'nt':  # Windows only
            self.running = True
            self.title_thread = threading.Thread(target=self._update_title, daemon=True)
            self.title_thread.start()

    def stop_title_updater(self):
        """Stop dynamic title bar updater."""
        self.running = False

    def _update_title(self):
        """Update Windows title bar with stats."""
        while self.running:
            try:
                joined, failed, elapsed = self.get_stats()
                title = f"NoxoFusion Token Joiner ┃ Joined: {joined} ┃ Failed: {failed} ┃ Time: {elapsed:.1f}s"
                ctypes.windll.kernel32.SetConsoleTitleW(title)
                time.sleep(0.1)
            except Exception:
                pass

# Global stats instance
_global_stats = GlobalStats()




class AdaptiveRateLimiter:
    def __init__(self):
        self.success_count = 0
        self.captcha_count = 0
        self.flag_count = 0
        self.total_joins = 0
        self.last_join_time = 0
        self.batch_start_time = time.time()
        self.lock = asyncio.Lock()
        self.preset = {"base_min": 0.5, "base_max": 2, "burst_threshold": 20, "burst_penalty": 2, "captcha_penalty": 0}
        
    async def get_delay(self):
        p = self.preset
        base_delay = random.uniform(p["base_min"], p["base_max"])
        
        async with self.lock:
            if self.flag_count > 0:
                flag_penalty = min(self.flag_count * 30, 120)
                base_delay += flag_penalty
                print(f"   {NexusColor.RED}🚨 Flag penalty: +{flag_penalty:.1f}s{NexusColor.RESET}")
            
            # Burst prevention (configurable)
            if self.success_count >= p["burst_threshold"] and p["burst_penalty"] > 0:
                burst_penalty = (self.success_count - p["burst_threshold"] + 1) * p["burst_penalty"]
                base_delay += burst_penalty
        
        # Minimal jitter in fast modes
        jitter = random.uniform(0.9, 1.1)
        return base_delay * jitter
    
    async def record_success(self):
        """Record successful join"""
        async with self.lock:
            self.success_count += 1
            self.total_joins += 1
            self.last_join_time = time.time()
            
            # Reset captcha/flag counters after successful join (faster in fast modes)
            decay = 2
            self.captcha_count = max(0, self.captcha_count - decay)
            self.flag_count = max(0, self.flag_count - decay)
    
    async def record_captcha(self):
        """Record captcha encounter"""
        async with self.lock:
            self.captcha_count += 1
    
    async def record_flag(self):
        """Record token flag/ban"""
        async with self.lock:
            self.flag_count += 1
            self.success_count = 0
            print(f"   {NexusColor.RED}[RATE-LIMIT] Flag count: {self.flag_count}{NexusColor.RESET}")
    
    async def wait(self, force_delay=None):
        """Wait with adaptive delay before next join"""
        delay = force_delay if force_delay else await self.get_delay()
        
        if delay > 0:
            await asyncio.sleep(delay)
    
    async def get_stats(self):
        """Get current statistics"""
        async with self.lock:
            return {
                "total_joins": self.total_joins,
                "success_count": self.success_count,
                "captcha_count": self.captcha_count,
                "flag_count": self.flag_count,
                "uptime": time.time() - self.batch_start_time
            }


# ASCII Art
ART = r"""
  _           _             _______    _                 _       _                 
 | |         | |           |__   __|  | |               | |     (_)                
 | |     __ _| |tv__ ___      | | ___ | | _____ _ __    | | ___  _ _ __   ___ _ __ 
 | |    / _` | |/ / _ \       | |/ _ \| |/ / _ \ '_ \   | |/ _ \| | '_ \ / _ \ '__|
 | |___| (_| |   < (_) |      | | (_) |   <  __/ | | |  | | (_) | | | | |  __/ |   
 |______\__,_|_|\_\___/       |_|\___/|_|\_\___|_| |_|  | |\___/|_|_| |_|\___|_|   
                                                       _/ |                        
                                                      |__/                         
                                           " @NoxoFusion "                     
"""

def clear_screen():
    os.system('cls' if os.name == 'nt' else 'clear')


def get_terminal_width():
    return shutil.get_terminal_size().columns


def animate_text(text, delay=0.01):
    for char in text:
        sys.stdout.write(char)
        sys.stdout.flush()
        time.sleep(delay)
    print()


def print_art_animated():
    clear_screen()
    lines = ART.strip('\n').split('\n')
    width = get_terminal_width()
    
    # Center lines
    centered_lines = [line.center(width) for line in lines]
    
    # Split for gradient
    mid = len(centered_lines) // 2
    top_art = centered_lines[:mid]
    bottom_art = centered_lines[mid:]
    
    # Animate top half
    for line in top_art:
        GradientPrinter.gradient_print(input_text=line, start_color="#7903ff", end_color="#ff00aa", prefix="")
        time.sleep(0.025)
        
    # Animate bottom half
    for line in bottom_art:
        GradientPrinter.gradient_print(input_text=line, start_color="#ff00aa", end_color="#03f8fc", prefix="")
        time.sleep(0.025)
    print()


def print_header(text, animated=True):
    """Print a styled, optionally animated header."""
    width = get_terminal_width()
    line = "─" * width
    
    GradientPrinter.gradient_print(input_text=line, start_color="#7903ff", end_color="#03f8fc", prefix="")
    
    # Center text
    padding = (width - len(text)) // 2
    centered_text = f"{' ' * padding}{NexusColor.LIGHTBLUE}{text}{NexusColor.RESET}"
    
    if animated:
        # Simulate typing centered text
        sys.stdout.write(' ' * padding) # Move cursor
        sys.stdout.write(NexusColor.LIGHTBLUE)
        for char in text:
            sys.stdout.write(char)
            sys.stdout.flush()
            time.sleep(0.03)
        sys.stdout.write(NexusColor.RESET + "\n")
    else:
        print(centered_text)
    
    GradientPrinter.gradient_print(input_text=line, start_color="#03f8fc", end_color="#7903ff", prefix="")


def print_section(text):
    """Print a section header with typing animation."""
    print()
    sys.stdout.write(f"  {NexusColor.LIGHTBLACK}── {NexusColor.RESET}")
    
    # Type out the section name with gradient colors handled by character printing? 
    # For simplicity, just type it out in white/purple
    message = f" {text}  "
    sys.stdout.write(NexusColor.PURPLE)
    for char in message:
        sys.stdout.write(char)
        sys.stdout.flush()
        time.sleep(0.02)
    sys.stdout.write(NexusColor.RESET + "\n")


def loading_animation(text, duration=2):
    """Simple spinner animation."""
    chars = "/-\\|"
    end_time = time.time() + duration
    i = 0
    while time.time() < end_time:
        sys.stdout.write(f"\r {NexusColor.LIGHTBLUE}{chars[i % 4]}{NexusColor.RESET} {text}")
        sys.stdout.flush()
        time.sleep(0.1)
        i += 1
    sys.stdout.write(f"\r {' ' * (len(text) + 4)} \r") # Clear line


# Bypass sections run after every successful join; locked in code, not
# configurable via config.json (legacy "bypass" key is ignored).
DEFAULT_BYPASS = {"rules": True, "onboarding": True, "restorecord": False}


def load_config():
    """Load configuration from config.json with validation and defaults."""
    config_path = os.path.join(_script_dir, "config.json")
    config = {}
    if os.path.exists(config_path):
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                config = json.load(f)
        except (json.JSONDecodeError, OSError) as e:
            Log.warn(f"Failed to load config.json: {e}")
            config = {}

    # ── Validate and apply defaults ──
    if not isinstance(config, dict):
        config = {}

    # delay
    delay = config.get("delay") or {}
    if not isinstance(delay, dict):
        delay = {}
    delay.setdefault("min", 12)
    delay.setdefault("max", 25)
    delay.setdefault("extended_min", 30)
    delay.setdefault("extended_max", 60)
    delay.setdefault("extended_interval", 3)
    delay.setdefault("rest_min", 90)
    delay.setdefault("rest_max", 180)
    delay.setdefault("rest_interval", 5)
    config["delay"] = delay

    # captcha solver
    solver = config.get("captcha_solver") or {}
    if not isinstance(solver, dict):
        solver = {}
    solver.setdefault("enabled", True)
    solver.setdefault("provider", "capmonster")
    config["captcha_solver"] = solver

    # env_cache defaults
    env = config.get("env_cache") or {}
    if not isinstance(env, dict):
        env = {}
    env.setdefault("ttl", 3600)
    env.setdefault("max_joins", 5)
    env.setdefault("monitor_interval", 30)
    config["env_cache"] = env

    # nickname toggle (nested; legacy string auto-migrated, default off)
    nick = config.get("nickname")
    if isinstance(nick, str):
        nick = {"enabled": True, "value": nick}
    elif not isinstance(nick, dict):
        nick = {}
    nick.setdefault("enabled", False)
    nick.setdefault("value", "{random}")
    config["nickname"] = nick

    # bypass: locked defaults, not configurable (ignore any legacy value)
    config["bypass"] = dict(DEFAULT_BYPASS)

    # Warn on unknown top-level keys (typo detection)
    allowed_keys = {
        "token_filling", "rotate_mode", "max_fails_per_token",
        "join_mode", "env_cache", "solver", "captcha_solver",
        "bypass", "nickname", "timeout", "delay",
    }
    for k in list(config.keys()):
        if k not in allowed_keys:
            Log.warn(f"Unknown config key '{k}' — possible typo, ignored")

    return config


def resolve_path(path):
    """Resolve file paths relative to original working directory."""
    if not path:
        return None
    if os.path.isabs(path):
        return path
    return os.path.join(_original_cwd, path)


def validate_file(path, file_type="file"):
    """
    Validate that a file exists and is readable.
    
    Args:
        path: File path to validate
        file_type: Type of file for error message
        
    Returns:
        (is_valid: bool, error_message: str)
    """
    resolved_path = resolve_path(path)
    
    if not os.path.exists(resolved_path):
        return False, f"{file_type.capitalize()} not found: {path}"
    
    if not os.path.isfile(resolved_path):
        return False, f"Path is not a file: {path}"
    
    try:
        with open(resolved_path, 'r', encoding='utf-8') as f:
            content = f.read().strip()
            if not content:
                return False, f"{file_type.capitalize()} is empty: {path}"
    except PermissionError:
        return False, f"Permission denied reading {file_type}: {path}"
    except Exception as e:
        return False, f"Error reading {file_type}: {str(e)}"
    
    return True, ""


def validate_tokens_file(path):
    """
    Validate tokens file exists and contains valid tokens.
    
    Returns:
        (is_valid: bool, error_message: str)
    """
    is_valid, error = validate_file(path, "tokens file")
    if not is_valid:
        return False, error
    
    # Check if it contains token-like strings
    resolved_path = resolve_path(path)
    try:
        tokens = load_tokens(resolved_path)
        if not tokens:
            return False, "No valid tokens found in file (expected format: token or email:password:token)"
        return True, ""
    except Exception as e:
        return False, f"Error parsing tokens: {str(e)}"


def validate_proxies_file(path):
    """
    Validate proxies file exists and contains valid proxies.
    
    Returns:
        (is_valid: bool, error_message: str)
    """
    if not path:  # Proxies are optional
        return True, ""
    
    is_valid, error = validate_file(path, "proxies file")
    if not is_valid:
        return False, error
    
    # Check if it contains proxy-like strings
    resolved_path = resolve_path(path)
    try:
        proxies = load_proxies(resolved_path)
        if not proxies:
            return False, "No valid proxies found in file (expected format: user:pass@ip:port or ip:port)"
        return True, ""
    except Exception as e:
        return False, f"Error parsing proxies: {str(e)}"


def validate_invite_code(invite):
    """
    Validate invite code format.
    
    Returns:
        (is_valid: bool, error_message: str)
    """
    if not invite:
        return False, "Invite code cannot be empty"
    
    # Extract code from URL
    code = invite.split("/")[-1].split("?")[0].strip()
    
    # Valid invite codes are typically 2-32 characters, alphanumeric + hyphens
    if len(code) < 2:
        return False, "Invite code too short"
    
    if len(code) > 32:
        return False, "Invite code too long"
    
    # Check for valid characters
    if not re.match(r'^[a-zA-Z0-9_-]+$', code):
        return False, "Invite code contains invalid characters (use only letters, numbers, -, _)"
    
    return True, ""


def load_invites(path="data/input/invite_code.txt"):
    """Load invite codes from file, one per line."""
    invites = []
    if not os.path.exists(path):
        return invites
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            for prefix in ["https://discord.gg/", "http://discord.gg/", "discord.gg/",
                            "https://discord.com/invite/", "http://discord.com/invite/",
                            "discord.com/invite/"]:
                if line.lower().startswith(prefix.lower()):
                    line = line[len(prefix):]
                    break
            code = line.split("/")[0].split("?")[0].strip()
            if code and len(code) >= 2:
                invites.append(code)
    return invites


def save_invites(path, invites):
    """Save remaining invite codes back to file."""
    with open(path, "w", encoding="utf-8") as f:
        f.write("# Invite codes - 1 per line\n")
        for inv in invites:
            f.write(f"{inv}\n")


def prompt(label, default=None, required=False, validator=None):
    """
    Prompt user for input with optional default and validation.
    
    Args:
        label: Prompt label
        default: Default value if user presses Enter
        required: If True, empty input is not allowed
        validator: Optional function(value) -> (is_valid, error_message)
    """
    if default is not None:
        suffix = f" {NexusColor.LIGHTBLACK}[{default}]{NexusColor.RESET}: "
    else:
        suffix = ": "
    
    while True:
        value = input(f" {NexusColor.PURPLE}●{NexusColor.RESET} {label}{suffix}").strip()
        if not value and default is not None:
            value = default
        if not value and required:
            print(f"   {NexusColor.RED}⚠ This field is required{NexusColor.RESET}")
            continue
        
        # Run validator if provided
        if validator and value:
            is_valid, error_msg = validator(value)
            if not is_valid:
                print(f"   {NexusColor.RED}⚠ {error_msg}{NexusColor.RESET}")
                continue
        
        return value


def prompt_bool(label, default=True):
    """Prompt user for yes/no answer."""
    default_str = "Y/n" if default else "y/N"
    value = input(f" {NexusColor.PURPLE}●{NexusColor.RESET} {label} {NexusColor.LIGHTBLACK}[{default_str}]{NexusColor.RESET}: ").strip().lower()
    if not value:
        return default
    return value in ('y', 'yes', 'true', '1')


def prompt_int(label, default):
    """Prompt user for integer input."""
    while True:
        value = input(f" {NexusColor.PURPLE}●{NexusColor.RESET} {label} {NexusColor.LIGHTBLACK}[{default}]{NexusColor.RESET}: ").strip()
        if not value:
            return default
        try:
            return int(value)
        except ValueError:
            print(f"   {NexusColor.RED}⚠ Please enter a valid number{NexusColor.RESET}")


def box_print(lines, color=NexusColor.LIGHTBLUE, animate=True):
    """Print lines inside a box with animation."""
    if not lines:
        return
        
    width = max(len(re.sub(r'\x1b\[[0-9;]*m', '', line)) for line in lines) + 4
    top = f"╔{'═' * (width-2)}╗"
    bottom = f"╚{'═' * (width-2)}╝"
    
    if animate:
        animate_text(f"{NexusColor.LIGHTBLACK}{top}{NexusColor.RESET}", 0.005)
    else:
        print(f"{NexusColor.LIGHTBLACK}{top}{NexusColor.RESET}")
        
    for line in lines:
        clean_text = re.sub(r'\x1b\[[0-9;]*m', '', line)
        padding = width - 4 - len(clean_text)
        content = f"{NexusColor.LIGHTBLACK}║{NexusColor.RESET} {line}{' ' * padding} {NexusColor.LIGHTBLACK}║{NexusColor.RESET}"
        if animate:
            print(content)
            time.sleep(0.05)
        else:
            print(content)
            
    if animate:
        animate_text(f"{NexusColor.LIGHTBLACK}{bottom}{NexusColor.RESET}", 0.005)
    else:
        print(f"{NexusColor.LIGHTBLACK}{bottom}{NexusColor.RESET}")


# ==================== PROCESS TOKEN ====================
async def process_token(index, token, proxy, invite, skip_captcha_flag, config):
    """Process a single token join attempt with consistent fingerprinting."""
    ds = None
    try:
        from core.session import DiscordSession
        from core.bypasses import NoxoFusionBypasser
        
        # ANTI-DETECTION: Create consistent profile for this token
        profile = BrowserProfileFactory.create_consistent_for_token(token, proxy=proxy)
        
        # Create complete Discord session
        ds = DiscordSession(token, proxy, profile=profile)
        # Normal mode has no Gateway WebSocket, so analytics_token is
        # unavailable and science telemetry stays inert here by design.
        # Rotate and token-filling modes (use_websocket=True) send it.
        await ds.initialize()
        
        # Create joiner
        joiner = DiscordJoiner(ds.get_http(), token, proxy, None, config, profile)
        await joiner.initialize()
        
        # Join with warmup and speed control
        success, result = await joiner.join_server(
            invite, 
            skip_captcha=skip_captcha_flag,
            warm_session=True,  # Always warmup
            fast_mode=True  # Fast mode
        )
        token_preview = token[:15] + "..." if len(token) > 15 else token

        if success:
            guild_name = result.get("guild", {}).get("name", "Unknown")
            guild_id = result.get("guild", {}).get("id")
            used_captcha = result.get("_used_captcha", False)
            join_source = "browser" if result.get("joined_from_browser") else "api"
            
            _ui.add_joined(guild_name, "joined")
            Log.join_success(0, 1, token_preview, guild_name, used_captcha, source=join_source)

            # --- START NOXOFUSION BYPASSES ---
            try:
                bypasser = NoxoFusionBypasser(
                    session=ds.get_http(), 
                    token=token, 
                    guild_id=guild_id, 
                    header_builder=joiner.header_builder, 
                    profile=profile, 
                    logger=lambda m, level: print(f"    ↳ {m}"),
                    fingerprint=joiner.fingerprint,
                )
                
                bypass_cfg = config.get("bypass", {})
                
                if bypass_cfg.get("rules", True):
                    if await bypasser.detect_rules():
                        await bypasser.bypass_rules()
                if bypass_cfg.get("onboarding", True):
                    if await bypasser.detect_onboarding():
                        await bypasser.bypass_onboarding()
                if bypass_cfg.get("restorecord", False):
                    client_id = await bypasser.detect_restorecord()
                    if client_id:
                        await bypasser.bypass_restorecord(client_id)
                nick_cfg = config.get("nickname") or {}
                if isinstance(nick_cfg, dict) and nick_cfg.get("enabled"):
                    await bypasser.change_nickname(nick_cfg.get("value", "{random}"))
            except Exception as e:
                print(f"    ↳ Error during bypasses: {e}")
            # --- END NOXOFUSION BYPASSES ---
            
            # REAL-TIME SAVE: Save token immediately after successful join
            # Note: handle global state elsewhere or pass in
            return True, {"guild_name": guild_name, "used_captcha": used_captcha, "token": token}
        else:
            is_flagged = result.get("_is_flagged", False)
            is_unverified = result.get("_is_unverified", False)
            is_captcha = result.get("_is_captcha", False)
            is_403 = result.get("_is_403", False)
            error = result.get("error", "Unknown")

            if is_captcha:
                Log.join_fail(token_preview, "captcha deferred")
                return False, {"type": "captcha", "token": token}
            elif is_flagged:
                Log.join_fail(token_preview, "flagged", error[:80])
                return False, {"type": "flagged", "token": token, "error": error}
            elif is_unverified:
                Log.join_fail(token_preview, "unverified")
                return False, {"type": "unverified", "token": token, "error": error}
            else:
                raw = result.get("_raw_error", error)
                Log.join_fail(token_preview, "failed", raw[:120])
                return False, {"type": "failed", "token": token, "error": error, "is_403": is_403}
    except Exception as e:
        token_preview = token[:15] + "..." if len(token) > 15 else token
        Log.join_fail(token_preview, "error", str(e)[:80])
        return False, {"type": "error", "token": token, "error": str(e)}
    finally:
        if ds is not None:
            try:
                await ds.close()
            except Exception:
                pass


async def token_filling_mode(tokens, proxies, config, tokens_path=None):
    """Token-filling: each token joins all invites from invite_code.txt sequentially."""
    from core.session import DiscordSession
    from core.bypasses import NoxoFusionBypasser
    from core.utils import detect_proxy_type
    
    invite_path = os.path.join(_original_cwd, "data", "input", "invite_code.txt")
    invites = load_invites(invite_path)

    if not invites:
        Log.init("No invites found in invite_code.txt")
        return

    await warm_geo_for(proxies)

    # Exclusive proxy leases: each active token gets its own proxy
    # (no round-robin sharing). Tokens beyond the proxy count are deferred.
    proxy_assignment = {}
    if proxies:
        proxy_assignment, deferred, _pool = _acquire_assignments(tokens, proxies, None)
        if deferred:
            Log.warn(f"Deferred {len(deferred)} token(s): no exclusive proxy lease")
            tokens = [t for t in tokens if t in proxy_assignment]
        if not proxy_assignment:
            Log.init("No token could be leased a proxy. Aborting.")
            return

    max_fails = config.get("max_fails_per_token", 3)
    results = {"success": 0, "failed": 0, "invalid_invites": 0}
    _seen_proxies = set()

    Log.init(f"TOKEN-FILLING MODE | Tokens: {len(tokens)} | Invites: {len(invites)} | Max fails: {max_fails}")
    _ui.start()
    
    try:
        for token_idx, token in enumerate(tokens):
            # Exclusive lease per token; direct (None) when no proxies supplied
            proxy = proxy_assignment.get(token) if proxies else None
            
            # Log proxy type (once per proxy)
            if proxy and proxy not in _seen_proxies:
                _seen_proxies.add(proxy)
                try:
                    proxy_info = await detect_proxy_type(proxy)
                    proxy_type = proxy_info["type"]
                    proxy_loc = f"{proxy_info['city']}, {proxy_info['country']}"
                    Log.init(f"Proxy: {proxy_type} | {proxy_loc} | {proxy_info['isp']}")
                except Exception:
                    Log.init(f"Proxy: {proxy[:30]}...")
            
            ds = None
            try:
                profile = BrowserProfileFactory.create_consistent_for_token(token, proxy=proxy)
                ds = DiscordSession(token, proxy, profile=profile)
                await ds.initialize(use_websocket=True)
                session_id = ds.get_session_id()
                joiner = DiscordJoiner(ds.get_http(), token, proxy, None, config, profile, session_id=session_id)
                await joiner.initialize()
                joiner.wrapper_session = ds

                # Refresh build number every 3 tokens to prevent stale fingerprint
                if token_idx > 0 and token_idx % 3 == 0:
                    from core.headers import force_refresh_build_number
                    new_build = await force_refresh_build_number(proxy=proxy)
                    Log.init(f"Refreshed build number: {new_build}")
            
                # Extended warmup: keep WS alive + random API calls for 60-120s
                if session_id:
                    warmup_duration = random.randint(60, 120)
                    Log.warmup_extended_start(warmup_duration)
                    await joiner.warm_session_extended(duration=warmup_duration)
                else:
                    Log.warn("No session_id — skipping extended warmup")
            
                remaining_invites = invites.copy()
                fail_count = 0
                count_10008 = 0  # Track consecutive 10008 errors for auto-skip
                token_preview = token[:15] + "..." if len(token) > 15 else token
            
                _ui.set_current_token(token_preview)
                Log.init(f"[Token {token_idx+1}/{len(tokens)}] {token_preview}")
            
                invite_idx = 0
                while invite_idx < len(remaining_invites):
                    code = remaining_invites[invite_idx]
                    _ui.set_current_invite(code)
                    Log.debug(f"→ Joining {code}...")
                
                    # Pre-join refresh: cookies + fingerprint + context
                    if invite_idx > 0:
                        # 1. Luôn refresh cookies trước mỗi join
                        try:
                            await joiner.refresh_cookies()
                        except Exception:
                            pass
                    
                        # 2. Refresh fingerprint + context + build number mỗi 2 joins
                        if invite_idx % 2 == 0:
                            Log.debug(f"Refreshing session (join #{invite_idx})...")
                            await joiner._refresh_session()
                        
                            # Clear context cache để re-fetch fresh
                            from core.joiner import _context_cache
                            _context_cache["invite_code"] = None
                        
                            # Force refresh build number
                            from core.headers import force_refresh_build_number
                            new_build = await force_refresh_build_number(proxy=proxy)
                            Log.debug(f"Build number: {new_build}")
                    else:
                        # First join: chỉ refresh cookies
                        try:
                            await joiner.refresh_cookies()
                        except Exception:
                            pass
                
                    try:
                        success, result = await joiner.join_server(
                            code, skip_captcha=False, warm_session=True, fast_mode=True
                        )
                    except asyncio.CancelledError:
                        raise
                    except BaseException as e:
                        success = False
                        result = {"error": str(e)}
                        Log.join_fail(token_preview, "crash", str(e)[:120])
                
                    if success:
                        guild_name = result.get("guild", {}).get("name", "Unknown")
                        used_captcha = result.get("_used_captcha", False)
                        join_source = "browser" if result.get("joined_from_browser") else "api"
                        _ui.add_joined(guild_name, "joined")
                        Log.join_success(0, 1, token_preview, guild_name, used_captcha, source=join_source)
                        results["success"] += 1
                        fail_count = 0
                        count_10008 = 0  # Reset 10008 counter on success
                        remaining_invites.pop(invite_idx)
                        save_invites(invite_path, remaining_invites)
                    
                        # Run bypasses
                        try:
                            guild_id = result.get("guild", {}).get("id")
                            if guild_id:
                                bypasser = NoxoFusionBypasser(
                                    session=ds.get_http(), token=token, guild_id=guild_id,
                                    header_builder=joiner.header_builder, profile=profile,
                                    logger=lambda m, level: None,
                                    fingerprint=joiner.fingerprint,
                                )
                                bypass_cfg = config.get("bypass", {})
                                bypass_tags = []
                                if bypass_cfg.get("rules", True):
                                    if await bypasser.detect_rules():
                                        await bypasser.bypass_rules()
                                        bypass_tags.append("rules")
                                if bypass_cfg.get("onboarding", True):
                                    if await bypasser.detect_onboarding():
                                        await bypasser.bypass_onboarding()
                                        bypass_tags.append("onboard")
                                if bypass_cfg.get("restorecord", False):
                                    client_id = await bypasser.detect_restorecord()
                                    if client_id:
                                        await bypasser.bypass_restorecord(client_id)
                                        bypass_tags.append("restorecord")
                                nick_cfg = config.get("nickname") or {}
                                if isinstance(nick_cfg, dict) and nick_cfg.get("enabled"):
                                    await bypasser.change_nickname(nick_cfg.get("value", "{random}"))
                                    bypass_tags.append("nick")
                                if bypass_tags:
                                    Log.debug(f"Bypass: {', '.join(bypass_tags)}")
                        except Exception:
                            pass

                        # Send science telemetry after successful join
                        try:
                            guild_id = result.get("guild", {}).get("id")
                            science = joiner._science_tracker
                            science.reset()
                            await science.submit()
                            if guild_id:
                                science.add('invite_accepted', {"invite_code": code, "guild_id": guild_id})
                                science.add('guild_viewed', {"guild_id": guild_id})
                                await science.submit()
                        except Exception:
                            pass

                        # Simulate browsing new guild (50% chance)
                        if results["success"] % 2 == 0:
                            try:
                                await asyncio.sleep(random.uniform(3, 8))
                                await joiner._session_warmer.browse_guild()
                                Log.debug("Browsed guild...")
                            except Exception:
                                pass
                    
                        # WebSocket reconnect after every 4 joins
                        if results["success"] % 4 == 0 and results["success"] > 0:
                            Log.debug("Reconnecting WebSocket...")
                            try:
                                ds.close_websocket()
                                await asyncio.sleep(random.uniform(2, 5))
                                await ds.initialize(use_websocket=True)
                                new_session_id = ds.get_session_id()
                                if new_session_id:
                                    joiner.gateway_session_id = new_session_id
                                    Log.debug("WebSocket reconnected")
                            except Exception as e:
                                Log.warn(f"WS reconnect failed: {e}")
                    
                        # Adaptive delay system: increases after multiple joins
                        join_count = results["success"]
                        delay_config = config.get("delay", {})
                    
                        if join_count > 0 and join_count % delay_config.get("rest_interval", 5) == 0:
                            delay = random.uniform(
                                delay_config.get("rest_min", 90),
                                delay_config.get("rest_max", 180)
                            )
                            Log.wait(token_preview, delay, "rest")
                        elif join_count > 0 and join_count % delay_config.get("extended_interval", 3) == 0:
                            delay = random.uniform(
                                delay_config.get("extended_min", 30),
                                delay_config.get("extended_max", 60)
                            )
                            Log.wait(token_preview, delay)
                        else:
                            delay = random.uniform(
                                delay_config.get("min", 12),
                                delay_config.get("max", 25)
                            )
                            Log.wait(token_preview, delay)
                    
                        await asyncio.sleep(delay)
                    else:
                        if result.get("_is_invite_invalid"):
                            _ui.add_joined(code, "invalid")
                            Log.join_fail(code, "invalid invite — removed")
                            remaining_invites.pop(invite_idx)
                            save_invites(invite_path, remaining_invites)
                            results["invalid_invites"] += 1
                        elif result.get("_is_invalid"):
                            Log.join_fail(token_preview, "token invalid — skipping")
                            results["failed"] += 1
                            dead = await confirm_dead(token, proxy)
                            if dead and purge_dead_token(
                                token, tokens_path, reason=dead
                            ):
                                Log.warn(
                                    f"[PURGE] {token[:15]}... removed from "
                                    f"tokens.txt ({dead})"
                                )
                            break
                        elif result.get("_is_captcha"):
                            error = result.get("error", "Captcha")
                            _ui.add_joined(code, "captcha")
                            Log.captcha_fail(f"{code} — {error[:120]}")
                            fail_count += 1
                            invite_idx += 1
                        elif result.get("_is_flagged"):
                            error = result.get("error", "Flagged")
                            Log.warn(f"Flagged: {code} — {error[:120]}")
                            fail_count += 1
                            invite_idx += 1
                        elif result.get("_is_ratelimit"):
                            error = result.get("error", "Rate limited")
                            Log.warn(f"Rate limited: {code} — {error[:120]}")
                            fail_count += 1
                            invite_idx += 1
                        elif result.get("_is_403"):
                            error = result.get("error", "Access denied")
                            Log.join_fail(code, "403", error[:120])
                            fail_count += 1
                            invite_idx += 1
                        elif result.get("_is_unverified"):
                            error = result.get("error", "Unverified")
                            Log.join_fail(code, "unverified", error[:120])
                            fail_count += 1
                            invite_idx += 1
                        elif result.get("_is_mfa"):
                            error = result.get("error", "MFA required")
                            Log.warn(f"MFA: {code} — {error[:120]}")
                            fail_count += 1
                            invite_idx += 1
                        elif result.get("_is_network"):
                            error = result.get("error", "Network error")
                            Log.warn(f"Network: {code} — {error[:120]}")
                            fail_count += 1
                            invite_idx += 1
                        elif result.get("_is_10008"):
                            error = result.get("error", "10008")
                            count_10008 += 1
                            Log.warn(f"10008: {code} — {error[:120]}")

                            if count_10008 >= 2:
                                Log.warn(f"Token flagged (10008 x{count_10008}) — skipping")
                                break
                        
                            fail_count += 1
                            invite_idx += 1
                        else:
                            error = result.get("error", "Unknown")
                            raw = result.get("_raw_response", error)
                            _ui.add_joined(code, "failed")
                            Log.join_fail(code, "failed", raw[:200])
                            fail_count += 1
                            invite_idx += 1
                    
                        if fail_count >= max_fails:
                            Log.warn(f"Token failed {max_fails} times, moving to next token")
                            break
                
                    await asyncio.sleep(random.uniform(3, 7))
            
            finally:
                if ds is not None:
                    try:
                        await ds.close()
                    except Exception:
                        pass
            invites = remaining_invites
            
            if not invites:
                Log.init("All invites joined!")
                break
            
            # Delay between tokens (30-60s) to reduce cumulative risk
            if token_idx < len(tokens) - 1:
                delay = random.uniform(30, 60)
                Log.wait(token_preview, delay)
                await asyncio.sleep(delay)
            
            Log.init(f"Remaining invites: {len(invites)}")
    
    finally:
        _ui.stop()
    
    # Save remaining invites
    save_invites(invite_path, invites)
    
    # Summary
    Log.init(f"SUMMARY | Joined: {results['success']} | Failed: {results['failed']} | Invalid: {results['invalid_invites']} | Remaining: {len(invites)}")
    print(f"  {NexusColor.LIGHTBLUE}{'='*40}{NexusColor.RESET}")


# ==================== ROTATE MODE ====================
# Tier 2: Pipeline N join // N+1 warm — keep burst, concurrent 2
# Token N join runs in parallel with Token N+1 warm.
INITIAL_WARMUP_COUNT = 1

# Max 1 concurrent warmup (enough for pipeline, safe for Proxies:0)
MAX_CONCURRENT_WARMUP = 1


async def _run_bypasses(env: TokenEnvironment, join_result: dict, config: dict):
    """Run rules / onboarding / restorecord / nickname bypasses for a freshly joined guild."""
    from core.bypasses import NoxoFusionBypasser

    token_preview = env.token[:15] + "..." if len(env.token) > 15 else env.token

    try:
        guild_id = join_result.get("guild", {}).get("id")
        if not guild_id:
            from_browser = bool(join_result.get("joined_from_browser"))
            Log.warn(
                f"[BYPASS] {token_preview} skip: no guild_id "
                f"({'browser-join, unverified' if from_browser else 'missing in response'})"
            )
            return

        def _bypass_logger(m, level):
            if level == "error":
                Log.warn(f"[BYPASS] {token_preview} {m}")
            else:
                Log.bypass(f"{token_preview} {m}")

        bypasser = NoxoFusionBypasser(
            session=env.session.get_http(),
            token=env.token,
            guild_id=guild_id,
            header_builder=env.joiner.header_builder,
            profile=env.profile,
            logger=_bypass_logger,
            fingerprint=env.joiner.fingerprint,
        )

        bypass_cfg = config.get("bypass", {})
        done = []

        if bypass_cfg.get("rules", True):
            try:
                if await bypasser.detect_rules():
                    if await bypasser.bypass_rules():
                        done.append("rules")
            except Exception as e:
                Log.warn(f"[BYPASS] {token_preview} rules error: {str(e)[:80]}")

        if bypass_cfg.get("onboarding", True):
            try:
                if await bypasser.detect_onboarding():
                    if await bypasser.bypass_onboarding():
                        done.append("onboard")
            except Exception as e:
                Log.warn(f"[BYPASS] {token_preview} onboarding error: {str(e)[:80]}")

        if bypass_cfg.get("restorecord", False):
            try:
                client_id = await bypasser.detect_restorecord()
                if client_id and await bypasser.bypass_restorecord(client_id):
                    done.append("restorecord")
            except Exception as e:
                Log.warn(f"[BYPASS] {token_preview} restorecord error: {str(e)[:80]}")

        nick_cfg = config.get("nickname") or {}
        if isinstance(nick_cfg, dict) and nick_cfg.get("enabled"):
            try:
                if await bypasser.change_nickname(nick_cfg.get("value", "{random}")):
                    done.append("nick")
            except Exception as e:
                Log.warn(f"[BYPASS] {token_preview} nickname error: {str(e)[:80]}")

        if done:
            Log.bypass(f"{token_preview} ✓ {', '.join(done)}")
        else:
            Log.debug(f"[BYPASS] {token_preview} nothing to do (no gates detected)")

    except Exception as e:
        Log.warn(f"[BYPASS] {token_preview} fatal: {type(e).__name__}: {str(e)[:80]}")


async def _build_env_safe(
    cache: EnvironmentCache,
    token: str,
    proxy: Optional[str],
):
    """Wrapper for cache.get_or_build that catches exceptions and returns None."""
    try:
        return await cache.get_or_build(token, proxy)
    except Exception as e:
        return None


def _cooldown_remaining(cooldown_until: dict, token: str, now: float) -> float:
    """Seconds left before `token` may be selected again (0.0 when ready)."""
    return max(0.0, cooldown_until.get(token, 0.0) - now)


def _eligible_tokens(active_tokens, flagged, build_failed, unverified, dead) -> list:
    """Tokens still eligible for rotation, preserving the active order."""
    return [
        t for t in active_tokens
        if t not in flagged and t not in build_failed
        and t not in unverified and t not in dead
    ]


def _has_usable_env(
    eligible,
    cooling,
    cache_dict,
    scheduler_inflight,
    scheduler_pending,
    ttl,
    max_joins,
) -> bool:
    """True when rotation can still make progress.

    Pending/inflight builds and cooling tokens count as future progress.
    A cached env is usable when it is alive, built, and not terminally
    expired (TTL or max joins). A dead/disabled WS or a finished warmup
    task is recoverable by the monitor and must not stop rotation.
    """
    if scheduler_inflight or scheduler_pending:
        return True
    if cooling:
        return True
    now = time.time()
    for t in eligible:
        env = cache_dict.get(t)
        if env is None or not env.is_alive or not env._built:
            continue
        if (now - env.stats.last_used) > ttl:
            continue
        if env.stats.join_count >= max_joins:
            continue
        return True
    return False


def _acquire_assignments(active_tokens, healthy_proxies, saved_assignment=None):
    """Lease one healthy proxy per token (sticky, exclusive).

    Returns ``(assignment, deferred, pool)``. ``pool`` is ``None`` when no
    proxy was supplied at all (empty ``healthy_proxies``): every token then
    maps to ``None`` and nothing is deferred — the caller distinguishes
    "no proxies supplied" (run direct) from "supplied but none healthy"
    (abort) at a higher level. Otherwise a ``ProxyPool`` is built and each
    token is acquired with its saved assignment as ``preferred``; tokens
    that get no lease land in ``deferred`` (in token order).
    """
    if not healthy_proxies:
        return {tok: None for tok in active_tokens}, [], None

    pool = ProxyPool(healthy_proxies)
    saved = saved_assignment or {}
    assignment = {}
    deferred = []
    for tok in active_tokens:
        lease = pool.acquire(tok, preferred=saved.get(tok))
        if lease is None:
            deferred.append(tok)
        else:
            assignment[tok] = lease.proxy_url
    return assignment, deferred, pool


async def rotate_token_join_mode(tokens, proxies, config, tokens_path=None):
    """Rotate-mode joiner.

    Behaviour:
      1. Load previously flagged tokens, remove them from the rotation list.
      2. Lease healthy proxies sticky/exclusively via ProxyPool (1 token <->
         1 proxy); saved assignment is preferred only, tokens without a
         lease are deferred out of this run.
      3. Phase 1 — Build ALL envs in parallel (configurable concurrency).
         Each env runs a burst warmup + starts a continuous warmup heartbeat.
      4. Phase 2 — Start a background heartbeat monitor.
      5. Phase 3 — Sequential rotation:
            while invites remain:
              pick next token from rotation cursor,
              refresh + join next invite,
              pop invite on success / invalid-invite,
              evict + flag on invalid-token / flagged (persistent failure
              paths only); 10008 is pool-cooled/quarantined with no
              same-proxy rebuild (see Task 7 behavior),
              advance cursor, sleep 3-7s.
      6. Cleanup — stop monitor, teardown all envs, save remaining invites.
    """
    from core.utils import detect_proxy_type

    invite_path = os.path.join(_original_cwd, "data", "input", "invite_code.txt")
    flagged_path = os.path.join(_original_cwd, "data", "output", "flagged_tokens.txt")
    proxy_map_path = os.path.join(_original_cwd, "data", "output", "proxy_assignment.txt")

    # ----------------- 1. Setup -----------------
    flagged = load_flagged_tokens(flagged_path)
    if flagged:
        Log.warn(f"Loaded {len(flagged)} previously flagged tokens (will skip)")

    active_tokens = [t for t in tokens if t not in flagged]
    if not active_tokens:
        Log.init("All tokens are flagged or none provided. Aborting.")
        return

    # Sticky proxy assignment (Tier 2 #10: prefer saved assignment for resume).
    # When proxies are supplied, only healthy ones are leased — 1 token <->
    # 1 proxy, exclusive — via ProxyPool; tokens that get no lease are
    # deferred out of this run. Saved assignment is only a preference.
    proxy_assignment: Dict[str, Optional[str]] = {}
    proxy_pool = None
    proxies_supplied = bool(proxies)
    if proxies_supplied:
        healthy = await filter_healthy_proxies(proxies)
        if not healthy:
            Log.warn(
                f"All {len(proxies)} supplied proxies are unhealthy — "
                f"aborting rotate mode (no direct fallback)"
            )
            return
        saved_assignment = load_proxy_assignment(proxy_map_path)
        proxy_assignment, deferred, proxy_pool = _acquire_assignments(
            active_tokens, healthy, saved_assignment
        )

        # Persist acquired assignments only (same format as before).
        try:
            os.makedirs(os.path.dirname(proxy_map_path), exist_ok=True)
            with open(proxy_map_path, "w", encoding="utf-8") as f:
                for tok, p in proxy_assignment.items():
                    f.write(f"{p or ''}||{tok}\n")
        except Exception:
            pass

        if deferred:
            Log.warn(
                f"{len(deferred)} token(s) deferred — no healthy proxy "
                f"available for a sticky lease"
            )
            active_tokens = [t for t in active_tokens if t in proxy_assignment]
            if not active_tokens:
                Log.init("No tokens could be leased a healthy proxy. Aborting.")
                return
    else:
        proxy_assignment = {tok: None for tok in active_tokens}

        # Persist proxy assignment for resume
        try:
            os.makedirs(os.path.dirname(proxy_map_path), exist_ok=True)
            with open(proxy_map_path, "w", encoding="utf-8") as f:
                for tok, p in proxy_assignment.items():
                    f.write(f"{p or ''}||{tok}\n")
        except Exception:
            pass

    # Pool outcome helpers (no-op when no pool / direct mode).
    def _pool_record(tok, kind, retry_after=None):
        return proxy_pool.record_outcome(tok, kind, retry_after=retry_after) if proxy_pool else None

    def _pool_release(tok, cooldown_seconds=0):
        if proxy_pool is not None:
            proxy_pool.release(tok, cooldown_seconds=cooldown_seconds)

    # Sweep the WHOLE source file (flagged lines included): dead tokens from
    # previous runs would otherwise ride along forever — the active-list
    # pre-filter never sees them again. Confirmed-dead lines (401 /
    # locked+banned) are purged before warmup. Rotate mode only.
    dead_map = await sweep_dead_tokens(
        tokens_path, proxy_for=proxy_assignment.get
    )
    if dead_map:
        active_tokens = [t for t in active_tokens if t not in dead_map]
        Log.warn(
            f"Swept {len(dead_map)} dead token(s) "
            f"({', '.join(sorted(set(dead_map.values())))}) "
            f"removed from tokens file"
        )
        if not active_tokens:
            Log.init("All tokens are dead or flagged. Aborting.")
            return

    await warm_geo_for(list(proxy_assignment.values()))

    env_cfg = config.get("env_cache", {})
    cache = EnvironmentCache(
        max_size=env_cfg.get("max_size", 50),
        ttl_seconds=env_cfg.get("ttl_seconds", 1800.0),
        max_joins_per_env=env_cfg.get("max_joins_per_env", 8),
        flagged_file=flagged_path,
        log_fn=lambda msg, level="info": Log.init(msg),
    )
    cache._config = config  # propagate to envs

    invites = load_invites(invite_path)
    if not invites:
        Log.init("No invites found in invite_code.txt")
        return

    max_fails = config.get("max_fails_per_token", 5)
    results = {
        "success": 0,
        "failed": 0,
        "flagged": 0,
        "invalid_invites": 0,
        "unverified": 0,
        "blocked_invites": 0,
    }

    Log.init(
        f"ROTATE-MODE | Tokens: {len(active_tokens)} | Invites: {len(invites)} | "
        f"Max fails: {max_fails}"
    )

    # ----------------- 2. Phase 1: build ALL envs in parallel -----------------
    startup_conc = env_cfg.get("startup_concurrency", 5)
    startup_semaphore = asyncio.Semaphore(startup_conc)

    async def _build_with_progress(token: str, proxy: str, cache_obj, idx: int, total: int):
        """Build 1 env with progress logging.
        Returns ('ok'|'fail', token, env_or_error).
        Tier 2 #7: stagger 5-15s + retry 429 with backoff.
        """
        # Stagger randomly between builds to avoid synchronized login
        try:
            await asyncio.sleep(random.uniform(5, 15))
        except Exception:
            pass
        token_preview = token[:15] + "..." if len(token) > 15 else token
        Log.warmup(idx, total, token_preview, "warming up...")

        max_retries = 3
        for attempt in range(max_retries):
            try:
                # B.2: skip burst warmup when token_filling is false (rotate mode
                # doesn't need the 60-120s burst; heartbeat + validate suffice).
                use_burst = bool(config.get("token_filling", True))
                env = await cache_obj.get_or_build(token, proxy, full_burst=use_burst)
                # Gộp "warming up" + "ready" thành 1 dòng cho gọn
                Log.warmup(idx, total, token_preview, "ready")
                return ("ok", token, env)
            except Exception as e:
                err_str = str(e).lower()
                is_429 = "429" in err_str or "rate" in err_str or "ratelimit" in err_str
                if is_429 and attempt < max_retries - 1:
                    backoff = 30 * (attempt + 1)
                    Log.warn(
                        f"[{idx+1}/{total}] {token_preview} 429 — retry {attempt+1}/{max_retries} in {backoff}s"
                    )
                    await asyncio.sleep(backoff)
                    continue
                Log.join_fail(token_preview, "error", str(e)[:120])
                return ("fail", token, str(e))
        return ("fail", token, "max retries exhausted")

    _ui.start()
    try:
        # === Build WarmupScheduler (Tier 2: extracted from inline logic) ===
        build_failed: set = set()

        scheduler = WarmupScheduler(
            cache=cache,
            active_tokens=active_tokens,
            proxy_assignment=proxy_assignment,
            build_fn=_build_with_progress,
            build_failed=build_failed,
            max_concurrent=MAX_CONCURRENT_WARMUP,
            startup_semaphore=startup_semaphore,
            total_count=len(active_tokens),
        )

        # === Phase 1: Initial pre-warm (BLOCKING — INITIAL_WARMUP_COUNT tokens) ===
        await scheduler.initial_warmup(INITIAL_WARMUP_COUNT)

        # Process initial results — flag failures
        for tok in list(build_failed):
            _pool_release(tok)
            flagged.add(tok)
            active_tokens = [t for t in active_tokens if t != tok]
            try:
                os.makedirs(os.path.dirname(flagged_path), exist_ok=True)
                with open(flagged_path, "a", encoding="utf-8") as f:
                    f.write(f"{int(time.time())}||{tok.strip()}\n")
            except Exception:
                pass
            # Build failed for ANY reason (401 / gateway 4004 / network).
            # Only delete from the source file when the API confirms the
            # token is actually dead — transient fails keep their line.
            dead_reason = await confirm_dead(
                tok, proxy_assignment.get(tok))
            if dead_reason and purge_dead_token(
                tok, tokens_path, reason=dead_reason
            ):
                Log.warn(
                    f"[PURGE] {tok[:15]}... removed from tokens.txt "
                    f"({dead_reason})"
                )
        build_failed.clear()

        if not active_tokens:
            Log.init("No live tokens after initial warmup. Aborting.")
            await cache.teardown_all()
            return

        # E1: If nothing ready (all initial builds failed), abort instead
        # of looping forever with sleep 2s waiting for warmup that never happens.
        if not cache.cache:
            Log.init("No tokens ready after initial warmup (all builds failed). Aborting.")
            await cache.teardown_all()
            return

        # (Removed: Phase 1 done log - already shown per-token during warmup)

        # ----------------- 3. Phase 2: start heartbeat monitor -----------------
        monitor_interval = env_cfg.get("monitor_interval", 30)
        cache.start_monitor(check_interval=monitor_interval)
        # (Removed: Phase 2 log - heartbeat is internal monitoring, no need to log)

        # ----------------- 4. Phase 3: rotation loop -----------------
        remaining_invites = list(invites)
        cursor = 0
        n = len(active_tokens)
        _consecutive_403: dict = {}  # token -> consecutive 403 count
        cooldown_until: dict = {}  # token -> unix ts when cooldown expires
        unverified_tokens: set = set()  # 403/40002 accounts — never retried
        dead_tokens: set = set()  # evicted tokens with no env left to select
        _invite_403: dict = {}  # invite -> consecutive 403 count

        while remaining_invites:
            # Stop only when there is genuinely nothing left to do.
            if not has_work(active_tokens, scheduler, cache):
                if not remaining_invites:
                    break
                Log.warn("All tokens exhausted/unavailable — stopping rotation")
                break

            invite = remaining_invites[0]

            # === Pick next READY token under lock; advance cursor ONCE per pick. ===
            selection = None
            async with cache.lock:
                for i in range(n):
                    idx = (cursor + i) % n
                    candidate = active_tokens[idx]
                    if candidate in flagged or candidate in build_failed:
                        continue
                    if candidate in unverified_tokens:
                        continue
                    if _cooldown_remaining(cooldown_until, candidate, time.time()) > 0:
                        continue
                    env = cache.cache.get(candidate)
                    if env is None:
                        continue
                    # Enforce TTL/max_joins via is_expired.
                    if env.is_expired(cache.ttl, cache.max_joins):
                        continue
                    if env.is_alive and env._built and not env._is_rebuilding:
                        selection = (candidate, env, idx)
                        # FIX: advance exactly once.
                        cursor = idx + 1
                        # Fire N+1 warm immediately when N is selected for join.
                        scheduler.fire_next_if_available()
                        break

            if selection is None:
                eligible = _eligible_tokens(
                    active_tokens, flagged, build_failed, unverified_tokens,
                    dead_tokens,
                )
                if not eligible:
                    Log.warn(
                        "All tokens flagged/unverified/evicted — stopping rotation"
                    )
                    break
                now = time.time()
                cooling = [
                    t for t in eligible
                    if _cooldown_remaining(cooldown_until, t, now) > 0
                ]
                if len(cooling) == len(eligible):
                    wait = min(
                        _cooldown_remaining(cooldown_until, t, now)
                        for t in eligible
                    )
                    Log.warn(
                        f"All tokens cooling down — retrying in {min(wait, 60):.0f}s"
                    )
                    await asyncio.sleep(min(wait, 60))
                    continue
                if not _has_usable_env(
                    eligible, cooling, cache.cache,
                    scheduler.inflight, scheduler.pending,
                    cache.ttl, cache.max_joins,
                ):
                    Log.warn("No usable environments left — stopping rotation")
                    break
                # Nothing ready yet -> fire warmup if idle, then wait.
                if scheduler.inflight == 0 and scheduler.pending:
                    scheduler.fire_next_if_available()
                await asyncio.sleep(5)
                continue

            token, env, selected_idx = selection
            env._in_use = True
            try:

                token_preview = token[:15] + "..." if len(token) > 15 else token
                _ui.set_current_token(token_preview)
                _ui.set_current_invite(invite)

                # Light refresh before each join (cookies + fingerprint).
                try:
                    await env.refresh_if_needed()
                except Exception:
                    pass

                # Pre-flight: ensure WS alive for THIS token right now.
                try:
                    if env.session is None or not env.session.is_websocket_enabled():
                        Log.warn(f"{token_preview} WS dead — reconnecting")
                        ok, err_type = await env._reconnect_ws()
                        if not ok:
                            Log.join_fail(token_preview, f"reconnect failed ({err_type})")
                            flagged.add(token)
                            await cache.evict(token, flag=True)
                            _pool_record(token, "rate_limited" if err_type == "429" else "network")
                            _pool_release(token)
                            dead_tokens.add(token)
                            cooldown_until.pop(token, None)
                            results["flagged"] += 1
                            continue
                except Exception as e:
                    Log.join_fail(token_preview, "pre-flight error", str(e)[:80])
                    continue

                try:
                    success, result = await env.joiner.join_server_safe(
                        invite,
                        skip_captcha=False,
                        fast_mode=True,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    success = False
                    result = {"error": str(e), "_is_crash": True}
                    Log.join_fail(token_preview, "crash in join_server", str(e)[:120])

                env.stats.last_used = time.time()

                kind = (result or {}).get("kind", "")

                # ----- success -----
                if success:
                    guild = (result or {}).get("guild") or {}
                    guild_name = guild.get("name", "Unknown")
                    used_captcha = bool((result or {}).get("used_captcha") or (result or {}).get("_used_captcha"))
                    join_source = "browser" if (result or {}).get("joined_from_browser") else "api"
                    _ui.add_joined(guild_name, "joined")
                    Log.join_success(selected_idx, n, token_preview, guild_name, used_captcha, source=join_source)

                    # Persist invite IMMEDIATELY so a crash mid-delay doesn't replay it.
                    remaining_invites.pop(0)
                    try:
                        save_invites(invite_path, remaining_invites)
                    except Exception:
                        pass

                    # Run bypasses
                    try:
                        await _run_bypasses(env, result, config)
                    except Exception as e:
                        Log.warn(f"[BYPASS] {token_preview} unhandled: {str(e)[:80]}")

                    env.stats.join_count += 1
                    env.stats.fail_count = 0
                    env.stats.consecutive_10008 = 0
                    _consecutive_403.pop(token, None)
                    cooldown_until.pop(token, None)
                    results["success"] += 1
                    _pool_record(token, "success")

                    delay = env._compute_post_join_delay(config)
                    await asyncio.sleep(delay)

                    # cursor already advanced on selection; no `cursor += 1` here.

                # ----- failures -----
                else:
                    if kind == "invite_invalid":
                        Log.join_fail(invite, "invalid invite — removed")
                        remaining_invites.pop(0)
                        try:
                            save_invites(invite_path, remaining_invites)
                        except Exception:
                            pass
                        results["invalid_invites"] += 1

                    elif kind == "token_invalid":
                        # 401: verify via @me before permanent delete
                        Log.warn(f"{token_preview} — 401, verifying via @me...")
                        verification = await env.verify_token_live()
                        if verification.status == "dead":
                            Log.evict(token_preview, "token_invalid (verified 401)")
                            flagged.add(token)
                            await cache.evict(token, flag=True)
                            _pool_release(token)
                            dead_tokens.add(token)
                            cooldown_until.pop(token, None)
                            results["flagged"] += 1
                            # Double-check via the purge rule before deleting the
                            # source line: transient/restricted -> keep the line.
                            dead = await confirm_dead(token, env.proxy)
                            if dead and purge_dead_token(
                                token, tokens_path, reason=dead
                            ):
                                Log.warn(
                                    f"[PURGE] {token[:15]}... removed from "
                                    f"tokens.txt ({dead})"
                                )
                        else:
                            # live/restricted/transient → keep token
                            Log.warn(
                                f"{token_preview} — 401 but @me={verification.status}, "
                                f"keeping ({verification.reason})"
                            )
                            env.stats.fail_count += 1
                            results["failed"] += 1
                            await asyncio.sleep(random.uniform(3, 7))

                    elif kind == "token_unverified":
                        raw = (result or {}).get("error") or ""
                        code = (result or {}).get("code")
                        Log.warn(
                            f"{token_preview} — 403 UNVERIFIED (code={code}) — "
                            f"needs email verification: {raw[:120]}"
                        )
                        # Account-level: never retry this token, leave the invite.
                        _pool_release(token)
                        unverified_tokens.add(token)
                        results["unverified"] += 1
                        env.stats.fail_count += 1
                        await asyncio.sleep(random.uniform(1, 3))

                    elif kind == "join_forbidden":
                        raw = (result or {}).get("error") or ""
                        code = (result or {}).get("code")
                        Log.warn(
                            f"{token_preview} — 403 ACCESS DENIED (code={code}): "
                            f"{raw[:120]}"
                        )
                        # Guild-level: two 403s on the same invite -> drop the invite.
                        _invite_403[invite] = _invite_403.get(invite, 0) + 1
                        if _invite_403[invite] >= 2:
                            Log.warn(
                                f"Invite {invite} blocked for multiple tokens — removed"
                            )
                            remaining_invites.pop(0)
                            try:
                                save_invites(invite_path, remaining_invites)
                            except Exception:
                                pass
                            results["blocked_invites"] += 1
                            _invite_403.pop(invite, None)
                        # Token-level: 403x2 across invites -> timed cooldown.
                        _consecutive_403[token] = _consecutive_403.get(token, 0) + 1
                        if _consecutive_403[token] >= 2:
                            secs = int(config.get("cooldown_seconds", 600))
                            cooldown_until[token] = time.time() + secs
                            _consecutive_403.pop(token, None)
                            Log.warn(
                                f"{token_preview} — 403x2, cooling down {secs}s"
                            )
                        env.stats.fail_count += 1
                        results["failed"] += 1
                        await asyncio.sleep(random.uniform(3, 7))

                    elif kind == "mfa_required":
                        # MFA → NOT locked, skip this invite
                        Log.warn(f"{token_preview} — MFA required, skipping invite")
                        env.stats.fail_count += 1
                        results["failed"] += 1
                        await asyncio.sleep(random.uniform(3, 7))

                    elif kind == "cloudflare":
                        raw_err = ((result or {}).get("error") or "Cloudflare block")[:200]
                        Log.cloudflare(token_preview)
                        Log.warn(f"   → {raw_err}")
                        env.stats.fail_count += 1
                        if env.stats.fail_count >= max_fails:
                            flagged.add(token)
                            await cache.evict(token, flag=True)
                            _pool_record(token, "network")
                            _pool_release(token)
                            dead_tokens.add(token)
                            cooldown_until.pop(token, None)
                            results["flagged"] += 1
                        else:
                            results["failed"] += 1
                        await asyncio.sleep(random.uniform(3, 7))

                    elif kind == "unknown_message_10008":
                        # 10008 = token+proxy anti-abuse signal. Never retry in
                        # the same session, never rebuild on the same proxy: let
                        # ProxyPool decide cooldown/quarantine for the pair.
                        env.stats.consecutive_10008 += 1
                        env.stats.last_10008_retry_at = time.time()
                        env.stats.fail_count += 1
                        decision = _pool_record(token, "unknown_message_10008")
                        action = getattr(decision, "action", None) if decision else None
                        # Safety guard: persistent 10008 without a pool
                        # quarantine must not loop forever (e.g. pool=None).
                        if (
                            env.stats.consecutive_10008 >= 5
                            and action != "quarantine_proxy"
                        ):
                            Log.evict(token_preview, "10008 persistent")
                            flagged.add(token)
                            await cache.evict(token, flag=True)
                            _pool_release(token)
                            dead_tokens.add(token)
                            cooldown_until.pop(token, None)
                            results["flagged"] += 1
                        elif action == "quarantine_proxy":
                            # Proxy is bad for this run; the token is not flagged
                            # (its env was bound to the quarantined proxy).
                            Log.warn(
                                f"{token_preview} — 10008 x{env.stats.consecutive_10008}, "
                                f"proxy quarantined"
                            )
                            await cache.evict(token, flag=False)
                            dead_tokens.add(token)
                            cooldown_until.pop(token, None)
                            _pool_release(token)
                            results["failed"] += 1
                        elif action == "cooldown_token":
                            cooldown_until[token] = decision.cooldown_until
                            Log.warn(
                                f"{token_preview} — 10008 x{env.stats.consecutive_10008}, "
                                f"token cooling down"
                            )
                            results["failed"] += 1
                        else:
                            # cooldown_pair / continue / no pool: cool this
                            # token down without evicting/rebuilding/releasing.
                            cooldown_until[token] = (
                                decision.cooldown_until
                                if decision and getattr(decision, "cooldown_until", None)
                                else time.time() + 600
                            )
                            Log.warn(
                                f"{token_preview} — 10008 x{env.stats.consecutive_10008}, "
                                f"pair cooling down"
                            )
                            results["failed"] += 1
                        await asyncio.sleep(random.uniform(2, 4))

                    elif kind == "rate_limited":
                        Log.warn(f"{token_preview} — rate limited")
                        env.stats.fail_count += 1
                        ra = (result or {}).get("retry_after") or 5
                        if env.stats.fail_count >= max_fails:
                            await cache.evict(token, flag=False)
                            _pool_record(token, "rate_limited", retry_after=ra)
                            _pool_release(token)
                            dead_tokens.add(token)
                            cooldown_until.pop(token, None)
                            results["failed"] += 1
                        else:
                            results["failed"] += 1
                        await asyncio.sleep(min(ra + random.uniform(0.5, 2), 12))

                    else:
                        env.stats.fail_count += 1
                        raw = ((result or {}).get("error") or (result or {}).get("_raw_response") or "Unknown")[:120]
                        Log.warn(f"{token_preview} — {kind or 'error'}: {raw}")
                        if env.stats.fail_count >= max_fails:
                            await cache.evict(token, flag=False)
                            _pool_record(token, "network")
                            _pool_release(token)
                            dead_tokens.add(token)
                            cooldown_until.pop(token, None)
                            results["failed"] += 1
                        else:
                            results["failed"] += 1
                        await asyncio.sleep(random.uniform(3, 7))

            finally:
                env._in_use = False

            # Build-number refresh every 10 selections (cheap, prevents stale fp)
            if cursor % 10 == 0:
                try:
                    from core.headers import force_refresh_build_number
                    await force_refresh_build_number(proxy=env.proxy)
                except Exception:
                    pass

    finally:
        # ----------------- 5. Cleanup -----------------
        # Cancel any pending warmup tasks via the scheduler.
        try:
            await scheduler.cancel_all()
        except Exception:
            pass

        try:
            await cache.teardown_all()
        except Exception:
            pass
        try:
            _ui.stop()
        except Exception:
            pass

    # Save remaining invites
    try:
        save_invites(invite_path, remaining_invites)
    except Exception:
        pass

    Log.init(
        f"ROTATE-SUMMARY | Joined: {results['success']} | Failed: {results['failed']} | "
        f"Flagged: {results['flagged']} | Build-failed: {len(build_failed)} | "
        f"Invalid Invites: {results['invalid_invites']} | "
        f"Blocked Invites: {results['blocked_invites']} | "
        f"Unverified: {results['unverified']} | Remaining: {len(remaining_invites)}"
    )
    print(f"  {NexusColor.LIGHTBLUE}{'='*40}{NexusColor.RESET}")


async def main_async():
    _ui.print_banner()
    print_header("~ NoxoFusion Token Joiner ~ \n                                           Fully Integrated Async By NoxoFusion ")

    print()
    
    await asyncio.sleep(0.3)

    config = load_config()
    output_dir = os.path.join(_original_cwd, "data", "output")
    os.makedirs(output_dir, exist_ok=True)
    
    # ==================== ROTATE MODE ====================
    if config.get("rotate_mode"):
        print_header("~ Rotate Mode ~")
        
        tokens_file = prompt(
            "Tokens file",
            default="data/input/tokens.txt",
            required=True,
            validator=validate_tokens_file
        )
        tokens_path = resolve_path(tokens_file)
        tokens = load_tokens(tokens_path)
        
        if not tokens:
            print(f"  {NexusColor.RED}No tokens found in {tokens_file}{NexusColor.RESET}")
            return
        
        proxies = []
        proxies_file = prompt("Proxies file (optional)", default="data/input/proxies.txt", required=False)
        if proxies_file:
            proxies_path = resolve_path(proxies_file)
            proxies = load_proxies(proxies_path)
        
        print(f"\n  Tokens: {len(tokens)} | Proxies: {len(proxies)}")
        
        if not prompt_bool("Start rotate-mode?"):
            return
        
        await rotate_token_join_mode(tokens, proxies, config, tokens_path=tokens_path)
        return
    
    # ==================== TOKEN-FILLING MODE ====================
    if config.get("token_filling"):
        print_header("~ Token-Filling Mode ~")
        
        tokens_file = prompt(
            "Tokens file", 
            default="data/input/tokens.txt", 
            required=True,
            validator=validate_tokens_file
        )
        tokens_path = resolve_path(tokens_file)
        tokens = load_tokens(tokens_path)
        
        if not tokens:
            print(f"  {NexusColor.RED}No tokens found in {tokens_file}{NexusColor.RESET}")
            return
        
        proxies = []
        proxies_file = prompt("Proxies file (optional)", default="data/input/proxies.txt", required=False)
        if proxies_file:
            proxies_path = resolve_path(proxies_file)
            proxies = load_proxies(proxies_path)
        
        print(f"\n  Tokens: {len(tokens)} | Proxies: {len(proxies)}")
        
        if not prompt_bool("Start token-filling?"):
            return
        
        await token_filling_mode(tokens, proxies, config, tokens_path=tokens_path)
        return

    # ==================== NORMAL MODE ====================

    # ==================== REQUIRED INPUTS ====================
    print_section("Target Info")
    
    # Tokens file with validation
    tokens_file = prompt(
        "Tokens file", 
        default="data/input/tokens.txt", 
        required=True,
        validator=validate_tokens_file
    )
    tokens_path = resolve_path(tokens_file)
    
    # Invite code with validation
    invite = prompt(
        "Invite link/code", 
        required=True,
        validator=validate_invite_code
    )
    
    # Fetch invite info immediately with validation
    invite_code = invite.split("/")[-1].split("?")[0]
    loading_animation("Validating invite code...", duration=1)
    
    invite_valid = False
    try:
        import httpx
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                f"https://discord.com/api/v9/invites/{invite_code}?with_counts=true",
                headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:149.0) Gecko/20100101 Firefox/149.0"},
                timeout=10
            )
            if resp.is_success:
                guild_info = resp.json()
                guild_name = guild_info.get("guild", {}).get("name", "Unknown")
                guild_id = guild_info.get("guild", {}).get("id", "Unknown")
                member_count = guild_info.get("approximate_member_count", "?")
                
                box_lines = [
                    f"{NexusColor.GREEN}✅ Server found & valid{NexusColor.RESET}",
                    f"Name: {NexusColor.LIGHTBLUE}{guild_name}{NexusColor.RESET}",
                    f"ID:   {NexusColor.LIGHTBLACK}{guild_id}{NexusColor.RESET}",
                    f"Pop:  {NexusColor.YELLOW}{member_count:,}{NexusColor.RESET}" if isinstance(member_count, int) else f"Pop: {member_count}"
                ]
                print()
                box_print(box_lines)
                invite_valid = True
                
            elif resp.status_code == 404:
                print(f"\n   {NexusColor.RED}❌ INVALID INVITE: Code '{invite_code}' not found or expired{NexusColor.RESET}")
                print(f"   {NexusColor.YELLOW}Please check the invite link and try again.{NexusColor.RESET}\n")
            elif resp.status_code == 429:
                print(f"\n   {NexusColor.YELLOW}⚠ Rate limited checking invite. Proceeding anyway...{NexusColor.RESET}\n")
                invite_valid = True  # Assume valid if rate limited
            else:
                print(f"\n   {NexusColor.YELLOW}⚠ Could not validate invite (HTTP {resp.status_code}). Proceeding anyway...{NexusColor.RESET}\n")
                invite_valid = True  # Assume valid on other errors
                
    except Exception as e:
        print(f"\n   {NexusColor.YELLOW}⚠ Could not validate invite: {e}. Proceeding anyway...{NexusColor.RESET}\n")
        invite_valid = True  # Assume valid on exception
    
    # Exit if invite is definitely invalid
    if not invite_valid:
        sys.exit(1)
    
    print()
    
    # ==================== OPTIONAL INPUTS ====================
    print_section("Configuration")
    
    # Proxies file with validation (optional)
    proxies_file = prompt(
        "Proxies file (optional)", 
        default="data/input/proxies.txt",
        validator=validate_proxies_file
    )
    proxies_path = resolve_path(proxies_file) if proxies_file else None
    
    concurrency = prompt_int("Concurrency (Parallel Workers)", default=5)
    
    # ==================== FLAGS ====================
    print_section("Options")
    
    check_proxies_flag = prompt_bool("Check proxies", default=True)
    check_tokens_flag = prompt_bool("Check tokens", default=True)
    skip_unverified = prompt_bool("Skip unverified", default=True)
    skip_captcha = prompt_bool("Skip captcha solving? (Choose No to solve immediately)", default=False)
    
    # ==================== SUMMARY ====================
    print()
    loading_animation("Preparing configuration...", duration=0.5)
    
    summary = [
        f"{NexusColor.LIGHTBLUE}Configuration Summary{NexusColor.RESET}",
        f"Tokens:   {tokens_file}",
        f"Invite:   {invite}",
        f"Proxies:  {proxies_file or 'None'}",
        f"Workers:  {concurrency}",
        f"Speed:    {NexusColor.PURPLE}FAST{NexusColor.RESET}",
        f"Warmup:   Enabled",
        f"Captcha:  {'Defer to Phase 2' if skip_captcha else 'Solve Immediately'}",
        f"Mode:     Standard"
    ]
    box_print(summary)
    print()
    
    if not prompt_bool("Start Joiner", default=True):
        print(f"\n{NexusColor.RED}Cancelled.{NexusColor.RESET}")
        sys.exit(0)
    
    # Transition
    print()
    loading_animation("Initializing joiner...", duration=1.5)
    clear_screen()
    print_header("RUNNING JOINER")

    # Start dynamic title bar updater
    _global_stats.start_time = time.time()
    _global_stats.start_title_updater()
    
    # ==================== LOAD DATA ====================
    # Load tokens with validation
    tokens = load_tokens(tokens_path)
    if not tokens:
        print(f"\n{NexusColor.RED}❌ CRITICAL ERROR: No valid tokens found in {tokens_file}!{NexusColor.RESET}")
        print(f"   {NexusColor.YELLOW}Expected format:{NexusColor.RESET}")
        print(f"   {NexusColor.LIGHTBLACK}  - Plain token: MTQ2MDE2...{NexusColor.RESET}")
        print(f"   {NexusColor.LIGHTBLACK}  - With email: email@example.com:password:MTQ2MDE2...{NexusColor.RESET}")
        print(f"\n   {NexusColor.YELLOW}Please check the file and try again.{NexusColor.RESET}\n")
        sys.exit(1)
        
    print(f"\n {NexusColor.GREEN}▶{NexusColor.RESET} Loaded {NexusColor.LIGHTBLUE}{len(tokens)}{NexusColor.RESET} tokens")
    
    # Load proxies with validation
    proxies = []
    if proxies_path:
        proxies = load_proxies(proxies_path)
        if not proxies:
            print(f"\n{NexusColor.RED}❌ WARNING: No valid proxies found in {proxies_file}!{NexusColor.RESET}")
            print(f"   {NexusColor.YELLOW}Expected format:{NexusColor.RESET}")
            print(f"   {NexusColor.LIGHTBLACK}  - With auth: user:pass@ip:port{NexusColor.RESET}")
            print(f"   {NexusColor.LIGHTBLACK}  - Without auth: ip:port{NexusColor.RESET}")
            
            retry = prompt_bool("Continue without proxies", default=False)
            if not retry:
                print(f"\n{NexusColor.RED}Cancelled.{NexusColor.RESET}")
                sys.exit(1)
        else:
            print(f" {NexusColor.GREEN}▶{NexusColor.RESET} Loaded {NexusColor.LIGHTBLUE}{len(proxies)}{NexusColor.RESET} proxies")
    
    await asyncio.sleep(1) # Pause before verifying

    # ==================== PROXY PRE-CHECK ====================
    if proxies and check_proxies_flag:
        print_section("Pre-check: Proxies")
        original_count = len(proxies)
        proxies = await check_proxies(proxies, threads=90, output_dir=output_dir)
        
        if not proxies:
            print(f"\n{NexusColor.RED}❌ CRITICAL ERROR: No working proxies!{NexusColor.RESET}")
            print(f"   {NexusColor.YELLOW}All {original_count} proxies are dead or unreachable.{NexusColor.RESET}")
            print(f"\n   {NexusColor.YELLOW}Solutions:{NexusColor.RESET}")
            print(f"   {NexusColor.LIGHTBLACK}  - Use different proxy list{NexusColor.RESET}")
            print(f"   {NexusColor.LIGHTBLACK}  - Skip proxy check (not recommended){NexusColor.RESET}")
            print(f"   {NexusColor.LIGHTBLACK}  - Continue without proxies (risky){NexusColor.RESET}")
            print()
            
            continue_anyway = prompt_bool("Continue without proxies (NOT recommended)", default=False)
            if not continue_anyway:
                sys.exit(1)
            else:
                print(f"   {NexusColor.YELLOW}⚠ Proceeding without proxies - your IP will be exposed{NexusColor.RESET}\n")
    
    # Lock browser timezone/locale to the exit IP before any profile is built
    # (token pre-check below also creates profiles).
    await warm_geo_for(proxies)

    # ==================== TOKEN PRE-CHECK ====================
    if check_tokens_flag:
        print_section("Pre-check: Tokens")
        verified, unverified, invalid = await check_tokens(
            tokens, proxies, threads=min(concurrency * 2, 20),
            config=config, skip_unverified=skip_unverified
        )
        if skip_unverified:
            tokens = verified
        else:
            tokens = verified + unverified
        
        if not tokens:
            print(f"\n{NexusColor.RED}❌ CRITICAL ERROR: No valid tokens to proceed!{NexusColor.RESET}")
            print(f"   {NexusColor.YELLOW}Reasons:{NexusColor.RESET}")
            if invalid:
                print(f"   {NexusColor.LIGHTBLACK}  - {len(invalid)} tokens are invalid/expired{NexusColor.RESET}")
            if unverified and skip_unverified:
                print(f"   {NexusColor.LIGHTBLACK}  - {len(unverified)} tokens are unverified (skipped){NexusColor.RESET}")
            print(f"\n   {NexusColor.YELLOW}Solutions:{NexusColor.RESET}")
            print(f"   {NexusColor.LIGHTBLACK}  - Use different tokens{NexusColor.RESET}")
            if unverified and skip_unverified:
                print(f"   {NexusColor.LIGHTBLACK}  - Set 'Skip unverified' to No{NexusColor.RESET}")
            print()
            sys.exit(1)
    
    # ==================== RESULTS TRACKING ====================
    results = {
        "success": 0, "success_with_captcha": 0, "success_no_captcha": 0,
        "failed": 0, "failed_403": 0, "failed_flagged": 0,
        "skipped_unverified": 0, "skipped_captcha": 0, "errors": []
    }
    
    successful_tokens = []
    failed_403_tokens = []
    flagged_tokens = []
    captcha_tokens_to_retry = []
    joined_server_name = [None] # Use a list to allow modification within nested scopes
    
    # Real-time save
    realtime_save_lock = asyncio.Lock()
    realtime_save_file = [None]

    # ==================== MAIN PROCESSING ====================
    print_section("Joining Process")
    
    # Exclusive proxy leases: one proxy per token via _acquire_assignments
    # (no round-robin sharing, no wrap-around; excess tokens deferred)
    total_tokens = len(tokens)
    total_proxies = len(proxies)
    normal_proxy_assignment = {}

    if total_proxies > 0:
        normal_proxy_assignment, deferred, _pool = _acquire_assignments(tokens, proxies, None)
        if total_tokens > total_proxies:
            print(f" {NexusColor.YELLOW}⚠{NexusColor.RESET} More tokens ({total_tokens}) than proxies ({total_proxies}).")
            print(f"   Each join REQUIRES a unique proxy. {NexusColor.YELLOW}Skipping {total_tokens - total_proxies} tokens.{NexusColor.RESET}")
        elif total_proxies > total_tokens:
            print(f" {NexusColor.LIGHTBLUE}ℹ{NexusColor.RESET} More proxies ({total_proxies}) than tokens ({total_tokens}).")
            print(f"   Using {total_tokens} unique proxies.")
        if deferred:
            print(f" {NexusColor.YELLOW}⚠{NexusColor.RESET} Deferred {len(deferred)} token(s): no exclusive proxy lease")
            tokens = [t for t in tokens if t in normal_proxy_assignment]
        if not tokens:
            print(f" {NexusColor.RED}❌ CRITICAL ERROR: No token could be leased a proxy!{NexusColor.RESET}")
            sys.exit(1)

        print(f" {NexusColor.GREEN}✔{NexusColor.RESET} 1:1 Proxy Mapping: {NexusColor.LIGHTBLUE}{len(tokens)}{NexusColor.RESET} unique pairs prepared")
    else:
        print(f" {NexusColor.YELLOW}⚠{NexusColor.RESET} No proxies loaded. All joins will use your local IP.")

    print(f" Target: {NexusColor.LIGHTBLUE}{invite}{NexusColor.RESET} | Workers: {NexusColor.LIGHTBLUE}{concurrency}{NexusColor.RESET} | Speed: {NexusColor.PURPLE}FAST{NexusColor.RESET}")
    print()
    
    # Initialize adaptive rate limiter
    rate_limiter = AdaptiveRateLimiter()
    
    print(f" {NexusColor.PURPLE}⚡ Fast mode - Aggressive timing, some risk{NexusColor.RESET}")
    print()

    semaphore = asyncio.Semaphore(concurrency)
    
    async def save_token_realtime(token: str, server_name: str):
        """Save token to file immediately after successful join (thread-safe)."""
        async with realtime_save_lock:
            if realtime_save_file[0] is None:
                safe_name = re.sub(r'[^a-zA-Z0-9_-]', '_', server_name)[:30]
                realtime_save_file[0] = os.path.join(output_dir, f"joined_{safe_name}_realtime.txt")
                with open(realtime_save_file[0], "w") as f:
                    f.write("")
            with open(realtime_save_file[0], "a") as f:
                f.write(token + "\n")
            return realtime_save_file[0]
    
    async def worker(index, token):
        async with semaphore:
            # Apply adaptive delay before processing each token
            await rate_limiter.wait()
            
            proxy = normal_proxy_assignment.get(token) if proxies else None
            success, info = await process_token(index, token, proxy, invite, skip_captcha, config)
            
            # Update shared results and rate limiter based on result
            if success:
                results["success"] += 1
                successful_tokens.append(info["token"])
                await rate_limiter.record_success()
                await _global_stats.increment_joined()  # Update global stats

                if info["used_captcha"]:
                    results["success_with_captcha"] += 1
                    await rate_limiter.record_captcha() # Even successful captcha increases vigilance
                else:
                    results["success_no_captcha"] += 1

                if joined_server_name[0] is None:
                    joined_server_name[0] = info["guild_name"]

                # Real-time save
                await save_token_realtime(info["token"], info.get("guild_name", "unknown"))

            else:
                if info["type"] == "captcha":
                    results["skipped_captcha"] += 1
                    captcha_tokens_to_retry.append((index, token))
                    await rate_limiter.record_captcha()
                elif info["type"] == "flagged":
                    results["failed"] += 1
                    results["failed_flagged"] += 1
                    flagged_tokens.append(info["token"])
                    await rate_limiter.record_flag()
                    await _global_stats.increment_failed()  # Update global stats
                elif info["type"] == "unverified":
                    results["skipped_unverified"] += 1
                else: # failed
                    results["failed"] += 1
                    if info.get("is_403"):
                        results["failed_403"] += 1
                        failed_403_tokens.append(info["token"])
                    await _global_stats.increment_failed()  # Update global stats
    
    # Standard multi-threaded (now async) mode
    tasks = [asyncio.create_task(worker(i, token)) for i, token in enumerate(tokens)]
    await asyncio.gather(*tasks)

    # ==================== PHASE 2: DEFERRED CAPTCHA ====================
    if skip_captcha and captcha_tokens_to_retry:
        print()
        print_section(f"Phase 2: Deferred Captcha ({len(captcha_tokens_to_retry)} tokens)")
        print(f" {NexusColor.LIGHTBLUE}ℹ{NexusColor.RESET} Retrying {len(captcha_tokens_to_retry)} tokens with captcha solve enabled...")
        print()
        
        # Reset semaphore for captcha retry phase, lower concurrency to save RAM
        captcha_semaphore = asyncio.Semaphore(min(concurrency, 3)) # Max 3 concurrent browsers
        
        async def captcha_worker(original_idx, token):
            async with captcha_semaphore:
                await rate_limiter.wait() # Apply delay for captcha retries
                proxy = normal_proxy_assignment.get(token) if proxies else None
                success, info = await process_token(original_idx, token, proxy, invite, False, config) # Force captcha solve
                
                # Update shared results and rate limiter based on result
                # Note: results["skipped_captcha"] was decremented in the main loop, so we only update success/fail here
                if success:
                    results["success"] += 1
                    successful_tokens.append(info["token"])
                    await rate_limiter.record_success()
                    if info["used_captcha"]:
                        results["success_with_captcha"] += 1
                    else:
                        results["success_no_captcha"] += 1
                    
                    if joined_server_name[0] is None:
                        joined_server_name[0] = info["guild_name"]

                    # Real-time save
                    await save_token_realtime(info["token"], info.get("guild_name", "unknown"))
                else:
                    results["failed"] += 1
                    if info["type"] == "flagged":
                        results["failed_flagged"] += 1
                        flagged_tokens.append(info["token"])
                        await rate_limiter.record_flag()
                    elif info.get("is_403"):
                        results["failed_403"] += 1
                        failed_403_tokens.append(info["token"])

        captcha_tasks = [asyncio.create_task(captcha_worker(original_idx, token)) for original_idx, token in captcha_tokens_to_retry]
        await asyncio.gather(*captcha_tasks)

    # ==================== SAVE FAILED TOKENS ====================
    if failed_403_tokens:
        with open(os.path.join(output_dir, "failed_403_tokens.txt"), "w") as f:
            f.write("\n".join(failed_403_tokens))
        print(f" {NexusColor.RED}✘{NexusColor.RESET} Saved {len(failed_403_tokens)} failed tokens to {NexusColor.RED}failed_403_tokens.txt{NexusColor.RESET}")

    # ==================== FINAL BATCH SAVE ====================
    if successful_tokens and joined_server_name[0]:
        safe_name = re.sub(r'[^a-zA-Z0-9_-]', '_', joined_server_name[0])[:30]
        joined_filename = os.path.join(output_dir, f"joinedtokens_{safe_name}.txt")
        with open(joined_filename, "w") as f:
            f.write("\n".join(successful_tokens))
        print(f" {NexusColor.GREEN}✔{NexusColor.RESET} Final save: {len(successful_tokens)} tokens → {NexusColor.GREEN}{joined_filename}{NexusColor.RESET}")

    # ==================== SUMMARY ====================
    print()
    loading_animation("Generating report...", duration=1)
    
    summary_lines = [
        f"{NexusColor.LIGHTBLUE}FINAL RESULTS{NexusColor.RESET}",
        f"✅ Success:  {NexusColor.GREEN}{results['success']}{NexusColor.RESET} (Captcha: {results['success_with_captcha']})",
        f"❌ Failed:   {NexusColor.RED}{results['failed']}{NexusColor.RESET}",
        f"🚫 Flagged:  {NexusColor.RED}{results['failed_flagged']}{NexusColor.RESET}",
        f"⚠️  Skipped:  {NexusColor.YELLOW}{results['skipped_unverified']}{NexusColor.RESET} unverified"
    ]
    box_print(summary_lines)
    print()

    # Stop title bar updater
    _global_stats.stop_title_updater()

    # Cleanup: Give time for browser processes to close properly
    print(f"\n {NexusColor.LIGHTBLACK}Cleaning up...{NexusColor.RESET}")

    # Cancel any remaining tasks
    tasks = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
    for task in tasks:
        task.cancel()

    # Wait for cancellation with timeout
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)

    # Give extra time for subprocess cleanup
    await asyncio.sleep(0.5)

    sys.exit(0 if results["success"] > 0 else 1)


def main():
    try:
        # Use ProactorEventLoop on Windows for better subprocess handling
        if sys.platform == 'win32':
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

        asyncio.run(main_async())
    except KeyboardInterrupt:
        print(f"\n{NexusColor.YELLOW}Interrupted by user{NexusColor.RESET}")
        sys.exit(1)
    except Exception as e:
        print(f"\n{NexusColor.RED}Error: {e}{NexusColor.RESET}")
        import traceback
        traceback.print_exc()
        sys.exit(1)

if __name__ == "__main__":
    main()
