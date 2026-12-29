# GitHub Actions — фарм без включённого ПК

Работает на серверах GitHub круглосуточно. Твой ПК выключен — кредиты капают.

Два режима, оба **бесплатные**:

- **Free (по умолчанию, без солвера)** — если секрет `CAPSOLVER_KEY` не задан, workflow ставит
  **Camoufox** (anti-detect Firefox) и гоняет его под Xvfb на бегуне (`xvfb-run ... python axent_farm.py once`).
  Turnstile на датацентровом IP GitHub показывает интерактивный чекбокс — Camoufox его проходит
  (проверено: логин + 5/5 клеймов за один проход). Нужны только `AXENT_EMAIL` + `AXENT_PASSWORD`
  и бесплатные Actions-минуты публичного репозитория.
- **Solver (опционально)** — если задать `CAPSOLVER_KEY`, workflow идёт по API через capsolver/2captcha,
  без браузера (~$0.5–1/мес).

Файл workflow: `.github/workflows/axent-farm.yml`.

## Как устроено: самопродлевающаяся цепочка

Публичный репозиторий даёт бесплатные стандартные раннеры GitHub без лимита минут, поэтому
workflow не запускает отдельный короткий job каждый час, а работает длинным job'ом и сам
запускает следующий:

1. Job `farm` живёт до ~5 часов (`timeout-minutes: 350`). Внутри цикл из **6 проходов с шагом 1 час**:
   проход 0 сразу, затем `sleep 3600`, проход 1, и т.д.
2. Каждый проход: `python axent_farm.py once --account main` под
   `xvfb-run -a -s "-screen 0 1400x1000x24"` (или без Xvfb в solver-режиме). Спин — если прошли
   24 часа; затем все доступные клеймы (до 5 накопленных слотов). Если слотов нет — браузер не
   поднимается вовсе, проход занимает секунды.
3. После каждого прохода job коммитит только `state.json` и `farm.log` (плюс `git pull --rebase`
   и `git push`, 3 попытки). `accounts/main/auth.json` и `debug/` **никогда не коммитятся**:
   токен живёт в файловой системе бегуна все 6 проходов, поэтому логин через Camoufox нужен
   один раз на ~5-часовой job, а не каждый час.
4. В конце job шаг `dispatch next loop` дёргает GitHub API
   `POST /repos/{owner}/{repo}/actions/workflows/axent-farm.yml/dispatches` с `{"ref":"main"}`
   (токен `GITHUB_TOKEN` с правом `actions: write`). Пока текущий job спит/работает, следующий
   запуск висит в очереди; `concurrency: axent-farm` (`cancel-in-progress: false`) не даёт двум
   цепочкам идти одновременно.
5. `schedule: cron "17 * * * *"` — резервный триггер: если цепочка оборвалась (job упал/отменён),
   GitHub в течение часа запустит новый job, и цепочка продолжится. Вручную тоже можно нажать
   **Run workflow**.
6. Шаг `cache camoufox browser` кэширует `~/.cache/camoucat` и `~/.cache/camoufox`. Шаг `deps`
   ставит `requests`; без `CAPSOLVER_KEY` дополнительно `camoufox[geoip]`, библиотеки Firefox
   (`libgtk-3-0 libx11-xcb1 libasound2t64 libdbus-glib-1-2 xvfb`) и `python -m camoufox fetch`
   с `GITHUB_TOKEN` в окружении (иначе анонимный лимит api.github.com 60/ч на общий IP бегунов
   даёт 403 до начала фарма).
7. Шаг `build config from secrets` собирает `config.json` из секретов (`AXENT_EMAIL`,
   `AXENT_PASSWORD`; `CAPSOLVER_KEY` + опциональная переменная `SOLVER_PROVIDER` =
   `capsolver` | `2captcha` включают solver-режим).

## Важно про публичный репозиторий

- Код и workflow видны всем, но **секреты (`AXENT_EMAIL`, `AXENT_PASSWORD`, `CAPSOLVER_KEY`)
  остаются в GitHub Secrets** и в публичный репозиторий/логи не попадают. Не коммить `config.json`,
  `accounts/`, `debug/`, `tools/` — они в `.gitignore`.
