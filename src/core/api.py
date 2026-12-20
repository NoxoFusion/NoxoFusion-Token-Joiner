"""
Discord API Client Simulation

Simulates real Discord client behavior to evade detection.
Includes session warming, proper request ordering, and analytics simulation.
"""

import asyncio
import time
import random
import math
import uuid
from typing import Dict, Any

from .fingerprints import BrowserProfile, Client_UUID, accept_language, human_delay


# ==================== API ENDPOINTS ====================
# Discord API v9 endpoints used by the web client

class DiscordEndpoints:
    """Discord API endpoint definitions."""
    
    BASE = "https://discord.com/api/v9"
    
    # Auth & User
    USERS_ME = f"{BASE}/users/@me"
    USERS_ME_SETTINGS = f"{BASE}/users/@me/settings"
    USERS_ME_CHANNELS = f"{BASE}/channels/@me"
    USERS_ME_AFFINITIES_GUILDS = f"{BASE}/users/@me/affinities/guilds"
    USERS_ME_AFFINITIES_USERS = f"{BASE}/users/@me/affinities/users"
    USERS_ME_LIBRARY = f"{BASE}/users/@me/library"
    USERS_ME_BILLING_COUNTRY = f"{BASE}/users/@me/billing/country-code"
    
    # Gateway
    GATEWAY = f"{BASE}/gateway"
    
    # Experiments & Features
    EXPERIMENTS = f"{BASE}/experiments"
    
    # Invites
    INVITES = f"{BASE}/invites"  # + /{code}
    
    # Science/Analytics
    SCIENCE = f"{BASE}/science"
    
    # Guilds
    GUILDS = f"{BASE}/guilds"  # + /{id}
    GUILD_CHANNELS = f"{BASE}/guilds/{{guild_id}}/channels"
    CHANNEL_MESSAGES = f"{BASE}/channels/{{channel_id}}/messages"
    
    @classmethod
    def invite(cls, code: str, with_counts: bool = True, with_expiration: bool = True) -> str:
        """Build invite endpoint URL."""
        params = []
        if with_counts:
            params.append("with_counts=true")
        if with_expiration:
            params.append("with_expiration=true")
        
        url = f"{cls.INVITES}/{code}"
        if params:
            url += "?" + "&".join(params)
        return url
    
    @classmethod
    def guild(cls, guild_id: str) -> str:
        """Build guild endpoint URL."""
        return f"{cls.GUILDS}/{guild_id}"


# ==================== SCIENCE/ANALYTICS ====================
# Discord tracks various analytics events — must match TDLib format

