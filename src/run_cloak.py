"""Standalone CloakBrowser launcher — does NOT touch any existing module.

Reuses the exact captcha-solving environment:
  - solver.browser.BrowserFactory      (same launch kwargs as src/solver/captcha.py:234)
  - core.fingerprints.BrowserProfileFactory (same browserforge FP as the joiner)
Keeps the browser open indefinitely (no deadline) until you close the window.
"""

import argparse
import asyncio
import datetime
import json
import os
import random
import sys
import time


def ts():
    return datetime.datetime.now().strftime("%H:%M:%S")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from solver.browser import BrowserFactory  # noqa: E402
from core.fingerprints import BrowserProfileFactory  # noqa: E402


def load_config():
    with open(os.path.join(ROOT, "config.json"), "r", encoding="utf-8") as f:
        return json.load(f)


def first_invite_code():
    path = os.path.join(ROOT, "data", "input", "invite_code.txt")
    if not os.path.exists(path):
        return None
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#"):
                return line
    return None


def first_proxy():
    path = os.path.join(ROOT, "data", "input", "proxies.txt")
    if not os.path.exists(path):
        return None
    # Same parser as main.py/token_checker: validates formats, normalizes the
    # scheme, dedupes — 3-part/garbage lines are dropped instead of silently
    # falling back to local IP mid-run.
    from proxy_checker import load_proxies
    proxies = load_proxies(path)
    return proxies[0] if proxies else None


FP_PROBE = """() => {
  const n = navigator;
  const s = n.userAgentData || {};
  return {
    userAgent: n.userAgent,
    appVersion: n.appVersion,
    platform: n.platform,
    oscpu: n.oscpu || null,
    language: n.language,
    languages: (n.languages || []).join(','),
    timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
    tzOffset: new Date().getTimezoneOffset(),
    screen: screen.width + 'x' + screen.height + '@' + (window.devicePixelRatio || 1),
    viewport: window.innerWidth + 'x' + window.innerHeight,
    hardwareConcurrency: n.hardwareConcurrency,
    deviceMemory: n.deviceMemory,
    maxTouchPoints: n.maxTouchPoints,
    pdfViewerEnabled: n.pdfViewerEnabled,
    webdriver: n.webdriver,
    plugins: n.plugins.length,
    languages_ua: s.languages ? s.languages.join(',') : null,
    brands: s.brands ? s.brands.map(b => b.brand + '/' + b.version).join(', ') : null,
    mobile: s.mobile === undefined ? null : s.mobile,
    canvasHash: (() => {
      try {
        const c = document.createElement('canvas');
        const ctx = c.getContext('2d');
        ctx.textBaseline = 'top';
        ctx.font = '14px Arial';
        ctx.fillText('cloak', 2, 2);
        return c.toDataURL().slice(-48);
      } catch (e) { return 'n/a'; }
    })(),
  };
}"""


