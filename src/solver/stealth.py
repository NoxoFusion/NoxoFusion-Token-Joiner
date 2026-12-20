"""solver/stealth.py: Page-init JS that locks the browser to the join profile.

Why this exists
---------------
cloakbrowser already spoofs a lot (webdriver, WebGL renderer, plugins, voices),
but it reports *its own* values: hardwareConcurrency=8, deviceMemory=8, screen
= the real display. The joiner's BrowserProfile meanwhile claims whatever
HARDWARE_PROFILES picked (e.g. 2 cores / 1366x768) and that same profile feeds
x-super-properties and the science events. Discord can therefore see a client
that says "16 cores" in one header and "8 cores" in navigator.

Everything here runs via Page.add_init_script, i.e. before any page script —
so Discord/hCaptcha read the locked values.

Deliberately NOT touched:
  * window.innerWidth/innerHeight / viewport emulation. cloakbrowser warns that
    emulating a viewport in headed mode produces innerWidth > outerWidth, which
    is an instant tell. Screen (the `screen` object) is safe: it does not affect
    layout or the inner/outer ratio.
  * WebGL vendor/renderer — cloakbrowser already reports a real NVIDIA driver;
    overriding it with a naive string is more detectable than leaving it.
  * Canvas / audio noise — hashed-noise spoofs are a fingerprint in themselves
    and risk breaking the hCaptcha iframe.
"""

from __future__ import annotations

from typing import Optional

# navigator.deviceMemory only accepts these values.
_DEVICE_MEMORY_LADDER = (0.25, 0.5, 1, 2, 4, 8)


def _device_memory_gb(memory_mb: Optional[int]) -> float:
    """Map a profile's MB figure onto Chrome's deviceMemory ladder (max 8)."""
    if not memory_mb or memory_mb <= 0:
        return 8
    gb = memory_mb / 1024.0
    best = 8
    for rung in _DEVICE_MEMORY_LADDER:
        if gb >= rung:
            best = rung
    return best


def _ua_full_version(user_agent: str) -> str:
    """Real Chrome build for the UA major, e.g. "146.0.7680.177".

    Chrome's UA is frozen to "Chrome/146.0.0.0"-style, so the actual build
    lives in the binary (cloakbrowser.CHROMIUM_VERSION). reCAPTCHA reads
    uaFullVersion/fullVersionList and compares them against the UA major —
    emitting "146" or "146.0.0.0" there is a fingerprint mismatch.

    Guard: if the binary's major disagrees with the UA major (stale
    CHROME_VERSIONS after a cloakbrowser upgrade) fall back to
    "major.0.0.0" instead of a fullVersionList that contradicts
    navigator.userAgent, and let the caller warn.
    """
    if not user_agent or "Chrome/" not in user_agent:
        return ""
    major = user_agent.split("Chrome/")[1].split(".")[0]
    try:
        import cloakbrowser
        cv = str(getattr(cloakbrowser, "CHROMIUM_VERSION", "") or "")
        parts = cv.split(".")
        if len(parts) >= 4 and parts[0] == major:
            return ".".join(parts[:4])
        import logging
        logging.getLogger("solver.stealth").warning(
            "CHROMIUM_VERSION %r does not match UA major %s — "
            "update fingerprints.CHROME_VERSIONS / impersonate",
            cv, major)
    except Exception:
        pass
    return f"{major}.0.0.0"


def _platform_version() -> str:
    """UA-CH platformVersion for THIS machine.

    Chrome reports "15.0.0" on Windows 11 (build >= 22000) and "10.0.0" on
    Windows 10. Hardcoding the Win11 value on a Win10 box is a mismatch no
    real client produces.
    """
    try:
        import winreg
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion"
        ) as key:
            build = int(winreg.QueryValueEx(key, "CurrentBuildNumber")[0])
        return "15.0.0" if build >= 22000 else "10.0.0"
    except Exception:
        return "10.0.0"


def _brands_js(user_agent: str) -> Optional[str]:
    """sec-ch-ua brands JSON matching the probed Chrome/146 client."""
    if not user_agent or "Chrome/" not in user_agent:
        return None
    try:
        major = user_agent.split("Chrome/")[1].split(".")[0]
    except Exception:
        return None
    import json
    return json.dumps([
        {"brand": "Chromium", "version": major},
        {"brand": "Not-A.Brand", "version": "24"},
        {"brand": "Google Chrome", "version": major},
    ])


def build_super_properties_patch(super_properties_b64: Optional[str]) -> Optional[str]:
    """Force every request leaving the browser to carry OUR x-super-properties.

    Discord's web runtime mints its own client_launch_id / launch_signature per
    session, so the browser's super-properties would differ from the ones the
    curl_cffi phase already sent for the same token — two different "clients"
    sharing one account. Pinning the header closes that gap.
    """
    if not super_properties_b64:
        return None
    return f"""
(function () {{
    var SP = {super_properties_b64!r};
    var KEY = 'x-super-properties';
    var origXhr = XMLHttpRequest.prototype.setRequestHeader;
    XMLHttpRequest.prototype.setRequestHeader = function (k, v) {{
        if (typeof k === 'string' && k.toLowerCase() === KEY) v = SP;
        return origXhr.call(this, k, v);
    }};
    var origAppend = Headers.prototype.append;
    var origSet = Headers.prototype.set;
    Headers.prototype.append = function (k, v) {{
        if (typeof k === 'string' && k.toLowerCase() === KEY) v = SP;
        return origAppend.call(this, k, v);
    }};
    Headers.prototype.set = function (k, v) {{
        if (typeof k === 'string' && k.toLowerCase() === KEY) v = SP;
        return origSet.call(this, k, v);
    }};
}})();
"""