class SciencePayload:
    """
    Discord science telemetry — sends analytics events to /api/v9/science.
    Matches TelementryDiscordLib format exactly.
    
    Events simulate a real Discord client loading:
    1. libdiscore_loaded     — client library loaded
    2. session_start_client  — session started
    3. app_ui_viewed         — UI rendered (friends list)
    4. ready_payload_received — WebSocket READY received
    5. dm_list_viewed        — DM list displayed
    """
    
    def __init__(self, session, token: str, profile: BrowserProfile,
                 user_id: str = "0", locale: str = "en",
                 header_builder=None, fp: str = None, token_source=None):
        self.session = session
        self.token = token
        self.profile = profile
        self.user_id = str(user_id)
        self.locale = locale
        self.header_builder = header_builder
        self.analytics_token = None  # resolved from token_source (WS identity)
        # Lazy resolver: the DiscordSession wrapper (which holds the gateway
        # identity / analytics_token) may be attached AFTER this tracker is
        # constructed, so we ask for it on every submit instead of once.
        self.token_source = token_source
        self.fp = fp or ""
        self.client_heartbeat_session_id = profile.heartbeat_session_id
        self.launch_signature = profile.launch_signature
        self.uuid_gen = profile.client_uuid_gen or Client_UUID(user_id)
        self.event_sequence_number = 5
        self.events = {'token': None, 'events': []}
    
    def reset(self):
        """Reset and create 5 events simulating client load (from TDLib)."""
        self.event_sequence_number = 5
        self.events['events'] = [
            {
                "type": "libdiscore_loaded",
                "properties": {
                    "client_track_timestamp": int(time.time() * 1000),
                    "client_heartbeat_session_id": self.client_heartbeat_session_id,
                    "event_sequence_number": 1,
                    "success": True,
                    "experimental_features": [],
                    "client_performance_memory": 0,
                    "accessibility_features": 256,
                    "rendered_locale": self.locale,
                    "uptime_app": 0,
                    "launch_signature": self.launch_signature,
                }
            },
            {
                "type": "session_start_client",
                "properties": {
                    "client_track_timestamp": int(time.time() * 1000),
                    "client_heartbeat_session_id": self.client_heartbeat_session_id,
                    "event_sequence_number": 2,
                    "client_performance_memory": 0,
                    "accessibility_features": 256,
                    "rendered_locale": self.locale,
                    "uptime_app": 1,
                    "launch_signature": self.launch_signature,
                    "client_rtc_state": "DISCONNECTED",
                    "client_app_state": "unfocused",
                    "client_viewport_width": 1280,
                    "client_viewport_height": 720,
                }
            },
            {
                "type": "app_ui_viewed",
                "properties": {
                    "client_track_timestamp": int(time.time() * 1000),
                    "client_heartbeat_session_id": self.client_heartbeat_session_id,
                    "event_sequence_number": 3,
                    "total_compressed_byte_size": 11149616,
                    "total_uncompressed_byte_size": 53463101,
                    "total_transfer_byte_size": 0,
                    "js_compressed_byte_size": 7349364,
                    "js_uncompressed_byte_size": 36652103,
                    "js_transfer_byte_size": 0,
                    "css_compressed_byte_size": 667380,
                    "css_uncompressed_byte_size": 4550726,
                    "css_transfer_byte_size": 0,
                    "load_id": str(uuid.uuid4()),
                    "screen_name": "friends",
                    "duration_ms_since_app_opened": 2833,
                    "app_hardware_acceleration_enabled": True,
                    "client_performance_memory": 0,
                    "accessibility_features": 256,
                    "rendered_locale": self.locale,
                    "uptime_app": 1,
                    "launch_signature": self.launch_signature,
                    "client_rtc_state": "DISCONNECTED",
                    "client_app_state": "unfocused",
                    "client_viewport_width": 1280,
                    "client_viewport_height": 720,
                }
            },
            {
                "type": "ready_payload_received",
                "properties": {
                    "client_track_timestamp": int(time.time() * 1000),
                    "client_heartbeat_session_id": self.client_heartbeat_session_id,
                    "event_sequence_number": 4,
                    "compressed_byte_size": 13378,
                    "uncompressed_byte_size": 53363,
                    "compression_algorithm": "zlib-stream",
                    "packing_algorithm": "json",
                    "unpack_duration_ms": 1,
                    "identify_total_server_duration_ms": 336,
                    "identify_api_duration_ms": 260,
                    "identify_guilds_duration_ms": 0,
                    "num_guilds": 1,
                    "num_guild_channels": 4,
                    "num_guild_category_channels": 2,
                    "presences_size": 2,
                    "users_size": 296,
                    "read_states_size": 334,
                    "private_channels_size": 2,
                    "user_settings_size": 170,
                    "experiments_size": 29303,
                    "user_guild_settings_size": 15418,
                    "relationships_size": 2,
                    "remaining_data_size": 4727,
                    "guild_channels_size": 782,
                    "guild_members_size": 244,
                    "guild_presences_size": 2,
                    "guild_roles_size": 284,
                    "guild_emojis_size": 4,
                    "guild_threads_size": 4,
                    "guild_stickers_size": 329,
                    "guild_events_size": 4,
                    "guild_features_size": 16,
                    "guild_remaining_data_size": 3528,
                    "size_metrics_duration_ms": 0,
                    "duration_ms_since_identify_start": int("-" + str(int(time.time() * 1000))),
                    "duration_ms_since_connection_start": int("-" + str(int(time.time() * 1000))),
                    "duration_ms_since_emit_start": int(time.time() * 1000),
                    "is_reconnect": False,
                    "is_fast_connect": False,
                    "did_force_clear_guild_hashes": False,
                    "identify_uncompressed_byte_size": 985,
                    "identify_compressed_byte_size": 606,
                    "had_cache_at_startup": False,
                    "used_cache_at_startup": False,
                    "client_performance_memory": 0,
                    "accessibility_features": 256,
                    "rendered_locale": self.locale,
                    "uptime_app": 2,
                    "launch_signature": self.launch_signature,
                    "client_rtc_state": "DISCONNECTED",
                    "client_app_state": "unfocused",
                    "client_viewport_width": 1280,
                    "client_viewport_height": 720,
                    "client_uuid": self.uuid_gen.calculate(event_sequence_number=4),
                }
            },
            {
                "type": "dm_list_viewed",
                "properties": {
                    "accessibility_features": 524544,
                    "accessibility_support_enabled": False,
                    "client_performance_memory": 0,
                    "client_track_timestamp": int(time.time() * 1000),
                    "client_uuid": self.uuid_gen.calculate(event_sequence_number=5),
                    "num_users_visible": 0,
                    "num_users_visible_with_mobile_indicator": 0,
                    "rendered_locale": self.locale,
                }
            }
        ]
    
    def add(self, event_type: str, external_properties: dict = None):
        """Add a custom science event with auto-generated base properties."""
        U = time.perf_counter()
        self.event_sequence_number += 1
        properties = {
            'client_track_timestamp': int(time.time() * 1000),
            'client_heartbeat_session_id': self.client_heartbeat_session_id,
            'event_sequence_number': self.event_sequence_number,
            'success': True,
            'experimental_features': [],
            'client_performance_memory': 0,
            'accessibility_features': 256,
            'rendered_locale': self.locale,
            'uptime_app': int(math.floor((time.perf_counter() - U) * 1000)),
            'client_uuid': self.uuid_gen.calculate(event_sequence_number=self.event_sequence_number),
            'launch_signature': self.launch_signature,
        }
        if external_properties:
            properties.update(external_properties)
        
        self.events['events'].append({
            'type': event_type,
            'properties': properties,
        })
    
    async def submit(self):
        """POST accumulated events to /api/v9/science."""
        if not self.events['events']:
            return

        # Resolve analytics_token from the gateway identity (lazy: the
        # wrapper may be attached after this tracker was constructed).
        if self.token_source:
            try:
                resolved = self.token_source()
                if resolved:
                    self.analytics_token = resolved
            except Exception:
                pass

        if not (self.analytics_token and self.analytics_token != 'default_token'):
            # Keep the events — a real client ships them once READY lands.
            return

        self.events['token'] = self.analytics_token
        timestamp = int(time.time() * 1000)

        for event in self.events['events']:
            event['properties']['client_send_timestamp'] = timestamp

        try:
            await self.session.post(
                "https://discord.com/api/v9/science",
                json=self.events,
                headers=await self._build_headers(),
                timeout=10
            )
        except Exception:
            pass

        self.events['events'] = []

    async def _build_headers(self) -> dict:
        """Headers matching the curl_cffi session for this token.

        Without this, /science is the only Discord endpoint called with the
        library defaults — no x-super-properties, no sec-ch-ua, a different UA.
        That alone isolates the request for review.
        """
        p = self.profile
        headers = {
            "accept": "*/*",
            "accept-encoding": "gzip, deflate, br, zstd",
            "accept-language": accept_language(p.locale),
            "content-type": "application/json",
            "origin": "https://discord.com",
            "referer": "https://discord.com/",
            "user-agent": p.user_agent,
            "x-debug-options": "bugReporterEnabled",
            "x-discord-locale": p.locale,
            "x-discord-timezone": p.timezone,
            # Same fetch-mode headers every other request from this session
            # carries (headers.build) — a /science POST without them is the
            # lone outlier the docstring warns about.
            "sec-fetch-dest": "empty",
            "sec-fetch-mode": "cors",
            "sec-fetch-site": "same-origin",
            "priority": "u=1, i",
        }
        if self.fp:
            headers["x-fingerprint"] = self.fp
        if p.sec_ch_ua:
            headers["sec-ch-ua"] = p.sec_ch_ua
            headers["sec-ch-ua-mobile"] = p.sec_ch_ua_mobile
            headers["sec-ch-ua-platform"] = p.sec_ch_ua_platform
        if self.header_builder is not None:
            try:
                # referrer MUST match every other request: "" here produced a
                # second, different super-properties blob for the same session.
                headers["x-super-properties"] = await self.header_builder._super_properties(referrer="https://discord.com/")
            except Exception:
                pass
        if self.token:
            headers["authorization"] = self.token
        return headers


