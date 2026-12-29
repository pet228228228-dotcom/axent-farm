# axent-farm — AxentHost credit farmer

Unattended farm for https://app.axenthost.com credits:

- **Hourly claim** (`POST /users/claim`) — gated by Cloudflare Turnstile, so the tool drives your real Chrome
  in a dedicated off-screen profile: it opens `/claim`, lets Turnstile solve, clicks **Claim N credits**, and
  repeats while claim slots are available (up to 5 per hour).
- **Daily spin** (`POST /users/spin`) — no captcha; done straight through the JSON API. Prize lands instantly.
- **Login** — email/password form in the same browser (Turnstile on `/login`), token cached in `accounts/<name>/auth.json`,
  re-login is automatic when the 24 h token expires.
- **Offline operation** — `run` is a resident loop that sleeps until the next refill / wheel cooldown and wakes itself.
  `install_task.ps1` registers it as a Windows scheduled task at logon (`pythonw.exe`, no console window), with
  restart-on-failure. The browser window is created off-screen (`--window-position=-2400,-2400`) and muted.

## Files

| file | purpose |
|---|---|
| `axent_farm.py` | engine + CLI (`add`, `login`, `once`, `run`, `status`) |
| `config.json` | accounts + settings (created by `add`) |
| `state.json` | last known per-account state (balance, capability, cooldowns) |
| `farm.log` | rotating log (2 MB × 3), timestamps + every claim/spin result |
| `accounts/<name>/` | per-account Chrome profile + cached `auth.json` token |
| `install_task.ps1` / `uninstall_task.ps1` | Windows scheduled task install/remove |
| `run_farm.bat` | manual foreground start (Ctrl+C to stop) |
| `config.example.json` | settings reference with defaults |
| `VPS.md` | always-on deployment (PC выключен): home box, Windows VPS, Linux VPS + captcha solver |
| `GITHUB.md` + `.github/workflows/axent-farm.yml` | GitHub Actions offline mode: hourly cron on GitHub runners; free mode = Chrome under Xvfb, optional solver mode |
| `publish_github.py` | one-shot publish: private repo + push + Actions secrets/vars + workflow enable + first run |

## Setup

```powershell
cd C:\Users\pet22\axent-farm
pip install -r requirements.txt          # requests + playwright
python axent_farm.py add you@example.com "your-password" --name main
python axent_farm.py login --account main   # first browser login, solves Turnstile once
python axent_farm.py once  --account main   # dry run: claims what is available + spins
powershell -NoProfile -ExecutionPolicy Bypass -File .\install_task.ps1
```

`add` appends to `config.json`; several accounts are supported (one browser profile each, passes run sequentially).

## Daily driving

```powershell
python axent_farm.py status          # balance, claim slots, spin state, ETA of next pass
python axent_farm.py once            # one pass over all accounts
python axent_farm.py run             # resident loop (what the scheduled task runs)
Get-Content .\farm.log -Tail 30 -Wait
powershell -NoProfile -ExecutionPolicy Bypass -File .\uninstall_task.ps1   # stop + remove task
```

## How the loop schedules itself

- claim slots: **+1 per hour, cap 5** (`claimCapability`), cooldown phase comes from `claimTimeLeft` (same maths as the
  site's "Refill in mm:ss"). At each refill the loop claims every slot the API reports available.
- spin: 24 h cooldown (`spinTimeLeft`, negative = time since last spin); premium accounts may have a shorter wheel cooldown
  and the loop follows whatever `users/spin/informations` reports.
- `ableToClaim: false` (region block) → the account is skipped and re-checked every `region_block_recheck_seconds` (6 h).
- any error → retry in `error_backoff_seconds` (2 min); the loop never dies on a failed pass.

## Settings (config.json → `settings`)

| key | default | meaning |
|---|---|---|
| `browser_channel` | `auto` | `auto` → chrome, then msedge, then bundled chromium; or pin `chrome` / `msedge` / `chromium` |
| `window_position` | `-2400,-2400` | off-screen position of the automation Chrome window (second monitor / virtual desktop area) |
| `window_size` | `1366,900` | viewport of the automation window |
| `claim_limit_per_run` | `10` | safety ceiling of claims per pass (API itself stops at 5/hour) |
| `claim_wait_seconds` | `90` | max wait per claim for Turnstile + the 3 s "Verifying you're human" countdown |
| `login_wait_seconds` | `90` | max wait for Turnstile on the login form |
| `run_max_sleep_seconds` | `300` | loop re-evaluates state at least every 5 min |
| `region_block_recheck_seconds` | `21600` | re-check interval when region-blocked |
| `error_backoff_seconds` | `120` | retry delay after a failed pass |
| `claim_settle_seconds` | `1.5` | pause after a claim before the next page load |
| `solver.provider` | `""` | `""` = browser Turnstile; `capsolver` / `2captcha` = API solver (no browser needed) |
| `solver.api_key` | `""` | key of the chosen solver (only needed for headless/VPS mode, see `VPS.md`) |

## Notes / gotchas

- The automation needs a **desktop session** (headful Chrome): Cloudflare rejects Turnstile in headless Chrome
  ("Verification failed"). The window is positioned off-screen and muted; do not minimise/close it by hand while a pass runs.
- PC is off / no desktop? → `VPS.md`. Short version: the script is a local process, so it only farms while the machine is
  on. Slots keep accruing offline (+1/h, cap 5) and are all claimed on the next pass. For true 24/7 use an always-on old PC,
  a Windows VPS, or a Linux VPS + captcha solver (`settings.solver.provider` = `capsolver` / `2captcha`).
- `accounts/<name>/chrome-profile` is a normal Chrome user-data dir — you can point it at your real Chrome profile only by
  editing the code, not recommended (locks, extensions).
- The site can change its API version; bump `API_VERSION` (currently `7.8.0`) if every request starts returning 426.
- `run` is safe to start twice — the scheduled task uses `MultipleInstances IgnoreNew`; manual `run` + task both running will
  just duplicate passes (no harm, claims are idempotent per slot).
