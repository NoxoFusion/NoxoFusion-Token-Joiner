#!/usr/bin/env python3
"""
Proxy Checker Module - Async version
"""

import os
import sys
import asyncio
import httpx
from typing import List, Tuple

_script_dir = os.path.dirname(os.path.abspath(__file__))
if _script_dir not in sys.path:
    sys.path.insert(0, _script_dir)

from ui.color import NexusColor
from ui.gradient import GradientPrinter
from core.proxy_utils import to_httpx_proxy, to_url


async def check_single_proxy(index: int, proxy: str, total: int) -> Tuple[int, str, bool, str]:
    """Check if a proxy is working with realistic headers."""
    try:
        # Normalize every documented input format (idempotent for URLs).
        proxy_url = to_httpx_proxy(proxy)
        if not proxy_url:
            # Never check an unparsable proxy directly: a direct 200 would
            # mark the broken line as working.
            return index, proxy, False, "Invalid proxy"

        headers = {
            "accept": "application/json",
            "accept-encoding": "gzip, deflate, br",
            "accept-language": "en-US,en;q=0.9",
            "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        }
        
        # httpx uses 'proxy' (singular) for single proxy URL
        async with httpx.AsyncClient(
            proxy=proxy_url,
            headers=headers,
            timeout=10.0,
            follow_redirects=True
        ) as client:
            response = await client.get("https://discord.com/api/v9/gateway")
            if response.status_code < 400:
                return index, proxy, True, None
            else:
                return index, proxy, False, f"HTTP {response.status_code}"
    except httpx.ProxyError:
        return index, proxy, False, "Proxy Error"
    except (httpx.ConnectTimeout, httpx.ReadTimeout):
        return index, proxy, False, "Timeout"
    except Exception as e:
        return index, proxy, False, str(e)[:30]


async def filter_healthy_proxies(proxies, *, concurrency: int = 20) -> list:
    """Return the proxies that pass ``check_single_proxy``, in input order.

    Pure filtering helper: never writes any file. Used by rotate mode to
    build the healthy proxy list handed to ``core.proxy_pool.ProxyPool``.
    """
    proxies = list(proxies or [])
    if not proxies:
        return []

    semaphore = asyncio.Semaphore(max(1, int(concurrency)))

    async def sem_check(i, p):
        async with semaphore:
            return await check_single_proxy(i, p, len(proxies))

    # gather (not as_completed) so the result keeps the caller's order.
    results = await asyncio.gather(
        *[sem_check(i, p) for i, p in enumerate(proxies)],
        return_exceptions=True,
    )
    healthy = []
    for result in results:
        if isinstance(result, BaseException):
            continue
        _index, proxy, working, _error = result
        if working:
            healthy.append(proxy)
    return healthy


async def check_proxies(proxies: list, threads: int = 50, output_dir: str = None) -> list:
    """
    Check a list of proxies and return working ones.
    """
    if not proxies:
        return []
        
    print(f"\n[Proxy Checker] Checking {len(proxies)} proxies with {threads} concurrency...")

    working_proxies = []
    dead_proxies = []
    checked = 0
    
    # Use a semaphore to limit concurrency
    semaphore = asyncio.Semaphore(threads)

    async def sem_check(i, p):
        async with semaphore:
            return await check_single_proxy(i, p, len(proxies))

    tasks = [sem_check(i, p) for i, p in enumerate(proxies)]
    
    for coro in asyncio.as_completed(tasks):
        index, proxy, working, error = await coro
        checked += 1
        proxy_preview = proxy[:40] + "..." if len(proxy) > 40 else proxy

        if working:
            working_proxies.append(proxy)
            if checked % 20 == 0 or checked == len(proxies):
                GradientPrinter.gradient_print(
                    input_text=f"Progress: {checked}/{len(proxies)} | ✅ {len(working_proxies)} | ❌ {len(dead_proxies)}",
                    start_color="#03f8fc", end_color="#7903ff",
                    prefix=f"  {NexusColor.PURPLE}[Progress]{NexusColor.RESET} "
                )
        else:
            dead_proxies.append(proxy)
            if len(dead_proxies) <= 5:
                GradientPrinter.gradient_print(
                    input_text=f"[{index+1}] ❌ {proxy_preview} -> {error}",
                    start_color="#ff001e", end_color="#7903ff", prefix=""
                )

    GradientPrinter.gradient_print(
        input_text=f"Results: {len(working_proxies)} working / {len(dead_proxies)} dead",
        start_color="#44ff00", end_color="#03f8fc",
        prefix=f"\n{NexusColor.LIGHTBLUE}[Proxy Check]{NexusColor.RESET} "
    )

    if output_dir and working_proxies:
        output_file = os.path.join(output_dir, "working_proxies.txt")
        with open(output_file, "w") as f:
            f.write("\n".join(working_proxies))
        GradientPrinter.gradient_print(
            input_text=f"Saved to working_proxies.txt",
            start_color="#44ff00", end_color="#03f8fc",
            prefix=f"{NexusColor.LIGHTBLUE}▶ {NexusColor.RESET}"
        )

    return working_proxies


def load_proxies(proxies_file: str) -> list:
    """Load and normalize proxies from file with de-duplication.

    Every documented format goes through core.proxy_utils.to_url(), the same
    parser the session and browser use, so a line cannot be valid for one
    transport and garbage for another.
    """
    proxies = []
    seen = set()
    try:
        with open(proxies_file, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                url = to_url(line)
                if url and url not in seen:
                    proxies.append(url)
                    seen.add(url)
    except FileNotFoundError:
        print(f"Error: Proxy file not found: {proxies_file}")
    return proxies


if __name__ == "__main__":
    import argparse
    _original_cwd = os.getcwd()
    
    parser = argparse.ArgumentParser(description="Check proxy health")
    parser.add_argument("-p", "--proxies", required=True, help="Path to proxies file")
    parser.add_argument("--threads", type=int, default=50, help="Concurrency")
    
    args = parser.parse_args()
    
    proxies_file = args.proxies if os.path.isabs(args.proxies) else os.path.join(_original_cwd, args.proxies)
    proxies = load_proxies(proxies_file)
    
    if proxies:
        GradientPrinter.gradient_print(
            input_text=f"Loaded {len(proxies)} proxies",
            start_color="#03f8fc", end_color="#7903ff",
            prefix=f"{NexusColor.LIGHTBLUE}▶ {NexusColor.RESET}"
        )
        working = asyncio.run(check_proxies(proxies, args.threads, _original_cwd))
        sys.exit(0 if working else 1)
