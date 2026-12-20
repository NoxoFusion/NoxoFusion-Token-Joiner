import asyncio
import random
import time
import json
from typing import Dict, Any, Union, Tuple

import httpx

from .proxy_utils import to_httpx_proxy
from ui.color import NexusColor

class NoxoFusionBypasser:
    """Class that handles all post-join bypass actions: Nickname, Onboarding, Rules, Restorecord."""
    
    def __init__(self, session, token: str, guild_id: int, header_builder, profile, logger, fingerprint: str = ""):
        """
        Args:
            session: The curl_cffi AsyncSession used for joining.
            token: Discord token
            guild_id: Guild ID joined
            header_builder: Used to generate fresh accurate headers matching the fingerprint
            profile: BrowserProfile instance of this token
            logger: Custom gradient logger
            fingerprint: x-fingerprint value of this token (real client always sends one)
        """
        self.session = session
        self.token = token
        self.guild_id = guild_id
        self.header_builder = header_builder
        self.profile = profile
        self.log = logger
        self.fingerprint = fingerprint or ""

    async def _get_headers(self, context=None, referrer=None) -> Dict[str, str]:
        fp = self.fingerprint
        headers = await self.header_builder.build(fp=fp, context=context, referrer=referrer)
        headers["authorization"] = self.token
        return headers

    def _safe_json(self, response) -> Dict[str, Any]:
        try:
            return response.json()
        except Exception:
            return {}

    # ==================== DETECTION ====================
    async def detect_rules(self) -> bool:
        """Check if the guild has member verification rules."""
        try:
            headers = await self._get_headers(referrer="https://discord.com/channels/@me")
            response = await self.session.get(
                f"https://discord.com/api/v9/guilds/{self.guild_id}/member-verification?with_guild=false&invite_code=",
                headers=headers,
                timeout=15
            )
            return response.status_code == 200
        except Exception:
            return False

    async def detect_onboarding(self) -> bool:
        """Check if the guild has onboarding enabled."""
        try:
            headers = await self._get_headers(referrer=f"https://discord.com/channels/{self.guild_id}/@home")
            response = await self.session.get(
                f"https://discord.com/api/v9/guilds/{self.guild_id}/onboarding",
                headers=headers,
                timeout=15
            )
            if response.status_code == 200:
                data = self._safe_json(response)
                return data.get("enabled", False)
            return False
        except Exception:
            return False

    async def detect_restorecord(self) -> str | None:
        """Check if guild uses RestoreCord and return client_id if found."""
        try:
            proxy = (getattr(self.session, "proxies", None) or {}).get("https")
            async with httpx.AsyncClient(follow_redirects=True, timeout=10, proxy=to_httpx_proxy(proxy)) as client:
                response = await client.get(f"https://restorecord.com/verify/{self.guild_id}")
                if response.status_code in [200, 307]:
                    from bs4 import BeautifulSoup
                    soup = BeautifulSoup(response.text, "html.parser")
                    verify_link = soup.find("a", href=True, text="Verify")
                    if verify_link:
                        href = verify_link["href"]
                        if "client_id=" in href:
                            return href.split("client_id=")[1].split("&")[0]
        except Exception:
            pass
        return None

    # ==================== NICKNAME ====================
    async def change_nickname(self, nick: str) -> bool:
        """Change nickname in the guild gracefully."""
        if "{random}" in nick:
            nick = nick.replace("{random}", str(random.randint(1111, 9999)))
            
        try:
            # Human delay
            await asyncio.sleep(random.uniform(1.2, 3.5))
            
            headers = await self._get_headers(
                context={"location": "Guild Member Profile"}, 
                referrer=f"https://discord.com/channels/{self.guild_id}"
            )
            
            response = await self.session.patch(
                f"https://discord.com/api/v9/guilds/{self.guild_id}/members/@me",
                json={"nick": nick},
                headers=headers,
                timeout=15
            )
            
            if response.status_code == 200:
                self.log(f"Nickname changed to {nick}", level="success")
                return True
            elif response.status_code == 429:
                self.log("Rate-limited changing nickname", level="warning")
            else:
                self.log(f"Failed to change nickname: {response.status_code}", level="error")
                
        except Exception as e:
            self.log(f"Nickname change error: {e}", level="error")
            
        return False

    # ==================== ONBOARDING ====================
    async def bypass_onboarding(self) -> bool:
        """Fetches and bypasses server onboarding."""
        try:
            await asyncio.sleep(random.uniform(0.5, 2.0))
            
            headers = await self._get_headers(referrer=f"https://discord.com/channels/{self.guild_id}/@home")
            response = await self.session.get(
                f"https://discord.com/api/v9/guilds/{self.guild_id}/onboarding",
                headers=headers,
                timeout=15
            )
            
            if response.status_code != 200:
                return False
                
            onboarding_data = self._safe_json(response)
            if not onboarding_data:
                return False

            prompts = onboarding_data.get("prompts", [])
            responses = []
            prompts_seen = {}
            responses_seen = {}
            current_time = int(time.time() * 1000)

            for prompt in prompts:
                prompt_id = prompt.get("id")
                prompts_seen[prompt_id] = current_time

                options = prompt.get("options", [])
                for option in options:
                    option_id = option.get("id")
                    responses_seen[option_id] = current_time

                if prompt.get("single_select"):
                    if prompt.get("required", False) or random.choice([True, False]):
                        selected_option = random.choice(options) if options else None
                        if selected_option:
                            responses.append(selected_option["id"])
                else:
                    if not prompt.get("required", False):
                        selected_options = random.sample(options, k=random.randint(0, len(options)))
                        for option in selected_options:
                            responses.append(option["id"])
                    else:
                        for option in options:
                            responses.append(option["id"])

            if not responses:
                return True # Nothing to bypass

            # Submit responses
            await asyncio.sleep(random.uniform(1.5, 4.0)) # Simulate human reading and selecting
            
            submit_resp = await self.session.post(
                f"https://discord.com/api/v9/guilds/{self.guild_id}/onboarding-responses",
                json={
                    "onboarding_responses": responses,
                    "onboarding_prompts_seen": prompts_seen,
                    "onboarding_responses_seen": responses_seen,
                },
                headers=headers,
                timeout=15
            )

            if submit_resp.status_code == 200:
                self.log("Onboarding bypassed", level="success")
                return True
            else:
                self.log(f"Failed to bypass onboarding: {submit_resp.status_code}", level="error")

        except Exception as e:
            self.log(f"Onboarding error: {e}", level="error")
            
        return False

    # ==================== RULES ====================
    async def bypass_rules(self) -> bool:
        """Agrees to the guild rules automatically."""
        try:
            await asyncio.sleep(random.uniform(1.0, 2.5))
            
            headers = await self._get_headers(referrer="https://discord.com/channels/@me")
            
            response = await self.session.get(
                f"https://discord.com/api/v9/guilds/{self.guild_id}/member-verification?with_guild=false&invite_code=",
                headers=headers,
                timeout=15
            )
            
            if response.status_code != 200:
                return False
                
            data = self._safe_json(response)
            version = data.get("version")
            form_fields = data.get("form_fields")

            if not version or not form_fields:
                return False

            # Agree to rules
            await asyncio.sleep(random.uniform(2.0, 4.0)) # Simulate human reading rules
            
            submit_resp = await self.session.put(
                f"https://discord.com/api/v9/guilds/{self.guild_id}/requests/@me",
                headers=headers,
                json={
                    "version": version,
                    "form_fields": form_fields,
                },
                timeout=15
            )
            
            if submit_resp.status_code == 201:
                self.log("Agreed to Rules", level="success")
                return True
            else:
                self.log(f"Failed to agree to rules: {submit_resp.status_code}", level="error")
                
        except Exception as e:
            self.log(f"Rules error: {e}", level="error")
            
        return False

    # ==================== RESTORECORD ====================
    async def bypass_restorecord(self, client_id: int) -> bool:
        """Bypass the RestoreCord verification bot via OAuth autorization logic."""
        if not client_id:
            return False
            
        try:
            self.log(f"Attempting RestoreCord bypass for Client ID: {client_id}", level="info")
            await asyncio.sleep(random.uniform(0.5, 2.0))
            
            headers = await self._get_headers(referrer="https://discord.com/channels/@me")
            
            response = await self.session.post(
                "https://discord.com/api/v9/oauth2/authorize",
                params={
                    "client_id": str(client_id),
                    "response_type": "code",
                    "redirect_uri": "https://restorecord.com/api/callback",
                    "scope": "identify guilds.join",
                    "state": str(self.guild_id),
                },
                json={"permissions": "0", "authorize": True},
                headers=headers,
                timeout=15
            )
            
            data = self._safe_json(response)
            if "location" not in data:
                self.log("Restorecord failed: No OAuth redirect location found", level="error")
                return False

            redirect_url = data["location"]
            
            # Follow redirect logic
            captcha_encounters = 0
            for attempt in range(5):
                await asyncio.sleep(random.uniform(0.5, 1.5))
                attempt_response = await self.session.get(
                    redirect_url,
                    allow_redirects=True,
                    timeout=15
                )

                if attempt_response.status_code in [200, 307]:
                    self.log("Restorecord Bypassed", level="success")
                    return True
                
                if attempt_response.status_code == 403 and "complete the captcha" in attempt_response.text:
                    captcha_encounters += 1
                    continue
                    
                self.log(f"Restorecord unexpected status: {attempt_response.status_code}", level="warning")
                return False

            if captcha_encounters == 5:
                self.log("Restorecord blocked by Cloudflare Captcha", level="error")
                
        except Exception as e:
            self.log(f"Restorecord error: {e}", level="error")
            
        return False
