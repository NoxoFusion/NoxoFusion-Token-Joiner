<div align="center">

# NoxoFusion Token Joiner

**A multi-token Discord invite joiner with sticky proxy leases, Gateway identity warming, captcha solving, and post-join bypass handling.**

![Version](https://img.shields.io/badge/version-0.1.0-blue)
![Python](https://img.shields.io/badge/python-3.11%2B-blue)
![Tests](https://img.shields.io/badge/tests-313%20pytest-brightgreen)
![License](https://img.shields.io/badge/license-MIT-green)

</div>

---

## 🎬 Demo

```text
$ python main.py
~ NoxoFusion Token Joiner ~
...
ROTATE-MODE | Tokens: 3 | Invites: 717 | Max fails: 5
[1/3] token... warming up...
Token API check: OK
build COMPLETE, env ready
```

*Illustrative terminal preview. Tokens, proxies, invite codes, and IDs are intentionally omitted.*

---

## ⚠️ Disclaimer & Security Warning

> Using automation with user tokens can violate Discord's Terms of Service and may result in permanent account bans. This project is provided for educational purposes only. The author (**NoxoFusion**) is not responsible for account termination, data loss, or other damage caused by using this software. Use it at your own risk.

- **Never share your token, cookies, password, API key, or proxy credentials** — with anyone, in any form.
- `data/` is **ignored by git**. Check `.gitignore` and `git status` before every push — a leaked token means a stolen account.
- The tracked `config.json` is a sanitized template with an empty `solver.ai_api_key`. After you fill in a real key locally, **never commit that change** (see the `git update-index --skip-worktree config.json` note in Configuration).

---

## ✨ Purpose & Features

A bulk Discord invite joiner built around one principle: **one token keeps one proxy, one browser identity, and one Gateway session for the whole environment lifetime.**

| Area | What it does |
| --- | --- |
| Join modes | Rotate mode, token-filling mode, and normal interactive mode |
| Proxy system | Sticky exclusive leases (1 token ↔ 1 proxy), healthy-proxy filtering in rotate mode, no round-robin sharing of an exit IP |
| Session warming | Burst warm-up, heartbeat monitoring, Gateway READY validation, geo-matched locale/timezone |
| Fingerprints | Chrome 146 UA/TLS matching, `x-super-properties`, UA Client Hints, hardware/language consistency |
| Captcha | CloakBrowser/Camoufox browser solving + AI assistance (Groq/OpenRouter) |
| Post-join bypass | Server rules, onboarding, RestoreCord (optional), nickname |
| Reliability | Structured failure logging, 10008 cooldown/quarantine, no same-session spam retry, token purge for confirmed-dead accounts |

**Built for stability, not just speed:**

- A configured proxy is used by HTTP, Gateway WebSocket, geo resolution, and the captcha browser. The tool refuses to fall back to a direct connection when a configured proxy is unparsable.
- When proxies are supplied but none are healthy, rotate/token-filling/normal modes stop or defer instead of leaking the local IP.
- Discord `10008` on invite accept is treated as an anti-abuse signal: the pair is cooled down or the proxy is quarantined; the same session is not retried blindly.
- Confirmed-dead tokens (401 / locked) are removed directly from the source tokens file. No backup receipt file is written.

---

## 🚀 Quick Start

**Requirements:** Windows (recommended) or Linux · Python 3.11+

```bash
# 1. Install Python dependencies
pip install -r requirements.txt

# 2. Edit the tracked config.json template locally and fill in your API key
#    solver.ai_api_key = "YOUR_GROQ_API_KEY" (or switch ai_service to openrouter)
#    IMPORTANT: after filling a real key, do NOT commit config.json changes.
#    git update-index --skip-worktree config.json   # hide local key edits from git

# 3. Prepare input files
#    data/input/tokens.txt       — one token per line (plain token or email:password:token)
#    data/input/proxies.txt      — one proxy per line (optional but recommended)
#    data/input/invite_code.txt  — one invite code/URL per line (# lines are comments)

# 4. Launch
python main.py
```

**Verify your setup:**

```bash
python -m pytest tests/ -q
```

---

## ⚙️ Configuration

`config.json` is tracked **only as a sanitized template** (`solver.ai_api_key` ships empty). Edit it locally to add your real key. After filling a real key, exclude the file from git tracking of local edits with `git update-index --skip-worktree config.json` (undo with `--no-skip-worktree`), and re-check `git status` before any commit/push.

| Key | Purpose |
| --- | --- |
| `rotate_mode` | Enable rotate mode (checked first) |
| `token_filling` | Enable token-filling mode when rotate mode is off |
| `max_fails_per_token` | Per-token failure budget before defer/evict |
| `join_mode` | `curl_cffi` (request join) or `browser` (browser-authoritative join) |
| `env_cache` | Environment cache size, TTL, max joins per env, startup concurrency, monitor interval |
| `solver.ai_service` | `groq` or `openrouter` |
| `solver.ai_api_key` | Your AI provider key (local only — never commit) |
| `solver.max_concurrent_captchas` | Max parallel captcha browsers |
| `solver.browser_engine` | `cloakbrowser` or `camoufox` |
| `nickname` | Optional per-guild nickname; `"{random}"` expands to a random number |
| `timeout` | Default HTTP timeout in seconds |
| `delay` | Post-join pacing: normal / extended / rest windows |

Notes:

- Mode precedence: `rotate_mode` → `token_filling` → normal interactive mode.
- Post-join bypass toggles are intentionally **not** in config anymore: rules and onboarding default to enabled, RestoreCord defaults to disabled, locked in code.
- The solver knowledge base is a local runtime cache (`src/solver/knowledgebase.json`, ignored by git). Start from `src/solver/knowledgebase.example.json` (`{}`) if needed.

---

## 🌐 Proxy Guide

Supported proxy line formats:

```text
host:port
user:pass@host:port
host:port:user:password
http://user:pass@host:port
socks5://user:pass@host:port
```

Rules that matter:

- **Sticky by design:** one token holds one proxy lease for the whole environment lifetime. HTTP, Gateway WebSocket, geo lookup, and the captcha browser use the same exit identity.
- **No sharing:** if there are fewer healthy proxies than tokens, excess tokens are deferred instead of sharing an IP.
- **Fail-closed:** if you supplied proxies but none are healthy/parsable, the run stops instead of leaking your real IP.
- **No-proxy runs are explicit:** an empty `proxies.txt` means direct connections from your local IP. Discord may rate-limit or block that IP quickly when joining many servers.
- **Camoufox caveat:** Camoufox cannot use authenticated SOCKS proxies. Use HTTP proxies for Camoufox, or use `cloakbrowser` for authenticated SOCKS.
- Proxy health in rotate mode is checked against Discord before environments are built.

Input file examples:

```text
# data/input/tokens.txt
email@example.com:password:YOUR_TOKEN
YOUR_TOKEN

# data/input/proxies.txt
proxy-host.example.com:8080:USERNAME:PASSWORD
198.51.100.23:1080

# data/input/invite_code.txt
# one code or URL per line
abcd1234
https://discord.gg/abcd1234
```

---

## 📂 Project Structure & Workflow

```text
Noxo-Token-Joiner/
├── main.py                  # entry point (rotate / token-filling / normal)
├── config.json              # sanitized template (empty API key; fill locally, never commit secrets)
├── requirements.txt
├── src/
│   ├── core/                # sessions, gateway, proxy pool, join flows, bypasses
│   ├── solver/              # captcha browser, stealth locks, AI solver
│   ├── ui/                  # banner, logging, colors
│   └── resources/           # local hCaptcha template assets
├── tests/                   # pytest/unittest suite
└── data/                    # ignored runtime input/output
    ├── input/               # tokens.txt, proxies.txt, invite_code.txt
    └── output/              # flagged_tokens.txt, proxy_assignment.txt, joins
```

**Workflow — Input → Processing → Output:**

```text
Input                       Processing                                      Output
─────────                   ───────────                                     ───────
tokens + proxies + invites → ProxyPool lease + healthy filter              → per-token env
build env                  → warmup burst + Gateway READY + geo lock     → ready session
join request               → POST /invites/{code} (+ captcha if asked)   → joined / classified failure
post-join                  → rules / onboarding / nickname bypasses        → member ready
failure                    → structured log + cooldown/quarantine         → token/proxy state
```

---

## 🔧 Troubleshooting / FAQ

**HTTP 401 — token invalid**
The token is expired/revoked. Confirmed-dead tokens are removed from `tokens.txt` by the purge flow.

**403 with code 40002 — unverified account**
The account has not verified its email. Discord will block joins until verification is completed. The tool marks the token unverified and moves on instead of burning invites.

**403 ACCESS DENIED**
The guild/invite rejected the join. After repeated blocks on the same invite, the invite is dropped for this run.

**Discord code 10008 on invite accept**
Treat this as an anti-abuse signal tied to the token+proxy pair. The tool cools down the pair, may quarantine a repeatedly flagged proxy, and does not spam retries in the same session. Check proxy quality, token verification status, and join pacing.

**Webshare returns 407**
Proxy authentication failed or the current IP is not authorized by the provider.

**Webshare returns 402 (`bandwidthlimit`)**
Credentials are accepted, but the account bandwidth quota is exhausted. The proxies are not “dead”; wait for reset or upgrade the plan.

**Camoufox rejects authenticated SOCKS**
Expected: Camoufox does not support authenticated SOCKS. Use HTTP proxies with Camoufox, or switch `solver.browser_engine` to `cloakbrowser`.

**No healthy proxies**
Rotate mode stops instead of falling back to your home IP when proxies were supplied. Fix credentials, whitelist, bandwidth, or proxy host type first.

---

## 📄 License

Released under the **MIT License** — see [`LICENSE`](LICENSE).
