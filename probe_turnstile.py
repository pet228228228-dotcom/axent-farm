"""Temporary probe: which Camoufox launch variant gets a login Turnstile pass on a CI runner."""
import asyncio
import os
import sys
import time
from pathlib import Path

import axent_farm as af
from camoufox.async_api import AsyncCamoufox

PIN = "MAP *.challenges.cloudflare.com 104.18.95.41, MAP challenges.cloudflare.com 104.18.95.41"
PIN94 = "MAP *.challenges.cloudflare.com 104.18.94.41, MAP challenges.cloudflare.com 104.18.94.41"
LINUX_BASE = ["--no-sandbox", "--disable-dev-shm-usage"]

VARIANTS = [
    {"name": "linux-current-pin95", "os": "linux", "args": LINUX_BASE + ["--host-resolver-rules=" + PIN]},
    {"name": "linux-nopin", "os": "linux", "args": LINUX_BASE},
    {"name": "linux-pin94", "os": "linux", "args": LINUX_BASE + ["--host-resolver-rules=" + PIN94]},
    {"name": "linux-oswin", "os": "windows", "args": LINUX_BASE},
    {"name": "linux-osmac", "os": "macos", "args": LINUX_BASE},
]
WIN_VARIANTS = [
    {"name": "win-default", "os": "windows", "args": []},
    {"name": "win-linux-spoof", "os": "linux", "args": []},
]


async def test_variant(email: str, password: str, v: dict) -> dict:
    name = v["name"]
    t0 = time.time()
    result = {"name": name, "ok": False, "detail": ""}
    shot = Path("debug") / f"probe_{name}.png"
    shot.parent.mkdir(exist_ok=True)
    try:
        async with AsyncCamoufox(
            headless=False,
            humanize=True,
            os=v["os"],
            locale="en-US",
            window=(1366, 900),
            args=v["args"],
        ) as browser:
            ctx = await browser.new_context(viewport={"width": 1366, "height": 900}, locale="en-US")
            try:
                page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                await page.goto(af.WEB_BASE + af.LOGIN_PATH, wait_until="domcontentloaded", timeout=60_000)
                await page.wait_for_timeout(2500)
                await page.wait_for_selector("input[placeholder='Email']", timeout=30_000)
                await page.fill("input[placeholder='Email']", email)
                await page.fill("input[placeholder='Password']", password)
                deadline = time.time() + 45
                enabled = False
                nudged = False
                while time.time() < deadline:
                    cls = await page.get_attribute("button.auth-submit", "class") or ""
                    if "disabled" not in cls:
                        enabled = True
                        break
                    if not nudged:
                        nudged = await af._nudge_turnstile(page)
                    await page.wait_for_timeout(400)
                result["detail"] = f"enabled={enabled} nudged={nudged} waited={time.time()-t0:.1f}s"
                if enabled:
                    async with page.expect_response(
                        lambda r: "/auth/login" in r.url and r.request.method == "POST", timeout=30_000
                    ) as ri:
                        await page.click("button.auth-submit")
                    resp = await ri.value
                    result["detail"] += f" login_http={resp.status}"
                    if resp.status == 200:
                        await page.wait_for_timeout(1000)
                        auth = await af._read_local_auth(page)
                        result["ok"] = bool(auth)
                await page.screenshot(path=str(shot))
            finally:
                await ctx.close()
    except Exception as exc:
        result["detail"] = f"{type(exc).__name__}: {str(exc)[:180]}"
    result["secs"] = round(time.time() - t0, 1)
    return result


async def main():
    email = os.environ["AXENT_EMAIL"]
    password = os.environ["AXENT_PASSWORD"]
    variants = WIN_VARIANTS if sys.platform == "win32" else VARIANTS
    for v in variants:
        r = await test_variant(email, password, v)
        print(f"PROBE {r['name']}: ok={r['ok']} {r['detail']} ({r['secs']}s)", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
