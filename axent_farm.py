#!/usr/bin/env python3
"""AxentHost credit farmer.

Claims the hourly free credits (Turnstile is solved inside a real Chrome window
driven by Playwright) and spins the daily wheel through the plain JSON API.
Runs as a resident loop so credits keep dropping with the window off-screen.

Commands:
    python axent_farm.py add <email> <password> [--name NAME]
    python axent_farm.py login [--account NAME]
    python axent_farm.py once [--account NAME]
    python axent_farm.py run
    python axent_farm.py status
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import asynccontextmanager
import json
import logging
import re
import sys
import time
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

import requests

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"
STATE_PATH = ROOT / "state.json"
LOG_PATH = ROOT / "farm.log"
ACCOUNTS_DIR = ROOT / "accounts"

API_BASE = "https://api.axenthost.com/v5/"
WEB_BASE = "https://app.axenthost.com"
API_VERSION = "7.8.0"
TURNSTILE_SITEKEY = "0x4AAAAAAAfv2t1uIJ5yrh6C"

CLAIM_WINDOW_SECONDS = 3600      # claimCapability refills +1 per hour, caps at 5
SPIN_COOLDOWN_SECONDS = 24 * 3600  # default wheel cooldown (premium can shorten it)
LOGIN_PATH = "/login"
CLAIM_PATH = "/claim"

DEFAULTS: dict[str, Any] = {
    "browser_engine": "chromium",      # chromium = Playwright Chrome; camoufox = anti-detect Firefox (passes Turnstile on CI runners)
    "browser_channel": "auto",          # auto -> chrome, then msedge, then bundled chromium
    "window_position": "-2400,-2400",   # off-screen so the browser never pops over the desktop
    "window_size": "1366,900",
    "claim_limit_per_run": 10,          # safety ceiling per pass; the API caps at 5 per window anyway
    "claim_wait_seconds": 90,           # waited for Turnstile + "Verifying you're human" countdown
    "login_wait_seconds": 90,
    "run_max_sleep_seconds": 300,
    "region_block_recheck_seconds": 6 * 3600,
    "error_backoff_seconds": 120,
    "claim_settle_seconds": 1.5,        # let the backend commit a claim before reading state back
    "timezone_id": "",                  # "" = system timezone; e.g. "Europe/Moscow" to pin it
    "solver": {
        "provider": "",   # "" = browser Turnstile (desktop); "capsolver" / "2captcha" = API solver, no browser needed
        "api_key": ""
    },
}

log = logging.getLogger("axent_farm")


# --------------------------------------------------------------------------- utils

def iso_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def parse_iso_ts(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def safe_name(raw: str) -> str:
    s = re.sub(r"[^a-z0-9_-]+", "_", raw.lower()).strip("_")
    return (s or "account")[:24]


def setup_logging() -> logging.Logger:
    if getattr(sys.stdout, "reconfigure", None):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    log.handlers.clear()
    log.setLevel(logging.DEBUG)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
    fh = RotatingFileHandler(LOG_PATH, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    fh.setLevel(logging.DEBUG)
    log.addHandler(fh)
    if sys.stdout is not None:
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        sh.setLevel(logging.INFO)
        log.addHandler(sh)
    return log


# --------------------------------------------------------------------------- config / state

def load_config() -> dict:
    if not CONFIG_PATH.exists():
        raise SystemExit(
            f"config.json missing at {CONFIG_PATH}\n"
            f"add an account:  python axent_farm.py add <email> <password>"
        )
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    cfg.setdefault("accounts", [])
    settings = dict(DEFAULTS)
    settings.update(cfg.get("settings") or {})
    cfg["settings"] = settings
    seen: set[str] = set()
    for i, acct in enumerate(cfg["accounts"]):
        acct.setdefault("name", safe_name(acct.get("email", f"acc{i}").split("@")[0]))
        acct["name"] = safe_name(str(acct["name"]))
        if acct["name"] in seen:
            acct["name"] = f"{acct['name']}_{i}"
        seen.add(acct["name"])
        for key in ("email", "password"):
            if not acct.get(key):
                raise SystemExit(f"config.json: account {acct['name']!r} is missing {key!r}")
    return cfg


def save_config(cfg: dict) -> None:
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def load_state() -> dict:
    if STATE_PATH.exists():
        try:
            data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("accounts"), dict):
                return data
        except Exception:
            log.warning("state.json unreadable, starting fresh")
    return {"accounts": {}}


def save_state(state: dict) -> None:
    tmp = STATE_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(STATE_PATH)


def selected_accounts(cfg: dict, account: str | None) -> list[dict]:
    accts = cfg["accounts"]
    if not account:
        return accts
    picked = [a for a in accts if a["name"] == account]
    if not picked:
        raise SystemExit(f"no account named {account!r} in config.json (have: {', '.join(a['name'] for a in accts) or 'none'})")
    return picked


def account_dir(acct: dict) -> Path:
    return ACCOUNTS_DIR / acct["name"]


def profile_dir(acct: dict) -> Path:
    return account_dir(acct) / "chrome-profile"


def auth_path(acct: dict) -> Path:
    return account_dir(acct) / "auth.json"


# --------------------------------------------------------------------------- API

def _headers(token: str | None = None) -> dict[str, str]:
    h = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "x-axenthost-version": API_VERSION,
        "Origin": WEB_BASE,
        "Referer": WEB_BASE + "/",
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36"
        ),
    }
    if token:
        h["Authorization"] = f"Bearer {token}"
    return h


def api(method: str, path: str, token: str | None = None, body: dict | None = None, timeout: int = 30) -> requests.Response:
    return requests.request(method, API_BASE + path.lstrip("/"), headers=_headers(token), json=body, timeout=timeout)


def jbody(resp: requests.Response) -> dict:
    try:
        data = resp.json()
        return data if isinstance(data, dict) else {"_value": data}
    except Exception:
        return {"_raw": resp.text[:300]}


def api_error_text(resp: requests.Response) -> str:
    data = jbody(resp)
    if isinstance(data.get("errors"), list) and data["errors"]:
        first = data["errors"][0]
        if isinstance(first, dict) and first.get("message"):
            return str(first["message"])
    if data.get("msg"):
        return str(data["msg"])
    return resp.text[:200]


# --------------------------------------------------------------------------- auth cache

def load_auth(acct: dict) -> dict | None:
    p = auth_path(acct)
    if not p.exists():
        return None
    try:
        auth = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None
    if isinstance(auth.get("token"), dict) and auth["token"].get("token"):
        return auth
    return None


def save_auth(acct: dict, auth: dict) -> None:
    p = auth_path(acct)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(auth, ensure_ascii=False), encoding="utf-8")


def token_of(auth: dict) -> str:
    return str(auth["token"]["token"])


def token_usable(auth: dict, margin: float = 300.0) -> bool:
    exp = parse_iso_ts(auth.get("token", {}).get("expiresAt"))
    if exp is None:
        return True
    return time.time() + margin < exp


# --------------------------------------------------------------------------- captcha solver (headless / no-desktop mode)

class SolverError(RuntimeError):
    pass


def solver_settings(cfg: dict) -> tuple[str, str]:
    s = (cfg.get("settings") or {}).get("solver") or {}
    return str(s.get("provider") or "").strip().lower(), str(s.get("api_key") or "").strip()


def _solver_poll(provider: str, key: str, task_id: str, timeout: float = 180.0) -> str:
    url = "https://api.capsolver.com/getTaskResult" if provider == "capsolver" else "https://2captcha.com/getTaskResult"
    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(4)
        d = jbody(requests.post(url, json={"clientKey": key, "taskId": task_id}, timeout=30))
        if d.get("errorId"):
            raise SolverError(f"{provider}: {d.get('errorCode')} {d.get('errorDescription')}")
        if str(d.get("status") or "").lower() == "ready":
            sol = d.get("solution") or {}
            tok = sol.get("token") or sol.get("gRecaptchaResponse") or ""
            if tok:
                return str(tok)
            raise SolverError(f"{provider}: empty solution")
    raise SolverError(f"{provider}: timeout waiting for token")


def solve_turnstile(cfg: dict, page_url: str, action: str, timeout: float = 180.0) -> str:
    """Returns a Turnstile token for the AxentHost sitekey/action from capsolver or 2captcha."""
    provider, key = solver_settings(cfg)
    if not provider or not key:
        raise SolverError("captcha solver is not configured")
    if provider == "capsolver":
        task = {"type": "AntiTurnstileTaskProxyLess", "websiteURL": page_url, "websiteKey": TURNSTILE_SITEKEY,
                "metadata": {"action": action}}
        create_url = "https://api.capsolver.com/createTask"
    elif provider == "2captcha":
        task = {"type": "TurnstileTaskProxyless", "websiteURL": page_url, "websiteKey": TURNSTILE_SITEKEY,
                "action": action}
        create_url = "https://2captcha.com/createTask"
    else:
        raise SolverError(f"unknown solver provider {provider!r}")
    d = jbody(requests.post(create_url, json={"clientKey": key, "task": task}, timeout=30))
    if d.get("errorId"):
        raise SolverError(f"{provider}: {d.get('errorCode')} {d.get('errorDescription')}")
    task_id = str(d.get("taskId") or "")
    if not task_id:
        raise SolverError(f"{provider}: no taskId in {str(d)[:160]}")
    tok = _solver_poll(provider, key, task_id, timeout)
    log.debug("%s: turnstile token for action=%s (%d chars)", provider, action, len(tok))
    return tok


def solver_login(acct: dict, cfg: dict) -> dict:
    ts = solve_turnstile(cfg, WEB_BASE + LOGIN_PATH, "login")
    r = api("POST", "auth/login", body={
        "user": {"email": acct["email"], "password": acct["password"]}, "token": ts, "source": "",
    })
    if r.status_code != 200:
        raise SolverError(f"login rejected ({r.status_code}): {api_error_text(r)}")
    data = jbody(r)
    if not (isinstance(data.get("token"), dict) and data["token"].get("token")):
        raise SolverError("login: response carries no token")
    auth = {"user": data.get("user", {}), "token": data["token"], "hash": data.get("hash", "")}
    save_auth(acct, auth)
    log.info("%s: solver login ok (token expires %s)", acct["name"], auth["token"].get("expiresAt"))
    return auth


def solver_claim(name: str, token: str, cfg: dict, want: int) -> tuple[int, str]:
    claimed = 0
    reason = "done"
    for _ in range(want):
        try:
            ts = solve_turnstile(cfg, WEB_BASE + CLAIM_PATH, "claim")
        except Exception as exc:
            reason = f"solver-failed: {exc}"
            log.warning("%s: %s", name, reason)
            break
        r = api("POST", "users/claim", token, {"token": ts, "source": ""})
        if r.status_code == 200:
            claimed += 1
            log.info("%s: claim %d/%d accepted (solver)", name, claimed, want)
            continue
        if r.status_code == 401:
            reason = "unauthorized"
            break
        reason = f"claim-rejected {r.status_code}: {api_error_text(r)}"
        log.warning("%s: %s", name, reason)
        break
    else:
        reason = "limit-reached"
    return claimed, reason


# --------------------------------------------------------------------------- browser

def _launch_kwargs(cfg: dict, acct: dict) -> dict:
    s = cfg["settings"]
    args = [
        "--disable-blink-features=AutomationControlled",
        "--disable-background-timer-throttling",
        "--disable-backgrounding-occluded-windows",
        "--disable-renderer-backgrounding",
        "--no-first-run",
        "--no-default-browser-check",
        "--hide-crash-restore-bubble",
        "--mute-audio",
        f"--window-position={s['window_position']}",
        f"--window-size={s['window_size']}",
    ]
    if sys.platform != "win32":  # Linux VPS / GitHub runner under Xvfb
        args += ["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"]
        # Turnstile's interactive challenge loads helper scripts from AAAA-only *.challenges.cloudflare.com
        # hostnames; Linux CI runners have no IPv6, so pin those to the Cloudflare IPv4 edge by SNI.
        args.append("--host-resolver-rules=MAP *.challenges.cloudflare.com 104.18.95.41, MAP challenges.cloudflare.com 104.18.95.41")
    kw = {
        "user_data_dir": str(profile_dir(acct)),
        "headless": False,  # Turnstile fails in headless Chrome; the window stays off-screen instead
        "viewport": {"width": 1366, "height": 900},
        "locale": "en-US",
        "args": args,
    }
    tz = str(s.get("timezone_id") or "").strip()
    if tz:
        kw["timezone_id"] = tz
    return kw


async def _dump_debug(page, tag: str) -> None:
    """Saves a screenshot + Turnstile frame text so a failed pass can be diagnosed from the log/repo."""
    try:
        dbg = ROOT / "debug"
        dbg.mkdir(exist_ok=True)
        shot = dbg / f"{tag}.png"
        await page.screenshot(path=str(shot))
        lines = [f"url: {page.url}"]
        try:
            cf_boxes = await _cf_frame_boxes(page)
            lines.append(f"cf boxes: {cf_boxes}")
        except Exception as exc:
            lines.append(f"cf boxes error: {exc}")
        for f in page.frames:
            if "challenges.cloudflare.com" in (f.url or ""):
                try:
                    lines.append(f"frame {f.url[:90]}: {(await f.inner_text('body'))[:200]!r}".replace("\n", " "))
                except Exception as exc:
                    lines.append(f"frame {f.url[:90]}: text error {exc}")
        try:
            lines.append("page: " + (await page.inner_text("body"))[:300].replace("\n", " | "))
        except Exception:
            pass
        (dbg / f"{tag}.txt").write_text("\n".join(lines), encoding="utf-8")
        log.info("debug saved: %s", shot)
        for ln in lines:
            log.debug("debug: %s", ln)
    except Exception as exc:
        log.debug("debug dump failed: %s", exc)


CF_FRAME_BOXES_JS = """
() => {
  const out = [];
  const walk = (root) => {
    for (const el of root.querySelectorAll('*')) {
      if (el.tagName === 'IFRAME') {
        const src = el.src || '';
        if (src.includes('challenges.cloudflare.com')) {
          const r = el.getBoundingClientRect();
          out.push({ x: r.x, y: r.y, width: r.width, height: r.height });
        }
      }
      if (el.shadowRoot) walk(el.shadowRoot);
    }
  };
  walk(document);
  return out;
}
"""


async def _cf_frame_boxes(page) -> list[dict]:
    """Bounding boxes of the Cloudflare Turnstile iframes in main-page viewport coordinates.

    The widget may live inside a shadow root / nested frame, so try the frame handle first and
    fall back to a shadow-piercing DOM scan in the page.
    """
    boxes: list[dict] = []
    for frame in page.frames:
        url = frame.url or ""
        if "challenges.cloudflare.com" not in url or "turnstile" not in url:
            continue
        try:
            fe = await frame.frame_element()
            box = await fe.bounding_box()
        except Exception as exc:
            log.debug("turnstile: frame_element failed: %s", str(exc)[:120])
            continue
        if box and box.get("width", 0) >= 60 and box.get("height", 0) >= 24:
            boxes.append(box)
    if not boxes:
        try:
            for box in await page.evaluate(CF_FRAME_BOXES_JS) or []:
                if box.get("width", 0) >= 60 and box.get("height", 0) >= 24:
                    boxes.append(box)
        except Exception as exc:
            log.debug("turnstile: js iframe scan failed: %s", str(exc)[:120])
    return boxes


async def _nudge_turnstile(page) -> bool:
    """Clicks the Turnstile checkbox when Cloudflare serves the interactive widget (datacenter IPs).

    Coordinates are taken from the iframe box in main-page space: the checkbox sits ~24px in
    from the left edge, vertically centered (300x65 widget, checkbox at x 10..38, y 20..46).
    Returns True when a click was issued — callers click once per attempt, because clicking
    again while the widget shows its spinner restarts the verification.
    """
    boxes = await _cf_frame_boxes(page)
    if not boxes:
        return False
    for box in boxes:
        x = box["x"] + 24
        y = box["y"] + box["height"] / 2
        try:
            await page.mouse.move(x - 7, y + 3)
            await page.mouse.click(x, y)
            log.debug("turnstile: clicked checkbox at %.0f,%.0f (box %.0fx%.0f at %.0f,%.0f)", x, y, box["width"], box["height"], box["x"], box["y"])
            return True
        except Exception as exc:
            log.debug("turnstile nudge click failed: %s", str(exc)[:120])
    return False


async def _launch(p, cfg: dict, acct: dict):
    s = cfg["settings"]
    kw = _launch_kwargs(cfg, acct)
    profile_dir(acct).mkdir(parents=True, exist_ok=True)
    pref = s.get("browser_channel") or "auto"
    choices: list[str | None] = [pref] if pref != "auto" else ["chrome", "msedge", None]
    last_err: Exception | None = None
    for channel in choices:
        args = dict(kw)
        if channel:
            args["channel"] = channel
        try:
            ctx = await p.chromium.launch_persistent_context(**args)
            log.debug("%s: browser up (%s)", acct["name"], channel or "bundled chromium")
            return ctx
        except Exception as exc:  # channel not installed → try the next one
            last_err = exc
            log.debug("%s: channel %s unavailable: %s", acct["name"], channel, exc)
    raise RuntimeError(f"no usable browser channel: {last_err}")


def camoufox_profile_dir(acct: dict) -> Path:
    return account_dir(acct) / "camoufox-profile"


@asynccontextmanager
async def _open_browser(cfg: dict, acct: dict):
    """Yields a Playwright-compatible BrowserContext from the configured engine."""
    s = cfg["settings"]
    engine = str(s.get("browser_engine") or "chromium").strip().lower()
    if engine in ("camoufox", "firefox"):
        # anti-detect Firefox (non-persistent: persistent launches hang in Juggler); passes the
        # interactive Turnstile checkbox on CI runner IPs. Auth comes from auth.json via localStorage.
        from camoufox.async_api import AsyncCamoufox

        args: list[str] = []
        if sys.platform != "win32":
            args = [
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--host-resolver-rules=MAP *.challenges.cloudflare.com 104.18.95.41, MAP challenges.cloudflare.com 104.18.95.41",
            ]
        async with AsyncCamoufox(
            headless=False,
            humanize=True,
            os="linux" if sys.platform != "win32" else "windows",
            locale="en-US",
            window=(1366, 900),
            args=args,
        ) as browser:
            ctx = await browser.new_context(viewport={"width": 1366, "height": 900}, locale="en-US")
            log.debug("%s: browser up (camoufox)", acct["name"])
            try:
                yield ctx
            finally:
                await ctx.close()
        return

    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        ctx = await _launch(p, cfg, acct)
        try:
            yield ctx
        finally:
            await ctx.close()


async def _read_local_auth(page) -> dict | None:
    raw = await page.evaluate("() => localStorage.getItem('auth')")
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except Exception:
        return None
    if isinstance(data.get("token"), dict) and data["token"].get("token"):
        return data
    return None


def _auth_alive(auth: dict) -> bool:
    if not token_usable(auth):
        return False
    try:
        return api("GET", "users/infos", token_of(auth), timeout=20).status_code == 200
    except requests.RequestException:
        return False


async def _browser_login_async(acct: dict, cfg: dict) -> dict:
    s = cfg["settings"]
    async with _open_browser(cfg, acct) as ctx:
        try:
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            page.set_default_timeout(int(s["login_wait_seconds"] * 1000))
            await page.goto(WEB_BASE + LOGIN_PATH, wait_until="domcontentloaded", timeout=60_000)
            await page.wait_for_timeout(2500)

            # A live session inside the persistent profile can bounce /login -> /
            if LOGIN_PATH not in page.url:
                cached = await _read_local_auth(page)
                if cached and _auth_alive(cached):
                    save_auth(acct, cached)
                    log.info("%s: reused live browser session", acct["name"])
                    return cached
                await page.evaluate("() => localStorage.removeItem('auth')")
                await page.goto(WEB_BASE + LOGIN_PATH, wait_until="domcontentloaded", timeout=60_000)

            await page.wait_for_selector("input[placeholder='Email']", timeout=30_000)
            await page.fill("input[placeholder='Email']", acct["email"])
            await page.fill("input[placeholder='Password']", acct["password"])

            deadline = time.time() + float(s["login_wait_seconds"])
            enabled = False
            nudged = False
            while time.time() < deadline:
                cls = await page.get_attribute("button.auth-submit", "class") or ""
                if "disabled" not in cls:
                    enabled = True
                    break
                if not nudged:
                    nudged = await _nudge_turnstile(page)
                await page.wait_for_timeout(400)
            if not enabled:
                await _dump_debug(page, f"login_wait_{acct['name']}")
                raise RuntimeError("login: Turnstile never enabled the Sign In button")

            async with page.expect_response(
                lambda r: "/auth/login" in r.url and r.request.method == "POST", timeout=30_000
            ) as ri:
                await page.click("button.auth-submit")
            resp = await ri.value
            if resp.status != 200:
                raise RuntimeError(f"login rejected ({resp.status}): {api_error_text(resp)}")

            await page.wait_for_timeout(1200)
            auth = await _read_local_auth(page)
            if not auth:
                raise RuntimeError("login: auth payload never reached localStorage")
            save_auth(acct, auth)
            log.info("%s: browser login ok (token expires %s)", acct["name"], auth["token"].get("expiresAt"))
            return auth
        finally:
            await ctx.close()


def ensure_auth(acct: dict, cfg: dict, force_login: bool = False) -> dict:
    if not force_login:
        cached = load_auth(acct)
        if cached and token_usable(cached):
            try:
                r = api("GET", "users/infos", token_of(cached), timeout=20)
            except requests.RequestException as exc:
                log.warning("%s: API unreachable during token check: %s", acct["name"], exc)
                return cached
            if r.status_code == 200:
                return cached
            log.info("%s: cached token rejected (%d), re-login", acct["name"], r.status_code)
        else:
            log.info("%s: no usable cached session, logging in", acct["name"])
    provider, key = solver_settings(cfg)
    if provider and key:
        try:
            return solver_login(acct, cfg)
        except Exception as exc:
            log.warning("%s: solver login failed (%s), falling back to browser", acct["name"], exc)
    return asyncio.run(_browser_login_async(acct, cfg))


CLAIM_STATE_JS = r"""() => {
  const btn = document.querySelector('.claim-btn');
  const txt = document.body ? (document.body.innerText || '') : '';
  const pick = (sel) => { const e = document.querySelector(sel); return e ? (e.innerText || '').trim().replace(/\s+/g, ' ') : ''; };
  return {
    hasBtn: !!btn,
    enabled: !!btn && !btn.classList.contains('disabled'),
    usedAll: /All\s+\d+\s+hourly claims used/i.test(txt),
    blockedRegion: /not available in your region/i.test(txt),
    cookieGate: /Accept cookies/i.test(txt),
    verify: pick('.verify-status'),
    pill: pick('.status-pill'),
  };
}"""


async def _browser_claim_async(acct: dict, cfg: dict, want: int) -> tuple[int, str]:
    """Returns (claims_done, stop_reason). One claim per page load: the SPA pushes to /credits on success."""
    s = cfg["settings"]
    claimed = 0
    completed_all = False
    reason = "done"
    async with _open_browser(cfg, acct) as ctx:
        try:
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            page.set_default_timeout(45_000)
            # Non-persistent engines start with an empty profile: re-seed the SPA's auth localStorage.
            cached_auth = load_auth(acct)
            if cached_auth:
                try:
                    await page.goto(WEB_BASE + "/", wait_until="domcontentloaded", timeout=60_000)
                    await page.evaluate(
                        "(a) => localStorage.setItem('auth', a)",
                        json.dumps(cached_auth, separators=(",", ":")),
                    )
                except Exception as exc:
                    log.debug("%s: auth seed skipped: %s", acct["name"], str(exc)[:120])
            for attempt in range(want):
                await page.goto(WEB_BASE + CLAIM_PATH, wait_until="domcontentloaded", timeout=60_000)
                started = time.time()
                deadline = started + float(s["claim_wait_seconds"])
                verdict: str | None = None
                last_state: dict = {}
                nudged = False
                while time.time() < deadline:
                    await page.wait_for_timeout(500)
                    if not nudged and time.time() - started > 6:
                        nudged = await _nudge_turnstile(page)
                    try:
                        last_state = await page.evaluate(CLAIM_STATE_JS)
                    except Exception:
                        continue
                    elapsed = time.time() - started
                    if last_state.get("enabled"):
                        verdict = "ready"
                        break
                    # default store values flash "All N hourly claims used" before the API answers
                    if elapsed > 6:
                        if last_state.get("blockedRegion"):
                            verdict = "blocked-region"
                            break
                        if last_state.get("cookieGate"):
                            verdict = "cookie-gate"
                            break
                        if last_state.get("usedAll"):
                            verdict = "used-all"
                            break
                if verdict != "ready":
                    if verdict != "used-all":
                        await _dump_debug(page, f"claim_wait_{acct['name']}")
                    reason = verdict or "claim-timeout"
                    log.debug("%s: claim page not actionable (%s) state=%s", acct["name"], reason, last_state)
                    break

                try:
                    async with page.expect_response(
                        lambda r: r.url.endswith("/users/claim") and r.request.method == "POST", timeout=30_000
                    ) as ri:
                        await page.click(".claim-btn")
                    resp = await ri.value
                    status = resp.status
                    body_text = (await resp.text())[:300]
                except Exception as exc:
                    reason = f"click-failed: {exc}"
                    break

                if status == 200:
                    claimed += 1
                    log.info("%s: claim %d/%d accepted", acct["name"], claimed, want)
                    await page.wait_for_timeout(int(float(s["claim_settle_seconds"]) * 1000))
                    continue
                if status == 401:
                    reason = "unauthorized"
                    break
                reason = f"claim-rejected {status}: {body_text}"
                log.warning("%s: %s", acct["name"], reason)
                break
            else:
                completed_all = True
                reason = "limit-reached"
            if completed_all and claimed:
                reason = "limit-reached"
        finally:
            await ctx.close()
    return claimed, reason


# --------------------------------------------------------------------------- farm pass

def accept_pending_team_invite(acct: dict, token: str, cfg: dict) -> None:
    team_id = str((cfg.get("settings") or {}).get("team_id") or "").strip()
    if not team_id:
        return
    try:
        st = api("GET", f"teams/{team_id}/invite/status", token, timeout=20)
        if st.status_code != 200 or jbody(st).get("ok") is not True:
            return
        r = api("PATCH", f"teams/{team_id}/invite", token, timeout=20)
        if r.status_code == 200:
            log.info("%s: accepted team invite for %s", acct["name"], team_id)
        else:
            log.warning("%s: team invite accept rejected (%d): %s", acct["name"], r.status_code, api_error_text(r))
    except requests.RequestException as exc:
        log.warning("%s: team invite check failed: %s", acct["name"], exc)


def deposit_team_daily(acct: dict, token: str, cfg: dict, entry: dict, prev: dict) -> None:
    s = cfg.get("settings") or {}
    team_id = str(s.get("team_id") or "").strip()
    deposit_accounts = [str(x) for x in (s.get("team_deposit_accounts") or [])]
    if not team_id or acct["name"] not in deposit_accounts:
        return
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if prev.get("team_deposit_day") == day:
        entry["team_deposit_day"] = day
        for key in ("team_deposit_amount", "team_deposit_at"):
            if key in prev:
                entry[key] = prev[key]
        return
    amount = int(entry.get("balance") or 0)
    if amount <= 0:
        return
    try:
        r = api(
            "PATCH",
            f"teams/{team_id}/balance",
            token,
            {"currency": "credit", "amount": amount},
            timeout=20,
        )
        if r.status_code == 200:
            entry["balance"] = int(entry.get("balance") or 0) - amount
            entry["team_deposit_day"] = day
            entry["team_deposit_amount"] = amount
            entry["team_deposit_at"] = iso_now()
            log.info("%s: deposited %d credits into team %s", acct["name"], amount, team_id)
        else:
            log.warning("%s: team deposit rejected (%d): %s", acct["name"], r.status_code, api_error_text(r))
    except requests.RequestException as exc:
        log.warning("%s: team deposit failed: %s", acct["name"], exc)


def farm_account(acct: dict, cfg: dict, state: dict) -> dict:
    s = cfg["settings"]
    prev = state.get("accounts", {}).get(acct["name"], {})
    entry: dict[str, Any] = {"name": acct["name"], "updated_at": iso_now()}
    try:
        auth = ensure_auth(acct, cfg)
        token = token_of(auth)

        infos = api("GET", "users/infos", token)
        if infos.status_code == 401:
            auth = ensure_auth(acct, cfg, force_login=True)
            token = token_of(auth)
            infos = api("GET", "users/infos", token)
        if infos.status_code != 200:
            raise RuntimeError(f"users/infos {infos.status_code}: {api_error_text(infos)}")

        accept_pending_team_invite(acct, token, cfg)

        # ---- daily wheel (no captcha on this endpoint; token field is sent empty by the web client)
        spin_info = api("GET", "users/spin/informations", token)
        spin = jbody(spin_info) if spin_info.status_code == 200 else {}
        if spin.get("ableToSpin"):
            pr = api("POST", "users/spin", token, {"token": "", "source": ""})
            if pr.status_code == 200:
                prize = jbody(pr).get("prize") or {}
                entry["spin_won"] = prize.get("amount")
                entry["spin_at"] = iso_now()
                log.info("%s: daily spin won +%s credits", acct["name"], prize.get("amount"))
                spin_info = api("GET", "users/spin/informations", token)
                spin = jbody(spin_info) if spin_info.status_code == 200 else spin
            else:
                entry["spin_error"] = f"{pr.status_code} {api_error_text(pr)}"
                log.warning("%s: spin rejected: %s", acct["name"], entry["spin_error"])
        entry["ableToSpin"] = bool(spin.get("ableToSpin"))
        entry["spinTimeLeft"] = float(spin.get("spinTimeLeft") or 0)

        # ---- hourly credits
        ci_resp = api("GET", "users/claim/informations", token)
        if ci_resp.status_code == 401:
            auth = ensure_auth(acct, cfg, force_login=True)
            token = token_of(auth)
            ci_resp = api("GET", "users/claim/informations", token)
        ci = jbody(ci_resp) if ci_resp.status_code == 200 else {}
        if ci_resp.status_code != 200:
            raise RuntimeError(f"claim/informations {ci_resp.status_code}: {api_error_text(ci_resp)}")

        capability = int(ci.get("capability") or 0)
        able = bool(ci.get("ableToClaim", True))
        if able and capability > 0:
            want = min(capability, int(s["claim_limit_per_run"]))
            provider, key = solver_settings(cfg)
            if provider and key:
                log.info("%s: %d claim(s) available, solving Turnstile via %s", acct["name"], want, provider)
                claimed, reason = solver_claim(acct["name"], token, cfg, want)
            else:
                log.info("%s: %d claim(s) available, opening browser for Turnstile", acct["name"], want)
                claimed, reason = asyncio.run(_browser_claim_async(acct, cfg, want))
            entry["claims_done"] = claimed
            entry["claim_stop"] = reason
            if claimed:
                log.info("%s: claimed %d drop(s) this pass (%s)", acct["name"], claimed, reason)
            elif reason == "unauthorized":
                auth = ensure_auth(acct, cfg, force_login=True)
                token = token_of(auth)
            elif reason not in ("used-all",):
                log.warning("%s: no claim landed (%s)", acct["name"], reason)
            time.sleep(float(s["claim_settle_seconds"]))
            ci_resp = api("GET", "users/claim/informations", token)
            if ci_resp.status_code == 200:
                ci = jbody(ci_resp)

        entry["ableToClaim"] = bool(ci.get("ableToClaim", True))
        entry["claimCapability"] = int(ci.get("capability") or 0)
        entry["claimTimeLeft"] = float(ci.get("claimTimeLeft") or 0)

        infos = api("GET", "users/infos", token)
        if infos.status_code == 200:
            data = jbody(infos)
            entry["balance"] = data.get("balance")
            entry["diamondBalance"] = data.get("diamondBalance")
        deposit_team_daily(acct, token, cfg, entry, prev)

        log.info(
            "%s: balance=%s, claim capability=%s/5, spin ready=%s",
            acct["name"], entry.get("balance"), entry["claimCapability"], entry["ableToSpin"],
        )
    except Exception as exc:
        entry["error"] = f"{type(exc).__name__}: {exc}"
        log.exception("%s: pass failed", acct["name"])
    for carry in ("spin_won", "spin_at", "claims_done", "claim_stop",
                  "team_deposit_day", "team_deposit_amount", "team_deposit_at"):
        if carry not in entry and carry in prev:
            entry[carry] = prev[carry]
    entry["updated_at"] = iso_now()
    state.setdefault("accounts", {})[acct["name"]] = entry
    save_state(state)
    return entry


def next_due_ts(entry: dict, settings: dict) -> float:
    now = time.time()
    if not entry:
        return now
    if entry.get("error"):
        return now + float(settings["error_backoff_seconds"])
    updated = parse_iso_ts(entry.get("updated_at")) or now
    elapsed = max(0.0, now - updated)
    # claimTimeLeft / spinTimeLeft are snapshots taken at updated_at; anchor them to that timestamp
    # so repeated 5-minute polls do not push the due time forward forever.
    due: list[float] = []
    if entry.get("ableToClaim", True):
        if int(entry.get("claimCapability") or 0) > 0:
            due.append(now + 10)
        else:
            remaining = CLAIM_WINDOW_SECONDS - abs(float(entry.get("claimTimeLeft") or 0)) - elapsed
            due.append(now + max(remaining, 5) + 15)
    else:
        due.append(now + float(settings["region_block_recheck_seconds"]))
    if entry.get("ableToSpin"):
        due.append(now + 10)
    else:
        remaining = SPIN_COOLDOWN_SECONDS - abs(float(entry.get("spinTimeLeft") or 0)) - elapsed
        due.append(now + max(remaining, 5) + 20)
    return min(due)


# --------------------------------------------------------------------------- commands

def cmd_add(args: argparse.Namespace) -> int:
    log = setup_logging()
    cfg = load_config() if CONFIG_PATH.exists() else {"accounts": [], "settings": {}}
    cfg.setdefault("accounts", [])
    email = args.email.strip()
    if "@" not in email:
        raise SystemExit("that does not look like an email address")
    name = safe_name(args.name or email.split("@")[0])
    if any(a.get("name") == name for a in cfg["accounts"]):
        raise SystemExit(f"account {name!r} already exists in config.json")
    cfg["accounts"].append({"name": name, "email": email, "password": args.password})
    save_config(cfg)
    log.info("account %r added to config.json", name)
    return 0


def cmd_login(args: argparse.Namespace) -> int:
    log = setup_logging()
    cfg = load_config()
    rc = 0
    for acct in selected_accounts(cfg, args.account):
        try:
            auth = ensure_auth(acct, cfg, force_login=True)
            log.info("%s: logged in, token expires %s", acct["name"], auth["token"].get("expiresAt"))
        except Exception as exc:
            log.error("%s: login failed: %s", acct["name"], exc)
            rc = 1
    return rc


def cmd_once(args: argparse.Namespace) -> int:
    log = setup_logging()
    cfg = load_config()
    state = load_state()
    accts = selected_accounts(cfg, args.account)
    if not accts:
        log.error("no accounts in config.json — add one: python axent_farm.py add <email> <password>")
        return 2
    rc = 0
    for acct in accts:
        entry = farm_account(acct, cfg, state)
        if entry.get("error"):
            rc = 1
        else:
            due = next_due_ts(entry, cfg["settings"])
            log.info("%s: next pass in %s", acct["name"], fmt_duration(due - time.time()))
    return rc


def cmd_run(args: argparse.Namespace) -> int:
    log = setup_logging()
    cfg = load_config()
    accts = selected_accounts(cfg, args.account)
    if not accts:
        log.error("no accounts in config.json — add one: python axent_farm.py add <email> <password>")
        return 2
    state = load_state()
    s = cfg["settings"]
    log.info("farmer loop started - %d account(s), config %s", len(accts), CONFIG_PATH)
    while True:
        now = time.time()
        for acct in accts:
            entry = state["accounts"].get(acct["name"], {})
            if entry and next_due_ts(entry, s) > now:
                continue
            try:
                farm_account(acct, cfg, state)
            except Exception:
                log.exception("%s: unexpected crash in pass", acct["name"])
        now = time.time()
        dues = [next_due_ts(state["accounts"].get(a["name"], {}), s) for a in accts]
        wake_at = min(dues)
        wake_at = min(wake_at, now + float(s["run_max_sleep_seconds"]))
        wake_at = max(wake_at, now + 10)
        log.debug("sleeping %s (poll cap %ss)", fmt_duration(wake_at - now), s["run_max_sleep_seconds"])
        while time.time() < wake_at:
            time.sleep(min(5.0, max(0.2, wake_at - time.time())))


def fmt_duration(seconds: float) -> str:
    seconds = int(max(0, seconds))
    if seconds < 90:
        return f"{seconds}s"
    minutes, sec = divmod(seconds, 60)
    if minutes < 90:
        return f"{minutes}m{sec:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m"


def cmd_status(args: argparse.Namespace) -> int:
    setup_logging()
    cfg = load_config()
    state = load_state()
    accts = selected_accounts(cfg, args.account)
    now = time.time()
    if not accts:
        print("no accounts in config.json")
        return 0
    for acct in accts:
        e = state["accounts"].get(acct["name"])
        print(f"== {acct['name']} <{acct['email']}>")
        if not e:
            print("   no pass recorded yet")
            continue
        if e.get("error"):
            print(f"   last error: {e['error']}  ({e.get('updated_at')})")
        print(
            f"   balance={e.get('balance')}  capability={e.get('claimCapability')}/5  "
            f"ableToClaim={e.get('ableToClaim')}  claims_done={e.get('claims_done', 0)}"
        )
        print(
            f"   spin: ready={e.get('ableToSpin')}  won={e.get('spin_won')}  "
            f"next pass in {fmt_duration(next_due_ts(e, cfg['settings']) - now)}"
        )
        print(f"   updated {e.get('updated_at')}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="AxentHost hourly credit farmer")
    sub = p.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("add", help="add an account to config.json")
    a.add_argument("email")
    a.add_argument("password")
    a.add_argument("--name")
    a.set_defaults(func=cmd_add)

    for name, func, text in (("login", cmd_login, "force a browser login (Turnstile) and cache the token"),
                             ("once", cmd_once, "run one farm pass over the accounts and exit"),
                             ("run", cmd_run, "resident loop: claims/spins whenever something is ready"),
                             ("status", cmd_status, "print cached account state")):
        sp = sub.add_parser(name, help=text)
        sp.add_argument("--account", help="limit to one account name from config.json")
        sp.set_defaults(func=func)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args) or 0)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