- В публичном репо стандартные раннеры GitHub бесплатны без лимита 2000 минут/мес (у приватного
  репо бесплатный лимит 2000 минут/мес, которых на круглосуточный фарм не хватает).
- `accounts/main/auth.json` и старые коммиты с токеном/email удалены из истории репозитория;
  не возвращай их в git. После любого подозрения на утечку пароля/токена меняй пароль и
  пересоздавай PAT.
- Форки репозитория не получают секреты, но если репозиторий станет не нужен — лучше удалить
  или сделать приватным (тогда круглосуточная цепочка перестанет быть бесплатной).

## Настройка

### Автоматически — `publish_github.py` (репо, пуш, секреты, первый запуск)

1. Сделай PAT: GitHub → Settings → Developer settings → Personal access tokens (classic) → Generate new token →
   галки `repo` + `workflow`. (Либо fine-grained: Administration RW, Contents RW, Workflows RW, Secrets RW, Variables RW.)
2. Одна команда — **бесплатный режим** (без солвера):
   ```powershell
   cd C:\Users\pet22\axent-farm
   python publish_github.py --token ghp_... --repo axent-farm `
       --email "твой@email" --password "пароль-от-axenthost"
   ```
   Или с солвером (добавить `--solver-key "CAP-..."`):
   ```powershell
   python publish_github.py --token ghp_... --repo axent-farm `
       --email "твой@email" --password "пароль-от-axenthost" --solver-key "CAP-..."
   ```
   Скрипт сам: создаёт **публичный** репо → пушит `main` → ставит секреты `AXENT_EMAIL`,
   `AXENT_PASSWORD`, `CAPSOLVER_KEY` и переменную `SOLVER_PROVIDER` (по умолчанию `capsolver`) →
   включает workflow → запускает первый прогон (`workflow_dispatch`). Токен никуда не пишется,
   живёт только в памяти процесса. Токен в командной строке остаётся в истории PowerShell — после
   публикации его можно отозвать.

### Вручную

1. Создай **публичный** репозиторий на GitHub (для бесплатных Actions-минут без лимита).
2. Запушь папку `C:\Users\pet22\axent-farm` (`.gitignore` прячет `config.json`, `state.json`,
   `farm.log`, `accounts/`, `debug/`, `tools/`; `state.json` и `farm.log` бот потом коммитит
   силой, но `accounts/main/auth.json` в трек не попадает):
   ```powershell
   cd C:\Users\pet22\axent-farm
   git init
   git add .
   git commit -m "axent farm"
   git branch -M main
   git remote add origin https://github.com/<ТВОЙ_НИК>/axent-farm.git
   git push -u origin main
   ```
3. В репо: **Settings → Secrets and variables → Actions**
   - Secrets: `AXENT_EMAIL`, `AXENT_PASSWORD` (для solver-режима ещё `CAPSOLVER_KEY`)
   - (опц.) Variables: `SOLVER_PROVIDER` = `capsolver` (по умолчанию) или `2captcha`
4. Вкладка **Actions** → включить workflows (если GitHub спросит) → `axent-farm` → **Run workflow**.
   В логе первого прохода должно быть:
   ```
   main: browser login ok (token expires ...)
   main: 5 claim(s) available, opening browser for Turnstile
   main: claim 1/5 accepted
   ...
   main: balance=..., claim capability=..., spin ready=...
   ```
   и бот закоммитит `state.json` и `farm.log`. Дальше job спит до следующего часового прохода,
   затем сам запускает следующий 5-часовой job.

## Что сколько стоит / лимиты

- **Публичный репо**: стандартные GitHub-hosted раннеры для публичных репозиториев бесплатны,
  лимит 2000 минут/мес не применяется. Один job ≈ 5 ч 5 мин, в сутки ≈ 1 job + резервные
  schedule-запуски (последние либо встают в очередь, либо ничего не делают).
