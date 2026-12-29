# Always-on deployment (когда комп выключен)

Локальный скрипт — это процесс на машине. Выключил машину → процесс умер. Чтобы кредиты капали,
пока твой ПК выключен, ферма должна жить на чём-то, что включено 24/7: старый ПК/ноутбук, mini-PC или VPS.
Пока ферма спит, слоты не сгорают: `claimCapability` копится **+1/час до 5**, после включения `once`/`run`
забирает все накопленные слоты за один проход (проверено: 4 слота подряд за ~36 секунд). Спин просто ждёт
своего кулдауна 24ч.

## Вариант A — старый ПК / ноутбук / mini-PC дома (лучший вариант)

Домашний IP — тот же, на котором Turnstile уже проходит. Делается один раз:

1. Скопируй папку `C:\Users\pet22\axent-farm` целиком (вместе с `accounts\<name>\chrome-profile` — тогда логин
   не нужен, профиль уже авторизован).
2. `pip install -r requirements.txt` и один раз `python -m playwright install chrome` (если Chrome не стоит).
3. Настрой автологин Windows (`netplwiz` → снять «Требовать ввод имени пользователя»; либо
   `reg add "HKLM\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon" /v AutoAdminLogon /t REG_SZ /d 1 /f` +
   `DefaultUserName` + `DefaultPassword`).
4. Отключи сон: `powercfg /change standby-timeout-ac 0` и `powercfg /change hibernate-timeout-ac 0`.
   Экран можно гасить (`monitor-timeout-ac 10`) — процессам это не мешает.
5. `powershell -NoProfile -ExecutionPolicy Bypass -File .\install_task.ps1` — задача `AxentFarm` поднимается
   при входе в систему, сама себя перезапускает при сбое.

## Вариант B — Windows VPS (RDP) или удалённый ПК

1. Любой Windows Server 2019+ / Windows 11 VPS, 2 ГБ RAM хватает (Chrome + python).
2. Скопируй папку, поставь зависимости, `python axent_farm.py login --account <name>` (первый вход),
   `install_task.ps1` для автозапуска.
3. Включи автологин тем же способом, что в варианте A, чтобы после ребута сессия поднималась сама.
4. **RDP-выход — только «Disconnect» (крестик), не «Sign out».** При sign out все процессы сессии
   завершаются, включая ферму. После disconnect сессия остаётся живой и задача работает.
5. IP датацентра Cloudflare иногда метит как «подозрительный» → Turnstile может попросить чекбокс.
   Если это случится (`claim-timeout` / `no claim landed` в `farm.log`) — переходи на вариант C.

## Вариант C — дешёвый Linux VPS без десктопа + captcha-solver (API-only)

Браузер не нужен вообще: Turnstile решает платный сервис (capsolver / 2captcha), ферма отправляет
полученный токен в `POST /users/claim` и `POST /auth/login` напрямую. Работает на любой Ubuntu-коробке
за $3–5/мес, ничего с GUI не надо.

1. Конфиг (`config.json` → `settings`):
   ```json
   "solver": { "provider": "capsolver", "api_key": "CAP-XXXXXXXX" }
   ```
   (`"provider": "2captcha"` тоже поддержан). Пустой `provider`/`api_key` = обычный браузерный режим.
2. Зависимости: только `pip install requests` — playwright не нужен.
3. Первый логин: `python3 axent_farm.py login --account main` (по умолчанию возьмёт солвер).
4. Автозапуск — systemd, `/etc/systemd/system/axent-farm.service`:
   ```ini
   [Unit]
   Description=AxentHost credit farmer
   After=network-online.target
   Wants=network-online.target

   [Service]
   WorkingDirectory=/opt/axent-farm
   ExecStart=/usr/bin/python3 /opt/axent-farm/axent_farm.py run
   Restart=always
   RestartSec=30

   [Install]
   WantedBy=multi-user.target
   ```
   ```bash
   sudo systemctl daemon-reload && sudo systemctl enable --now axent-farm
   journalctl -u axent-farm -f        # лог
   ```
5. Цена: ~120 клеймов в сутки максимум (5/час × 24) + 1 логин — это центы в месяц у любого солвера.
6. Если солвер вернул ошибку — в `farm.log` будет `solver-failed: ...`, аккаунт уйдёт в бэкофф 2 мин и попробует снова.
   Логин при недоступном солвере падает обратно на браузер (на Windows с десктопом сработает, на Linux VPS — нет).

## Что реально проверено

- Браузерный режим (варианты A/B) — прогнан живьём на этом ПК: логин, 4 клейма подряд, спин, баланс 18.
- Solver-режим (вариант C) — код под актуальные API capsolver (`AntiTurnstileTaskProxyLess`) и 2captcha
  (`TurnstileTaskProxyless`) с action `claim`/`login`; живьём без API-ключа не запускался. Первый запуск
  с ключом — `python axent_farm.py login`, ошибки видны в логе сразу.
