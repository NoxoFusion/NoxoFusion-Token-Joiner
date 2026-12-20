#!/usr/bin/env python3
"""
Token Checker Module - Async version with enhanced detection
"""

import os
import sys
import asyncio
import random
import time
from datetime import datetime, timezone
from typing import List, Tuple, Dict, Any

_script_dir = os.path.dirname(os.path.abspath(__file__))
if _script_dir not in sys.path:
    sys.path.insert(0, _script_dir)

from ui.color import NexusColor
from ui.gradient import GradientPrinter
from core.session_factory import DiscordSessionFactory
from core.headers import HeaderBuilder


# Discord epoch for snowflake ID parsing
DISCORD_EPOCH = 1420070400000


def format_account_age(user_id: str) -> str:
    """Calculate account age from Discord snowflake ID."""
    try:
        snowflake = int(user_id)
        created_ms = (snowflake >> 22) + DISCORD_EPOCH
        created_dt = datetime.fromtimestamp(created_ms / 1000, tz=timezone.utc)
        delta = datetime.now(timezone.utc) - created_dt
        years = delta.days // 365
        months = (delta.days % 365) // 30
        days = (delta.days % 365) % 30
        parts = []
        if years > 0:
            parts.append(f"{years}y")
        if months > 0:
            parts.append(f"{months}m")
        if days > 0 or not parts:
            parts.append(f"{days}d")
        return " ".join(parts)
    except (ValueError, OSError):
        return "Unknown"


async def check_single_token(
    index: int, token: str, proxy: str, total: int,
    config: dict, proxies: list = None
) -> Tuple[int, str, Dict[str, Any], str]:
    """
    Check a single token's health with enhanced validation.

    Flow:
      1. GET /library → 200=valid, 401=invalid, 403=locked
      2. GET /users/@me → user details
      3. GET /billing/subscriptions → nitro check
    """
    token = token.strip()
    if not token or len(token) < 50 or token.count('.') < 2:
        return index, token, {"valid": False, "error": "Invalid token format"}, None

    max_retries = 3
    proxy_list = proxies or ([proxy] if proxy else [])
    proxy_idx = index % len(proxy_list) if proxy_list else -1

    for attempt in range(max_retries):
        current_proxy = proxy_list[proxy_idx % len(proxy_list)] if proxy_list else None
        session = None

        try:
            from core.fingerprints import BrowserProfileFactory
            profile = BrowserProfileFactory.create_consistent_for_token(token, proxy=current_proxy)

            factory = DiscordSessionFactory(current_proxy, profile)
            session = factory.create(token)

            header_builder = HeaderBuilder(session, profile, token)
            headers = await header_builder.build(fp="")
            headers["authorization"] = token

            # Step 1: Check /library — fast locked/valid/invalid detection
            lib_resp = await session.get(
                "https://discord.com/api/v10/users/@me/library",
                headers=headers,
                timeout=15
            )

            if lib_resp.status_code == 401:
                return index, token, {
                    "valid": False, "status": "INVALID",
                    "error": "Invalid/expired token"
                }, None

            if lib_resp.status_code == 403:
                return index, token, {
                    "valid": False, "status": "LOCKED",
                    "error": "Token locked or banned"
                }, None

            if lib_resp.status_code == 429:
                try:
                    retry_after = lib_resp.json().get("retry_after", 5)
                    await asyncio.sleep(retry_after + random.uniform(0.5, 1.5))
                    continue
                except Exception:
                    pass

            if lib_resp.status_code != 200:
                raise Exception(f"Library check failed: {lib_resp.status_code}")

            # Step 2: Token is valid — get user details
            await asyncio.sleep(random.uniform(0.3, 0.8))

            me_resp = await session.get(
                "https://discord.com/api/v10/users/@me",
                headers=headers,
                timeout=15
            )

            if me_resp.status_code == 401:
                return index, token, {
                    "valid": False, "status": "INVALID",
                    "error": "Invalid/expired token"
                }, None

            if me_resp.status_code != 200:
                raise Exception(f"User info failed: {me_resp.status_code}")

            try:
                data = me_resp.json()
            except Exception:
                return index, token, {
                    "valid": False, "error": "Invalid JSON response"
                }, None

            user_id = data.get("id", "Unknown")
            email_verified = data.get("verified", False)
            phone = data.get("phone")

            details = {
                "valid": True,
                "status": "VALID",
                "verified": email_verified or phone is not None,
                "email_verified": email_verified,
                "phone_verified": phone is not None,
                "phone": phone,
                "username": data.get("username", "Unknown"),
                "id": user_id,
                "age": format_account_age(user_id),
                "email": data.get("email") or "None",
                "nitro": False,
            }

            # Step 3: Check nitro subscription
            try:
                await asyncio.sleep(random.uniform(0.2, 0.5))
                sub_resp = await session.get(
                    "https://discord.com/api/v10/users/@me/billing/subscriptions",
                    headers=headers,
                    timeout=10,
                )
                if sub_resp.status_code == 200:
                    sub_data = sub_resp.json()
                    if isinstance(sub_data, list) and len(sub_data) > 0:
                        details["nitro"] = True
            except Exception:
                pass  # Nitro check is non-critical

            return index, token, details, None

        except Exception as e:
            # Rotate proxy on failure
            if proxy_list:
                proxy_idx = (proxy_idx + 1) % len(proxy_list)
            await asyncio.sleep(random.uniform(1, 2))
            continue
        finally:
            if session is not None:
                try:
                    await session.close()
                except Exception:
                    pass

    return index, token, {
        "valid": False, "status": "SKIPPED",
        "error": "Max retries exceeded"
    }, None