- **Приватный репо (если всё же приватный)**: 2000 бесплатных минут/мес; один короткий запуск
  ≈ 2–2.5 мин, каждый час ≈ 1450–1800 мин/мес, впритык. Длинная 5-часовая цепочка съест 2000
  минут за ~13 дней — для приватного репо используй внешний cron и один проход на запуск.
- **Free-режим (без солвера)**: $0. Camoufox под Xvfb на бегуне, браузер поднимается только когда
  есть слот или спин.
- **Solver-режим**: ~1 решение Turnstile на клейм (24/сутки) + 1 логин в сутки. При цене capsolver
  ~$0.8–1.0 за 1000 Anti-Turnstile решений это ≈ $0.02–0.03/сутки, меньше $1/мес.
- Коммит бота каждый час = активность репо → GitHub не отключает scheduled workflow за 60 дней простоя.
- `concurrency: axent-farm` не даёт двум запускам столкнуться при коммите состояния.
- Workflow можно запускать и вручную (`Run workflow`) — удобно для проверки.

## Если цепочка оборвалась

- Просто нажми **Run workflow** вручную — новый 5-часовой job запустит следующего сам.
- Или подожди `schedule` — cron `17 * * * *` поднимет job в течение часа.
- Для 100% страховки можно завести бесплатный внешний cron (например cron-job.org), который
  каждый час дёргает GitHub API:
  - URL: `https://api.github.com/repos/<owner>/axent-farm/actions/workflows/axent-farm.yml/dispatches`
  - метод: `POST`, тело: `{"ref":"main"}`
  - заголовки: `Authorization: Bearer <fine-grained PAT>`, `Accept: application/vnd.github+json`
  - токену хватит прав `Actions: Read and write` + `Metadata: Read` только на этот репозиторий.
  - при активной цепочке лишние dispatch просто встают в очередь/схлопываются concurrency-группой.

## Free-режим — что именно происходит

1. `deps` видит, что `CAPSOLVER_KEY` пуст → ставит `camoufox[geoip]` + Firefox-библиотеки, качает бинарь.
2. `build config` пишет `browser_engine: "camoufox"`, таймауты `login_wait_seconds`/`claim_wait_seconds` = 120.
3. `farm loop` → `xvfb-run -a -s "-screen 0 1400x1000x24" python axent_farm.py once --account main`.
4. `axent_farm` видит `browser_engine: "camoufox"` → `_open_browser` поднимает **non-persistent** Camoufox
   (`AsyncCamoufox(headless=False, humanize=True, window=(1366,900), ...)`, под Linux с
   `--no-sandbox --disable-dev-shm-usage --host-resolver-rules=MAP *.challenges.cloudflare.com 104.18.95.41`).
   Persistent-профиль не используется: он зависает в Juggler.
5. Логин сохраняет токен в `accounts/main/auth.json` (локально на бегуне). Перед клеймами
   `_browser_claim_async` заново засевает `localStorage.auth` из `auth.json` в свежий контекст.
   На следующих часовых проходах этого же job токен переиспользуется.
6. В циклах ожидания Turnstile `_nudge_turnstile` один раз кликает чекбокс (координаты из bbox iframe
   `challenges.cloudflare.com`); повторный клик сбрасывает «Verifying...».
7. На Linux-ветке Chromium-движка `_launch_kwargs` добавляет `--no-sandbox --disable-dev-shm-usage --disable-gpu`
   и тот же `--host-resolver-rules` (нужен, т.к. helper-хосты Cloudflare бывают AAAA-only).

## Если что-то не так

- `login: Turnstile never enabled the Sign In button` → смотри `debug/login_wait_main.png` (не коммитится; ищи в логах/артефактах).
- `solver-failed: ...` в логе → проверь ключ/баланс солвера (секрет `CAPSOLVER_KEY`).
- `state push failed` → конфликт с ручным коммитом; job попробует ещё 2 раза, состояние останется на бегуне до следующего прохода.
- `dispatch next loop: HTTP 403/404` → проверь `permissions: actions: write` и что workflow включён; резервный `schedule` всё равно поднимет job.
- Лог всегда виден в Actions → последний run → `log excerpt` (tail -40 farm.log) и `farm loop` (по строкам `=== pass ... ===`).
