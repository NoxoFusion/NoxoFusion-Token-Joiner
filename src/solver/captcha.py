import asyncio
import time
import json
import random
import os

from .browser import BrowserFactory
from .templates import TemplateCache
from .ai import AIAssistant


def _resolve_solve_locale(locale):
    """Browser locale = the joiner's profile locale (geo-derived), else en-US.

    A geo-matched profile may be de-DE while the browser claims en-US — the
    exact curl-vs-browser locale mismatch stealth.py exists to prevent.
    """
    return locale or "en-US"


class HCaptchaSolver:
    
    def __init__(self, config: dict = None):
        self.templates = TemplateCache()
        if config is None:
            config = self._load_config()
        self.config = config
        api_keys = config.get("solver", {}).get("ai_api_key", [])
        if not api_keys:
            raise RuntimeError("No AI API Key configured in config.json")
        self.ai = AIAssistant(config)

    def _load_config(self):
        locations = [
            "config.json",
            os.path.join(os.path.dirname(__file__), "..", "config.json"),
            os.path.join(os.path.dirname(__file__), "..", "..", "config.json"),
        ]
        for loc in locations:
            if os.path.exists(loc):
                with open(loc, "r", encoding="utf-8") as f:
                    return json.load(f)
        return {}

    async def find_hcaptcha_frame(self, page, timeout=30):
        """Find the hCaptcha iframe on the page."""
        start = time.time()

        while time.time() - start < timeout:
            if page.is_closed():
                return None

            for iframe in await page.query_selector_all("iframe"):
                try:
                    src = await iframe.get_attribute("src")
                    if not src or "hcaptcha" not in src:
                        continue

                    frame = await iframe.content_frame()
                    if not frame:
                        continue

                    checkbox = await frame.query_selector("div#checkbox")
                    if checkbox:
                        aria = await checkbox.get_attribute("aria-checked")
                        if aria == "false":
                            await checkbox.hover()
                            await asyncio.sleep(0.05)
                            await checkbox.click()

                    try:
                        await frame.wait_for_selector("#menu-info", timeout=5000)
                        return frame
                    except Exception:
                        pass

                except Exception:
                    continue

            await asyncio.sleep(0.05)

        return None

    async def solve_accessibility_hcaptcha(self, frame):
        """Solve the accessibility captcha challenge."""
        start_time = time.time()  # Define at start to ensure always in scope
        
        await frame.wait_for_selector("#menu-info", timeout=10_000)

        await frame.locator("#menu-info").hover()
        await asyncio.sleep(0.05)
        await frame.locator("#menu-info").click()
        await asyncio.sleep(0.1)
        
        try:
            await frame.locator("#text_challenge").click(timeout=1000)
        except Exception:
            pass

        last_question = None

        while True:
            if frame.is_detached():
                return time.time() - start_time

            try:
                question_el = await frame.query_selector('[id^="prompt-text"]')
                if not question_el:
                    await asyncio.sleep(0.2)
                    continue

                question = (await question_el.inner_text()).strip()
                if not question or question == last_question:
                    await asyncio.sleep(0.2)
                    continue

                last_question = question
                answer = await self.ai.answer(question)
                if not answer:
                    await asyncio.sleep(1)
                    answer = await self.ai.answer(question)
                if not answer:
                    await asyncio.sleep(0.2)
                    continue

                input_el = await frame.query_selector("div.challenge-input input")
                if not input_el:
                    continue

                await input_el.fill(answer)
                await asyncio.sleep(0.05)

                submit = await frame.query_selector(".button-submit")
                if submit:
                    await submit.hover()
                    await asyncio.sleep(0.05)
                    await submit.click()

            except Exception:
                break

        return time.time() - start_time

    async def _monitor_token(self, page, context, keep_open: bool = False):
        """
        Monitor for the captcha token.
        
        Args:
            page: Playwright page
            context: Browser context
            keep_open: If True, DON'T close context (needed for browser-based JOIN)
        """
        while True:
            if page.is_closed():
                return None

            try:
                token = await page.evaluate(
                    """() => document.querySelector(
                        "iframe[data-hcaptcha-response]"
                    )?.getAttribute("data-hcaptcha-response")"""
                )

                if token and "_" in token:
                    cookies = await context.cookies()
                    # DON'T close context if we need it for browser-based JOIN
                    if not keep_open:
                        await context.close()
                    return {
                        "status": "success",
                        "uuid": token,
                        "cookies": {c["name"]: c["value"] for c in cookies},
                    }

            except Exception:
                return None

            await asyncio.sleep(0.05)

    def _log_browser(self, token: str, msg: str):
        """Helper to log browser steps with token context."""
        # Tokens from the same batch often start with the same base64 characters (e.g. MTM5Mz)
        # Using the last 6 characters makes them easily distinguishable in logs
        tok_str = token[-6:] if token and len(token) >= 6 else "Unknown"
        print(f"   \033[90m[BROWSER-..{tok_str}]\033[0m {msg}")

    async def solve_async(self, url: str, sitekey: str, rqdata: str, proxy: str = None,
                          locale: str = None, timezone: str = None,
                          token: str = None, invite_code: str = None,
                          make_join_request: bool = False,
                          rqtoken: str = None, session_id: str = None,
                          build_number: int = 0,
                          os_hint: str = None,
                          user_agent: str = None,
                          client_uuid: str = None,
                          client_launch_id: str = None,
                          launch_signature: str = None,
                          client_heartbeat_session_id: str = None,
                          super_properties_b64: str = None,
                          pre_fingerprint: str = None,
                          cookies: dict = None,
                          profile=None,
                          deadline: float = 180.0) -> dict:
        """
        Solve hCaptcha and optionally make the JOIN request from within the browser.

        Args:
            deadline: Max seconds before giving up (default 180).
            os_hint: OS name from the joiner's BrowserProfile (e.g. "Windows")
                     so the browser matches the curl_cffi session's OS.
            user_agent: The exact User-Agent string from the curl_cffi session.
            client_uuid, client_launch_id, launch_signature, client_heartbeat_session_id:
                When set, reuse BrowserProfile session IDs for browser join x-super-properties
                so they match the curl_cffi HeaderBuilder for the same token.
        """
        solve_start = time.time()

        async def _check_deadline():
            if time.time() - solve_start > deadline:
                raise TimeoutError(f"Captcha solver exceeded {deadline}s deadline")

        context = None
        browser = None
        start = time.time()  # Define BEFORE try block to ensure it's always in scope
        
        # MUST match the joiner's BrowserProfile locale (geo-derived after
        # Task 5). A hardcoded en-US made the browser disagree with curl on
        # every non-US profile. If no locale is passed, default to en-US.
        solve_locale = _resolve_solve_locale(locale)
        solve_timezone = timezone or "America/New_York"

        try:
            browser_engine = self.config.get("solver", {}).get("browser_engine", "camoufox")
            proxy_display = proxy.split('@')[-1] if proxy and '@' in proxy else (proxy or "Local IP")
            self._log_browser(token, f"Launching {browser_engine} browser... [Proxy: {proxy_display}]")
            async with BrowserFactory.create(engine=browser_engine, proxy=proxy, locale=solve_locale, os_hint=os_hint, user_agent=user_agent, timezone=solve_timezone) as browser:
                # CRITICAL: Use the SAME locale as the joiner to avoid detection
                self._log_browser(token, "Creating browser context...")
                from core.fingerprints import accept_language
                context = await browser.new_context(
                    # NO locale= here on purpose: Playwright's locale emulation
                    # force-overrides Accept-Language to the bare raw locale
                    # ("es-ES") and beats extra_http_headers (probed). The
                    # factory already set --lang=<locale> (binary flag), which
                    # is what real Chrome uses for Intl/navigator.language —
                    # probe V4: wire==(B), intl=es-ES.
                    timezone_id=solve_timezone,
                    # Bind the HTTP header + navigator.userAgent to the SAME
                    # UA the curl_cffi session sent (Chrome/146.0.0.0).
                    user_agent=user_agent,
                    java_script_enabled=True,
                    bypass_csp=True,
                    # Full Accept-Language story, matching headers.py/utils.py.
                    extra_http_headers={"accept-language": accept_language(solve_locale)},
                )

                # Inject profile-locked JS fingerprint BEFORE any page script runs.
                try:
                    from .stealth import build_init_script
                    script = build_init_script(
                        user_agent=user_agent,
                        locale=solve_locale,
                        profile=profile,
                        super_properties_b64=super_properties_b64,
                    )
                    if script:
                        await context.add_init_script(script)
                except Exception as e:
                    # Silently losing the fingerprint lock = a client that
                    # disagrees with every header we sent. Make it visible.
                    self._log_browser(token, f"[WARN] fingerprint init script failed: {e}")
                
                # Add cookies from curl_cffi session to bridge Phase A -> Phase B
                if cookies:
                    self._log_browser(token, "Injecting curl_cffi cookies into browser...")
                    browser_cookies = []
                    for name, value in cookies.items():
                        browser_cookies.append({
                            "name": name,
                            "value": value,
                            "domain": ".discord.com",
                            "path": "/",
                        })
                    await context.add_cookies(browser_cookies)

                self._log_browser(token, "Opening new page...")
                page = await context.new_page()

                if make_join_request:
                    # Browser-authoritative join: full flow matching real Discord client
                    # Phase 1: Navigate to Discord app and inject token
                    self._log_browser(token, "Navigating to Discord app...")
                    await page.goto("https://discord.com/app", wait_until="domcontentloaded", timeout=30000)
                    await asyncio.sleep(random.uniform(1.5, 2.5))

                    await page.evaluate("""
                        (token) => {
                            const iframe = document.createElement('iframe');
                            document.body.appendChild(iframe);
                            const pd = Object.getOwnPropertyDescriptor(
                                iframe.contentWindow, 'localStorage'
                            );
                            iframe.remove();
                            const storage = pd.get.call(window);
                            storage.setItem('token', JSON.stringify(token));
                        }
                    """, token)
                    await asyncio.sleep(random.uniform(0.5, 1.0))

                    # Phase 2: Browser warmup (matching TDLib/real client)
                    self._log_browser(token, "Browser warmup...")
                    auth_token = token
                    for endpoint in ["/api/v9/experiments", "/api/v9/users/@me", "/api/v9/users/@me/settings"]:
                        try:
                            await page.evaluate(f"""async () => {{
                                const r = await fetch("https://discord.com{endpoint}", {{
                                    headers: {{'authorization': '{auth_token}'}},
                                    credentials: 'include'
                                }});
                                return {{ ok: r.ok, status: r.status }};
                            }}""")
                            await asyncio.sleep(random.uniform(0.15, 0.5))
                        except Exception:
                            pass

                    # Phase 3: Navigate to invite page
                    await _check_deadline()
                    self._log_browser(token, f"Navigating to invite {invite_code}...")
                    await page.goto(f"https://discord.com/invite/{invite_code}", wait_until="domcontentloaded", timeout=30000)
                    await asyncio.sleep(random.uniform(2.0, 3.0))
                else:
                    # curl_cffi mode: use custom captcha template
                    async def route_main(route):
                        await route.fulfill(
                            body=self.templates.render_main(sitekey),
                            content_type="text/html",
                        )

                    async def route_hcaptcha(route):
                        await route.fulfill(
                            body=self.templates.render_hcaptcha(rqdata),
                            content_type="text/html",
                        )

                    async def route_api(route):
                        await route.fulfill(
                            body=self.templates.api_js,
                            content_type="application/javascript",
                        )

                    await page.route(url, route_main)
                    await page.route("**/static/hcaptcha.html", route_hcaptcha)
                    await page.route("**/api.js", route_api)

                    self._log_browser(token, f"Navigating to {url}...")
                    await page.goto(url, wait_until="domcontentloaded", timeout=30000)

                # BROWSER MODE: click Accept Invite, check captcha, solve if needed
                if make_join_request:
                    self._log_browser(token, "Looking for 'Accept Invite' button...")
                    accept_btn = None
                    for sel in [
                        'button:has-text("Accept Invite")',
                        'button:has-text("Accept")',
                        '[class*="accept"]',
                        'button[data-type="accept"]',
                    ]:
                        try:
                            accept_btn = await page.wait_for_selector(sel, timeout=5000)
                            if accept_btn:
                                break
                        except Exception:
                            continue

                    if accept_btn:
                        self._log_browser(token, "Clicking 'Accept Invite'...")
                        await accept_btn.click()
                        await asyncio.sleep(random.uniform(2.0, 3.0))
                    else:
                        self._log_browser(token, "No 'Accept Invite' button found (may already be in server or page changed)")

                    # Check if captcha appeared after clicking
                    frame = await self.find_hcaptcha_frame(page, timeout=10)
                    if frame:
                        self._log_browser(token, "Captcha detected! Solving...")
                        token_task = asyncio.create_task(
                            self._monitor_token(page, context, keep_open=True)
                        )
                        solver_task = asyncio.create_task(self.solve_accessibility_hcaptcha(frame))

                        async def log_progress():
                            for i in range(36):
                                await asyncio.sleep(5)
                                if not token_task.done():
                                    self._log_browser(token, f"Still solving... ({(i+1)*5}s elapsed)")

                        progress_task = asyncio.create_task(log_progress())

                        try:
                            result = await asyncio.wait_for(token_task, timeout=max(1, deadline - (time.time() - solve_start)))
                            if result and result.get("status") == "success":
                                captcha_key = result.get("uuid")
                                self._log_browser(token, f"Captcha solved! Key: {captcha_key[:10]}...")

                                # Inject captcha key and join via page.evaluate (browser-authoritative)
                                self._log_browser(token, "Joining from browser...")
                                join_result = await page.evaluate("""
                                    async (params) => {
                                        const { inviteCode, captchaKey, token, superProperties, locale, timezone, rqtoken, sessionId } = params;
                                        try {
                                            const resp = await fetch(`https://discord.com/api/v9/invites/${inviteCode}`, {
                                                method: 'POST',
                                                headers: {
                                                    'accept': '*/*',
                                                    'authorization': token,
                                                    'content-type': 'application/json',
                                                    'x-captcha-key': captchaKey,
                                                    'x-captcha-rqtoken': rqtoken || '',
                                                    'x-captcha-session-id': sessionId || '',
                                                    'x-debug-options': 'bugReporterEnabled',
                                                    'x-discord-locale': locale,
                                                    'x-discord-timezone': timezone,
                                                    'x-super-properties': superProperties,
                                                    'sec-fetch-dest': 'empty',
                                                    'sec-fetch-mode': 'cors',
                                                    'sec-fetch-site': 'same-origin',
                                                    'origin': 'https://discord.com',
                                                    'referer': 'https://discord.com/',
                                                },
                                                body: JSON.stringify({}),
                                                credentials: 'include'
                                            });
                                            return { ok: resp.ok, status: resp.status, data: await resp.json() };
                                        } catch (e) {
                                            return { ok: false, status: 0, error: e.message };
                                        }
                                    }
                                """, {
                                    "inviteCode": invite_code,
                                    "captchaKey": captcha_key,
                                    "token": token,
                                    "superProperties": super_properties_b64 or "",
                                    "locale": solve_locale,
                                    "timezone": solve_timezone,
                                    "rqtoken": rqtoken or "",
                                    "sessionId": session_id or "",
                                })

                                try:
                                    final_cookies = await context.cookies()
                                    await context.close()
                                except Exception:
                                    final_cookies = []

                                if join_result.get("ok"):
                                    return {
                                        "status": "success",
                                        "uuid": captcha_key,
                                        "join_result": join_result.get("data"),
                                        "joined_from_browser": True,
                                        "cookies": {c["name"]: c["value"] for c in final_cookies} if final_cookies else {},
                                    }
                                else:
                                    return {
                                        "status": "success",
                                        "uuid": captcha_key,
                                        "join_error": join_result,
                                        "joined_from_browser": False,
                                        "cookies": {c["name"]: c["value"] for c in final_cookies} if final_cookies else {},
                                    }
                            else:
                                return result or {"status": "error", "message": "Captcha solve failed"}
                        finally:
                            if not progress_task.done():
                                progress_task.cancel()
                            if not solver_task.done():
                                solver_task.cancel()
                            if not token_task.done():
                                token_task.cancel()
                    else:
                        # No captcha — check if already joined
                        self._log_browser(token, "No captcha detected. Checking join result...")
                        current_url = page.url
                        self._log_browser(token, f"Current URL: {current_url}")

                        try:
                            final_cookies = await context.cookies()
                            await context.close()
                        except Exception:
                            final_cookies = []

                        # Check for success indicators
                        if "/invite/" not in current_url or current_url.endswith(f"/invite/{invite_code}"):
                            # Might have redirected to guild or stayed on invite — check cookies
                            cookie_dict = {c["name"]: c["value"] for c in final_cookies} if final_cookies else {}
                            return {
                                "status": "success",
                                "uuid": "",
                                "join_result": {"note": "No captcha, checked URL after click"},
                                "joined_from_browser": True,
                                "cookies": cookie_dict,
                            }
                        else:
                            return {
                                "status": "success",
                                "uuid": "",
                                "join_result": {"note": f"Redirected to {current_url}"},
                                "joined_from_browser": True,
                                "cookies": {c["name"]: c["value"] for c in final_cookies} if final_cookies else {},
                            }

                # CURL_CFFI MODE: use custom captcha template, return key only
                try:
                    self._log_browser(token, "Waiting for iframe to attach...")
                    await page.wait_for_selector("iframe", state="attached", timeout=30000)
                except Exception as e:
                    self._log_browser(token, f"Error: iframe did not attach in time. {str(e)}")
                    raise

                token_task = asyncio.create_task(
                    self._monitor_token(page, context, keep_open=False)
                )

                self._log_browser(token, "Searching for hCaptcha frame...")
                frame = await self.find_hcaptcha_frame(page, timeout=45)
                if not frame:
                    self._log_browser(token, "Error: hCaptcha frame not found after wait.")
                    raise RuntimeError("hCaptcha frame not found after wait")

                self._log_browser(token, "Starting accessibility solver task...")
                solver_task = asyncio.create_task(self.solve_accessibility_hcaptcha(frame))

                async def log_progress():
                    for i in range(36):
                        await asyncio.sleep(5)
                        if not token_task.done():
                            self._log_browser(token, f"Still solving... ({(i+1)*5}s elapsed)")

                progress_task = asyncio.create_task(log_progress())

                try:
                    self._log_browser(token, "Waiting for captcha token...")
                    result = await asyncio.wait_for(token_task, timeout=180)
                    if result and result.get("status") == "success":
                        captcha_key = result.get("uuid")
                        self._log_browser(token, f"Captcha solved! Token: {captcha_key[:10]}...")

                        try:
                            final_cookies = await context.cookies()
                            await context.close()
                        except Exception:
                            final_cookies = []
                        return {
                            "status": "success",
                            "uuid": captcha_key,
                            "rqtoken": rqtoken,
                            "session_id": session_id,
                            "joined_from_browser": False,
                            "cookies": {c["name"]: c["value"] for c in final_cookies} if final_cookies else {},
                        }

                    return result
                finally:
                    if not progress_task.done():
                        progress_task.cancel()
                        try:
                            await progress_task
                        except asyncio.CancelledError:
                            pass
                    if not solver_task.done():
                        solver_task.cancel()
                        try:
                            await solver_task
                        except asyncio.CancelledError:
                            pass
                    if not token_task.done():
                        token_task.cancel()

        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            self._log_browser(token, "Error: Captcha solving timed out after 180s")
            return {"status": "error", "message": "Timeout - captcha not solved in 180s"}
        except Exception as e:
            self._log_browser(token, f"Error: {str(e)}")
            return {"status": "error", "message": str(e)}