async def check_tokens(
    tokens: list, proxies: list = None, threads: int = 20,
    config: dict = None,
    skip_unverified: bool = True
) -> tuple:
    """Check a list of tokens and return categorized results."""
    if not tokens:
        return [], [], []

    print(f"\n[Token Checker] Checking {len(tokens)} tokens with {threads} concurrency...")

    verified_tokens = []
    unverified_tokens = []
    invalid_tokens = []
    locked_tokens = []
    nitro_count = 0

    semaphore = asyncio.Semaphore(threads)

    async def sem_check(i, t, p):
        async with semaphore:
            await asyncio.sleep(random.uniform(0.1, 0.5))
            return await check_single_token(i, t, p, len(tokens), config, proxies)

    tasks = []
    for i, token in enumerate(tokens):
        proxy = proxies[i % len(proxies)] if proxies else None
        tasks.append(sem_check(i, token, proxy))

    for coro in asyncio.as_completed(tasks):
        index, token, status, error = await coro
        token_preview = token[:25] + "..." if len(token) > 25 else token

        if status is None or not status.get("valid"):
            token_status = (status or {}).get("status", "ERROR")
            error_reason = (status or {}).get("error", error or "Unknown error")

            if token_status == "LOCKED":
                color_start, color_end = "#ff6600", "#ff0066"
                icon = "🔒"
                locked_tokens.append(token)
            else:
                color_start, color_end = "#ff001e", "#7903ff"
                icon = "❌"
                invalid_tokens.append(token)

            GradientPrinter.gradient_print(
                input_text=f"[{index+1}/{len(tokens)}] {icon} {token_preview} -> {token_status}: {error_reason}",
                start_color=color_start, end_color=color_end, prefix=""
            )
        else:
            is_verified = status.get("verified", False)
            has_phone = status.get("phone_verified", False)
            has_nitro = status.get("nitro", False)
            username = status.get("username", "Unknown")
            age = status.get("age", "?")

            if has_nitro:
                nitro_count += 1

            if not is_verified:
                GradientPrinter.gradient_print(
                    input_text=f"[{index+1}/{len(tokens)}] ⚠️  {token_preview} -> {username} (Unverified) [{age}]",
                    start_color="#fcf803", end_color="#ff00aa", prefix=""
                )
                unverified_tokens.append(token)
            else:
                if has_nitro:
                    tag = "💎"
                    status_text = "Nitro"
                elif has_phone:
                    tag = "🌟"
                    status_text = "Verified + Phone"
                else:
                    tag = "✅"
                    status_text = "Verified"

                GradientPrinter.gradient_print(
                    input_text=f"[{index+1}/{len(tokens)}] {tag} {token_preview} -> {username} ({status_text}) [{age}]",
                    start_color="#44ff00" if not has_nitro else "#00d4ff",
                    end_color="#03f8fc",
                    prefix=""
                )
                verified_tokens.append(token)

    # Summary
    summary_parts = [
        f"✅ {len(verified_tokens)} verified",
        f"⚠️  {len(unverified_tokens)} unverified",
        f"🔒 {len(locked_tokens)} locked",
        f"❌ {len(invalid_tokens)} invalid",
    ]
    if nitro_count > 0:
        summary_parts.append(f"💎 {nitro_count} nitro")

    GradientPrinter.gradient_print(
        input_text=f"Results: {' | '.join(summary_parts)}",
        start_color="#44ff00", end_color="#03f8fc",
        prefix=f"\n{NexusColor.LIGHTBLUE}[Token Check]{NexusColor.RESET} "
    )

    return verified_tokens, unverified_tokens, invalid_tokens


def parse_token_line(line: str) -> str | None:
    """Parse a single line and extract the token."""
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    if ":" in line:
        parts = line.split(":")
        token = parts[-1]
        if "." in token and len(token) > 50:
            return token
    if "." in line and len(line) > 50 and "@" not in line:
        return line
    return None


def load_tokens(tokens_file: str) -> list:
    """Load tokens from file."""
    tokens = []
    try:
        with open(tokens_file, "r", encoding="utf-8") as f:
            for line in f:
                token = parse_token_line(line)
                if token:
                    tokens.append(token)
    except FileNotFoundError:
        print(f"Error: Token file not found: {tokens_file}")
    return tokens


if __name__ == "__main__":
    import argparse
    import json
    _original_cwd = os.getcwd()

    def load_config():
        config_path = os.path.join(os.path.dirname(_script_dir), "config.json")
        if os.path.exists(config_path):
            with open(config_path, "r", encoding="utf-8") as f:
                return json.load(f)
        return {}

    parser = argparse.ArgumentParser(description="Check Discord token health")
    parser.add_argument("-t", "--tokens", required=True, help="Path to tokens file")
    parser.add_argument("-p", "--proxies", help="Path to proxies file")
    parser.add_argument("--threads", type=int, default=20, help="Concurrency")

    args = parser.parse_args()
    config = load_config()

    tokens_file = args.tokens if os.path.isabs(args.tokens) else os.path.join(_original_cwd, args.tokens)
    tokens = load_tokens(tokens_file)

    proxies = []
    if args.proxies:
        from proxy_checker import load_proxies
        proxies_file = args.proxies if os.path.isabs(args.proxies) else os.path.join(_original_cwd, args.proxies)
        proxies = load_proxies(proxies_file)

    if tokens:
        GradientPrinter.gradient_print(
            input_text=f"Loaded {len(tokens)} tokens",
            start_color="#03f8fc", end_color="#7903ff",
            prefix=f"{NexusColor.LIGHTBLUE}▶ {NexusColor.RESET}"
        )
        verified, unverified, invalid = asyncio.run(
            check_tokens(tokens, proxies, args.threads, config)
        )
        sys.exit(0 if verified else 1)