# ==================== SESSION WARMING ====================
# Real Discord clients make multiple API calls on startup

class SessionWarmer:
    """
    Warms up a Discord session by making realistic API calls.
    
    Real Discord clients make several API calls when loading:
    1. GET /experiments - Get A/B test flags
    2. GET /users/@me - Get user info
    3. GET /users/@me/settings - Get settings
    4. GET /channels/@me - Get DM channels
    
    Making these calls makes the session look more legitimate.
    """
    
    # Endpoints to call during warmup (in order)
    WARMUP_SEQUENCE = [
        ("experiments", DiscordEndpoints.EXPERIMENTS, "GET"),
        ("user", DiscordEndpoints.USERS_ME, "GET"),
        ("settings", DiscordEndpoints.USERS_ME_SETTINGS, "GET"),
        ("channels", DiscordEndpoints.USERS_ME_CHANNELS, "GET"),
    ]
    
    # Optional endpoints (50% chance to call)
    OPTIONAL_ENDPOINTS = [
        ("affinities_guilds", DiscordEndpoints.USERS_ME_AFFINITIES_GUILDS, "GET"),
        ("billing", DiscordEndpoints.USERS_ME_BILLING_COUNTRY, "GET"),
    ]
    
    def __init__(self, session, header_builder, token: str, fingerprint: str, logger=None):
        self.session = session
        self.header_builder = header_builder
        self.token = token
        self.fingerprint = fingerprint
        self._log = logger
        self._warmed = False
        self._user_data = None
    
    async def _build_headers(self, referrer: str = "https://discord.com/channels/@me") -> Dict[str, str]:
        """Build headers for API requests."""
        headers = await self.header_builder.build(
            fp=self.fingerprint,
            referrer=referrer
        )
        headers["authorization"] = self.token
        return headers
    
    async def warm(self, full: bool = False) -> Dict[str, Any]:
        """
        Warm up the session with realistic API calls.
        
        Args:
            full: If True, make all optional calls too
            
        Returns:
            Dict with results of each call
        """
        if self._warmed:
            return {"status": "already_warmed", "user": self._user_data}
        
        results = {}
        headers = await self._build_headers()
        
        # Make warmup calls in sequence with human-like delays
        for name, endpoint, method in self.WARMUP_SEQUENCE:
            try:
                # Human-like delay between requests
                if results:  # Skip delay for first request
                    await asyncio.sleep(human_delay(100, 400))
                
                if method == "GET":
                    resp = await self.session.get(endpoint, headers=headers, timeout=15)
                else:
                    resp = await self.session.post(endpoint, headers=headers, json={}, timeout=15)
                
                if resp.status_code < 400:
                    data = resp.json() if resp.text else {}
                    results[name] = {"status": "ok", "data": data}
                    
                    # Store user data for later use
                    if name == "user":
                        self._user_data = data
                else:
                    results[name] = {"status": "error", "code": resp.status_code}
                    
            except Exception as e:
                results[name] = {"status": "error", "message": str(e)}
        
        # Optionally make additional calls
        if full:
            for name, endpoint, method in self.OPTIONAL_ENDPOINTS:
                if random.random() < 0.5:  # 50% chance
                    try:
                        await asyncio.sleep(human_delay(50, 200))
                        resp = await self.session.get(endpoint, headers=headers, timeout=10)
                        results[name] = {"status": "ok" if resp.status_code < 400 else "error"}
                    except Exception:
                        pass
        
        # 70% chance to browse a guild (read messages from existing servers)
        if random.random() < 0.7:
            await asyncio.sleep(human_delay(500, 1500))
            await self.browse_guild()
        
        self._warmed = True
        return results
    
    async def warm_extended(self, duration: int = 90) -> Dict[str, Any]:
        """
        Extended warmup: makes random API calls for `duration` seconds.
        Simulates natural user browsing behavior before join.

        Args:
            duration: How long to warm (seconds)

        Returns:
            Dict with call count and duration
        """
        from ui.log import Log

        start = time.time()
        call_count = 0
        last_log = start

        Log.warmup_extended_start(int(duration))

        # Random endpoints to call during warmup (simulates browsing)
        browsing_endpoints = [
            ("experiments", DiscordEndpoints.EXPERIMENTS),
            ("user", DiscordEndpoints.USERS_ME),
            ("settings", DiscordEndpoints.USERS_ME_SETTINGS),
            ("channels", DiscordEndpoints.USERS_ME_CHANNELS),
            ("relationships", f"{DiscordEndpoints.BASE}/users/@me/relationships"),
            ("guilds", f"{DiscordEndpoints.BASE}/users/@me/guilds"),
            ("billing", DiscordEndpoints.USERS_ME_BILLING_COUNTRY),
            ("affinities", DiscordEndpoints.USERS_ME_AFFINITIES_GUILDS),
        ]

        while time.time() - start < duration:
            try:
                # 25% chance to browse a guild (read messages)
                if random.random() < 0.25:
                    await self.browse_guild()
                    call_count += 1
                else:
                    name, endpoint = random.choice(browsing_endpoints)
                    headers = await self._build_headers()
                    resp = await self.session.get(endpoint, headers=headers, timeout=15)
                    call_count += 1
            except Exception as e:
                err_short = str(e)[:60]
                if "timeout" in err_short.lower():
                    Log.warmup_extended_error(f"timeout: {err_short}")
                # Silently skip other errors

            # Human-like delay between calls (2-8 seconds)
            await asyncio.sleep(random.uniform(2, 8))

            # Progress log every 10s (so user knows it's working)
            now = time.time()
            if now - last_log >= 10:
                elapsed = int(now - start)
                remaining = max(0, int(duration - elapsed))
                Log.warmup_extended_progress(elapsed, int(duration), call_count)
                last_log = now

        elapsed = time.time() - start
        Log.warmup_extended_done(call_count, elapsed)
        return {"extended_warmup": "ok", "calls": call_count, "duration": f"{elapsed:.1f}s"}

    async def browse_guild(self) -> bool:
        """
        Simulate browsing an existing guild:
        1. GET /users/@me/guilds -> list guilds
        2. Pick random guild
        3. GET /guilds/{id}/channels -> list channels
        4. Pick random text channel
        5. GET /channels/{id}/messages?limit=10 -> read messages
        """
        try:
            headers = await self._build_headers()

            # Get user's guilds
            resp = await self.session.get(
                f"{DiscordEndpoints.BASE}/users/@me/guilds",
                headers=headers, timeout=15
            )
            if resp.status_code >= 400:
                return False

            guilds = resp.json()
            if not guilds:
                return False

            # Pick random guild
            guild = random.choice(guilds)
            guild_id = guild.get("id")
            guild_name = guild.get("name", "Unknown")

            await asyncio.sleep(human_delay(200, 600))

            # Get guild channels
            resp = await self.session.get(
                DiscordEndpoints.GUILD_CHANNELS.format(guild_id=guild_id),
                headers=headers, timeout=15
            )
            if resp.status_code >= 400:
                return False

            channels = resp.json()
            # Filter text channels (type 0) and voice channels (type 2) that have messages
            text_channels = [c for c in channels if c.get("type") == 0]
            if not text_channels:
                return False

            # Pick random text channel
            channel = random.choice(text_channels)
            channel_id = channel.get("id")
            channel_name = channel.get("name", "general")

            await asyncio.sleep(human_delay(300, 800))

            # Read messages from channel
            resp = await self.session.get(
                DiscordEndpoints.CHANNEL_MESSAGES.format(channel_id=channel_id),
                headers=headers,
                params={"limit": "10"},
                timeout=15
            )
            if resp.status_code < 400:
                messages = resp.json()
                if self._log:
                    self._log(f"Browsed #{channel_name} in {guild_name} ({len(messages)} msgs)", level="step")
                return True

            return False

        except Exception:
            return False