def build_init_script(
    user_agent: Optional[str] = None,
    locale: Optional[str] = None,
    profile=None,
    super_properties_b64: Optional[str] = None,
) -> Optional[str]:
    """Build the init script, or None when there is nothing to lock.

    Args:
        user_agent: Exact UA from the curl_cffi session (Chrome/146.0.0.0).
        locale: IANA-independent BCP-47 locale (e.g. "de-DE") — must be the
                same one curl sent in accept-language / x-discord-locale.
        profile: BrowserProfile supplying hardware/screen figures.
    """
    parts = []

    if user_agent:
        parts.append(f"""
Object.defineProperty(Navigator.prototype, 'userAgent', {{
    configurable: true,
    get: function () {{ return {user_agent!r}; }}
}});""")

    brands = _brands_js(user_agent) if user_agent else None
    if brands:
        import json
        full = _ua_full_version(user_agent)
        platform_version = _platform_version()
        # fullVersionList uses the FULL build (146.0.7680.177); brands uses
        # the frozen major (146). Not-A.Brand keeps its fixed "24".
        full_brands = json.dumps([
            {"brand": "Chromium", "version": full},
            {"brand": "Not-A.Brand", "version": "24"},
            {"brand": "Google Chrome", "version": full},
        ])
        # navigator.userAgentData.languages is a low-entropy UA-CH member
        # since Chrome 110: detectors do `'languages' in navigator.userAgentData`
        # and its value must mirror navigator.languages — same single source
        # (core.fingerprints.language_list), or the two lists disagree.
        uad_lang_line = ""
        uad_lang_extra = ""
        if locale:
            from core.fingerprints import language_list
            _langs_json = json.dumps(language_list(locale))
            uad_lang_line = f"        languages: {_langs_json},\n"
            uad_lang_extra = f", languages: {_langs_json}"
        parts.append(f"""
(function () {{
    var brands = {brands};
    var fullVersionList = {full_brands};
    var uaData = {{
        brands: brands,
        mobile: false,
        platform: 'Windows',
{uad_lang_line}        getHighEntropyValues: function (hints) {{
            var v = {{
                platform: 'Windows',
                platformVersion: {platform_version!r},
                architecture: 'x86',
                model: '',
                mobile: false,
                bitness: '64',
                wow64: false,
                fullVersionList: fullVersionList,
                uaFullVersion: {full!r},
                formFactors: ['Desktop']
            }};
            var out = {{}};
            (hints || []).forEach(function (h) {{ if (h in v) out[h] = v[h]; }});
            return Promise.resolve(Object.assign({{ brands: brands, mobile: false, platform: 'Windows'{uad_lang_extra} }}, out));
        }},
        // NavigatorUAData.toJSON() is part of the spec — detectors call it
        // and a missing method throws (TypeError = broken fingerprint).
        // It returns the low-entropy members: brands, mobile, platform,
        // languages (Chrome 110+).
        toJSON: function () {{
            return {{ brands: brands, mobile: false, platform: 'Windows'{uad_lang_extra} }};
        }}
    }};
    Object.defineProperty(Navigator.prototype, 'userAgentData', {{
        configurable: true,
        get: function () {{ return uaData; }}
    }});
}})();""")

    cores = getattr(profile, "cpu_cores", None) if profile is not None else None
    if cores:
        parts.append(f"""
Object.defineProperty(Navigator.prototype, 'hardwareConcurrency', {{
    configurable: true,
    get: function () {{ return {int(cores)}; }}
}});""")

    mem_mb = getattr(profile, "memory", None) if profile is not None else None
    if mem_mb:
        parts.append(f"""
Object.defineProperty(Navigator.prototype, 'deviceMemory', {{
    configurable: true,
    get: function () {{ return {_device_memory_gb(mem_mb)}; }}
}});""")

    if locale:
        # navigator.languages must mirror the Accept-Language header we send
        # (MDN: Chrome's header lists the same locales with decreasing q).
        # Single source: core.fingerprints.language_list — also used by
        # headers.py / utils.py / api.py for the curl side.
        from core.fingerprints import language_list
        langs = language_list(locale)
        langs_js = ", ".join(repr(x) for x in langs)
        parts.append(f"""
Object.defineProperty(Navigator.prototype, 'language', {{
    configurable: true, get: function () {{ return {locale!r}; }}
}});
Object.defineProperty(Navigator.prototype, 'languages', {{
    configurable: true, get: function () {{ return Object.freeze([{langs_js}]); }}
}});""")

    sw = getattr(profile, "screen_width", None) if profile is not None else None
    sh = getattr(profile, "screen_height", None) if profile is not None else None
    if sw and sh:
        # Only rewrite window.screen when the profile actually disagrees with
        # the physical display. cloakbrowser reports the real screen, and its
        # real availHeight (screen minus taskbar) is what makes a maximized
        # outerHeight == screen.availHeight coherent — flattening it to
        # screen.height would introduce a 48px contradiction.
        try:
            from core.fingerprints import _system_screen
            if (int(sw), int(sh)) == _system_screen():
                sw = sh = None
        except Exception:
            pass
    if sw and sh:
        parts.append(f"""
(function () {{
    var w = {int(sw)}, h = {int(sh)};
    Object.defineProperty(window, 'screen', {{
        configurable: true,
        get: function () {{
            return {{
                width: w, height: h,
                availWidth: w, availHeight: h,
                colorDepth: 24, pixelDepth: 24,
                availLeft: 0, availTop: 0,
                orientation: {{ angle: 0, type: 'landscape-primary' }}
            }};
        }}
    }});
}})();""")

    body = "\n".join(parts)
    sp = build_super_properties_patch(super_properties_b64)
    if sp:
        body = (body + "\n" + sp) if body else sp
    return body or None