async def keep_alive(browser, page, started):
    """Hold the session open with NO deadline until browser window is closed."""
    last = time.time()
    while True:
        try:
            if not browser.is_connected():
                print(f"[{ts()}] [*] Browser disconnected (window closed). Exiting.", flush=True)
                return
            if page.is_closed():
                print(f"[{ts()}] [*] Page closed. Exiting.", flush=True)
                return
        except Exception as e:
            print(f"[{ts()}] [*] Session ended: {e}", flush=True)
            return

        now = time.time()
        if now - last >= 30:
            last = now
            print(f"[{ts()}] [*] Alive {int(now - started)}s — no timeout, staying open.",
                  flush=True)
        await asyncio.sleep(2)


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default=None, help="Override start URL")
    parser.add_argument("--proxy", default=None, help="Proxy URL (default: none)")
    parser.add_argument("--use-proxy", action="store_true",
                        help="Use first proxy from data/input/proxies.txt")
    args = parser.parse_args()

    config = load_config()
    engine = config.get("solver", {}).get("browser_engine", "cloakbrowser")

    # Resolve proxy FIRST: the profile must be geo-corrected to the egress IP.
    proxy = args.proxy
    if not proxy and args.use_proxy:
        proxy = first_proxy()

    # Top-tier FP: same factory the joiner/captcha flow uses (browserforge-backed)
    profile = BrowserProfileFactory.create_random()

    # Geo-correct locale/timezone to the ACTUAL egress IP. VPN is system-wide,
    # so with no --proxy the egress is this machine's public IP (key "").
    # Why this matters: run_cloak passes locale+timezone explicitly to
    # cloakbrowser, and maybe_resolve_geoip() early-returns when both are
    # explicit — geoip=True never fires. A random LOCALE_TIMEZONE_PAIRS entry
    # (e.g. America/New_York) behind a VPN exit in another country is a
    # hard signal for recaptcha/Spotify (Intl timezone vs IP geo mismatch).
    from core.geo import get_geo
    g_tz, g_locale = get_geo(proxy or None)
    if g_tz:
        # Timezone geo-matched to the exit IP; language stays English
        # (profile.locale is already en-US — never overwrite with g_locale).
        profile.timezone = g_tz
        print(f"[+] geo-corrected timezone -> {g_tz} (locale {profile.locale})")
    else:
        print("[!] geo lookup failed — keeping random timezone (may mismatch IP)")

    invite = first_invite_code()
    url = args.url or (f"https://discord.com/invite/{invite}" if invite
                       else "https://discord.com/login")

    print("=" * 68)
    print("  CLOAKBROWSER STANDALONE — captcha-grade environment")
    print("=" * 68)
    print(f"  engine        : {engine}")
    print(f"  profile       : {profile.browser_name} {profile.browser_version} / {profile.os_name}")
    print(f"  UA            : {profile.user_agent}")
    print(f"  locale        : {profile.locale}")
    print(f"  timezone      : {profile.timezone}")
    print(f"  screen        : {profile.screen_width}x{profile.screen_height}")
    print(f"  hw            : {profile.cpu_cores} cores / {profile.memory} MB")
    print(f"  proxy         : {proxy or 'Local IP'}")
    print(f"  url           : {url}")
    print(f"  lifetime      : indefinite (until you close the window)")
    print("=" * 68)

    started = time.time()

    # Same kwargs as src/solver/captcha.py:234 (headless=False, humanize, geoip inside factory)
    launcher = BrowserFactory.create(
        engine=engine,
        proxy=proxy,
        locale=profile.locale,
        os_hint=profile.os_name,
        user_agent=profile.user_agent,
        timezone=profile.timezone,
    )

    async with launcher as browser:
        print("[1/5] CloakBrowser launched.")

        from core.fingerprints import accept_language
        context = await browser.new_context(
            # NO locale= on purpose (see src/solver/captcha.py): locale emulation
            # overrides Accept-Language to the bare locale and beats
            # extra_http_headers. The factory's --lang flag covers Intl and
            # navigator.language instead (probed: wire==(B), intl=es-ES).
            timezone_id=profile.timezone,
            user_agent=profile.user_agent,
            java_script_enabled=True,
            bypass_csp=True,
            extra_http_headers={"accept-language": accept_language(profile.locale)},
        )
        print("[2/5] Context created (locale/tz/UA locked to profile).")

        # Match curl_cffi session identity so Discord sees ONE consistent client.
        from solver.stealth import build_init_script
        init_js = build_init_script(user_agent=profile.user_agent,
                                    locale=profile.locale, profile=profile)
        if init_js:
            await context.add_init_script(init_js)
            print("[+] stealth init script injected (UA/ch/locale/tz/hw/screen locked).")

        page = await context.new_page()
        page.on("close", lambda: print(f"[{ts()}] EVENT: page closed", flush=True))
        page.on("crash", lambda: print(f"[{ts()}] EVENT: page crashed", flush=True))
        browser.on("disconnected",
                   lambda: print(f"[{ts()}] EVENT: browser disconnected", flush=True))
        print(f"[{ts()}] [3/5] Page opened, navigating...")

        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=45000)
        except Exception as e:
            print(f"[!] goto: {e}")

        await asyncio.sleep(random.uniform(1.5, 2.5))

        print("[4/5] Fingerprint report:")
        try:
            fp = await page.evaluate(FP_PROBE)
            for k, v in fp.items():
                print(f"        {k:<20}: {v}")
        except Exception as e:
            print(f"        probe failed: {e}")

        print("[5/5] Holding open — close the window (or Ctrl+C) to stop.")
        print("-" * 68)

        await keep_alive(browser, page, started)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n[*] Stopped by user.")
