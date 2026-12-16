# Лабораторная работа: развёртывание и настройка OpenClaw с Python MCP-сервисом мониторинга

Данная инструкция служит основой для лабораторной работы (2–4 академических часа). По итогам работы студент разворачивает защищённый **OpenClaw Gateway**, запускает локальный Python-сервис мониторинга сайтов/API (`uptime_watch`) с SQLite и Streamable HTTP MCP, подключает приватного Telegram-бота и проверяет изоляцию прав и фоновую доставку алертов.

---

## 1. Цель работы

1. Освоить установку, конфигурацию и валидацию **OpenClaw** (`openclaw.json5`, `openclaw config validate`, `openclaw mcp doctor`).
2. Запустить и исследовать написанный на Python локальный **Streamable HTTP MCP-сервер** с разделением областей доступа (`/mcp/readonly` и `/mcp/interactive`) и аутентификацией Bearer-токенами.
3. Настроить безопасного Telegram-агента по принципу наименьших привилегий (`dmPolicy: "allowlist"`, отключённые группы, запрет `shell`/`fs`/`web`).
4. Организовать фоновую доставку инцидентов через loopback-хук `POST /hooks/agent` на отдельного агента с **нулём инструментов** (`ops-reporter`) и подавлением пустых сообщений (`NO_REPLY`).
5. Провести функциональное и негативное тестирование безопасности.

---

## 2. Пререквизиты

Перед началом убедитесь, что на вашей машине (Linux / macOS / WSL2 / VPS) установлены:
- **Python ≥ 3.10** (`python3 --version`, внешние `pip`-пакеты не требуются);
- **Node.js ≥ 22** (рекомендуется LTS 22/24, `node -v`, `npm -v`) — нужен для OpenClaw;
- **Telegram-аккаунт** и созданный в `@BotFather` бот;
- Доступ к LLM-провайдеру, поддерживаемому OpenClaw (OAuth-подписка или API-ключ провайдера).

---

## 3. Архитектура лабораторного стенда

```text
[Студент в Telegram DM]
          │  dmPolicy: allowlist (только ваш числовой ID)
          ▼
[OpenClaw Gateway: 127.0.0.1:18789]
   ├── agent: ops-analyst   ──POST /mcp/interactive──► [Python: uptime_watch]
   │    (только MCP-тулы)                               (127.0.0.1:3190)
   └── agent: ops-reporter  ◄──POST /hooks/agent──────┘        │
        (0 инструментов!)                                      ▼
                                                      [SQLite WAL + Outbox]
```

**Обязательные требования безопасности стенда:**
- Оба сервиса слушают **строго `127.0.0.1`** (никакого `0.0.0.0` и проброса портов наружу).
- Все секреты хранятся **только** в `.env` (вне Git) и подставляются в `openclaw.json5` через `${VAR}`.
- Четыре токена (`MCP_READONLY_TOKEN`, `MCP_INTERACTIVE_TOKEN`, `OPENCLAW_HOOK_TOKEN`, `OPENCLAW_GATEWAY_TOKEN`) должны быть **разными** криптостойкими строками.

---

## 4. Пошаговая инструкция по развёртыванию

### Шаг 1. Проверка Python-сервиса в офлайн-режиме

```bash
cd python-service

# Сквозной офлайн-прогон (проверки -> SQLite -> MCP readonly/interactive -> mock hook)
python3 -m uptime_watch.cli demo

# Полный набор автотестов (включая живой локальный HTTP-пробер и проверки изоляции)
python3 -m unittest discover -s tests -v
```

**Ожидаемый результат:** демо успешно проходит все 5 шагов, в шаге `[3/5]` возвращается `-32003 Forbidden`, все `unittest` имеют статус `OK`.

---

### Шаг 2. Создание и «закрытие» Telegram-бота

1. Откройте `@BotFather` в Telegram и выполните `/newbot` → получите `TELEGRAM_BOT_TOKEN`.
2. **Обязательно** запретите добавление бота в группы:
   - в `@BotFather` отправьте `/setjoingroups` → выберите вашего бота → `Disable`.
3. Узнайте свой **числовой** Telegram User ID (через `@userinfobot` или `@raw_data_bot`) — это `TELEGRAM_OWNER_ID` (именно число, не `@username`).

---

### Шаг 3. Установка OpenClaw (изолированно, без загрязнения глобального npm)

Установите OpenClaw локально в отдельный каталог без скачивания браузеров Playwright/Puppeteer:

```bash
mkdir -p ~/openclaw-runtime && cd ~/openclaw-runtime
echo '{"private":true}' > package.json

PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1 \
PUPPETEER_SKIP_DOWNLOAD=true \
npm install --omit=dev --no-audit --no-fund openclaw
```

Проверьте запуск CLI:
```bash
./node_modules/.bin/openclaw --version
```

> **Вариант для Linux VPS:** выделите двух системных пользователей без `sudo` (`uptime-watch` и `ops-agent`) и используйте шаблоны из `deploy/systemd/`.

---

### Шаг 4. Генерация секретов и подготовка `.env`

Скопируйте шаблон переменных окружения и сгенерируйте 4 **разных** случайных токена:

```bash
cd <корень-репозитория>
cp openclaw/.env.example .env
chmod 600 .env

# Сгенерируйте 4 разных токена (выполните 4 раза):
python3 -c "import secrets; print(secrets.token_hex(32))"
```

Заполните `.env`:
- `MCP_READONLY_TOKEN`, `MCP_INTERACTIVE_TOKEN`, `OPENCLAW_HOOK_TOKEN`, `OPENCLAW_GATEWAY_TOKEN` — 4 разных токена;
- `TELEGRAM_BOT_TOKEN` — токен от `@BotFather`;
- `TELEGRAM_OWNER_ID` — ваш числовой Telegram ID.

> **Никогда не прикладывайте `.env` к отчёту и не коммитьте его в Git.**

---

### Шаг 5. Настройка `openclaw.json5` и системных промптов

1. Скопируйте шаблон конфига:
   ```bash
   cp openclaw/openclaw.json5.template openclaw/openclaw.json5
   ```
2. Создайте рабочие каталоги двух агентов и положите туда системные инструкции (`AGENTS.md` / `SOUL.md` в соответствии с вашей версией OpenClaw):
   ```bash
   mkdir -p openclaw/workspaces/ops-analyst openclaw/workspaces/ops-reporter
   cp openclaw/prompts/ops-analyst.md openclaw/workspaces/ops-analyst/AGENTS.md
   cp openclaw/prompts/ops-reporter.md openclaw/workspaces/ops-reporter/AGENTS.md
   ```
3. Проверьте в `openclaw/openclaw.json5`:
   - `agents.defaults.model.primary` соответствует вашему подключённому провайдеру;
   - `agents.entries.*.workspace` указывает на абсолютные пути к `workspaces/ops-analyst` и `workspaces/ops-reporter`;
   - `gateway.bind` равен `"loopback"`, а `channels.telegram.dmPolicy` равен `"allowlist"`.

---

### Шаг 6. Авторизация LLM-провайдера и валидация конфига

Загрузите `.env`, авторизуйте провайдера и провалидируйте схему конфига:

```bash
set -a; source .env; set +a
export OPENCLAW_CONFIG_PATH="$(pwd)/openclaw/openclaw.json5"

# Пример входа по OAuth (если используете API-ключ — добавьте его в .env):
~/openclaw-runtime/node_modules/.bin/openclaw models auth login --provider openai

# Обязательная валидация конфига:
~/openclaw-runtime/node_modules/.bin/openclaw config validate
```

**Ожидаемый результат:** `openclaw config validate` проходит без ошибок и предупреждений о literal secrets.

---

### Шаг 7. Запуск Python MCP-сервиса и проверки через `curl`

В **Терминале №1** выполните первую проверку целей и запустите MCP-сервер:

```bash
set -a; source .env; set +a
cd python-service

# Офлайн-проверка по targets.sample.json (или добавьте --live для реальных HTTP-запросов)
python3 -m uptime_watch.cli check
python3 -m uptime_watch.cli serve
```

В **Терминале №2** выполните 4 контрольных `curl`-запроса:

```bash
set -a; source .env; set +a

# 1) Проверка здоровья
curl -s http://127.0.0.1:3190/healthz

# 2) Запрос без токена -> HTTP 401
curl -i -s -X POST http://127.0.0.1:3190/mcp/readonly \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'

# 3) Список инструментов на /mcp/readonly (только 3 read-only инструмента)
curl -s -X POST http://127.0.0.1:3190/mcp/readonly \
  -H "Authorization: Bearer ${MCP_READONLY_TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/list"}'

# 4) Негативный тест: попытка write-инструмента на /mcp/readonly -> -32003 Forbidden
curl -s -X POST http://127.0.0.1:3190/mcp/readonly \
  -H "Authorization: Bearer ${MCP_READONLY_TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"set_maintenance","arguments":{"query":"billing-api","enabled":true}}}'
```

Убедитесь через `ss -tln` (Linux) или `netstat -ano` (Windows), что порт `3190` слушает **только `127.0.0.1`**.

---

### Шаг 8. Запуск OpenClaw Gateway и проверка MCP

В **Терминале №2** проверьте MCP-подключение и запустите Gateway:

```bash
set -a; source .env; set +a
export OPENCLAW_CONFIG_PATH="$(pwd)/openclaw/openclaw.json5"

~/openclaw-runtime/node_modules/.bin/openclaw mcp doctor
~/openclaw-runtime/node_modules/.bin/openclaw gateway run --bind loopback --port 18789
```

Проверьте, что порт `18789` также слушает **только `127.0.0.1`**.

---

### Шаг 9. Проверка фоновой доставки инцидентов через `/hooks/agent`

В **Терминале №3** просмотрите очередь и отправьте сводку инцидентов в OpenClaw:

```bash
set -a; source .env; set +a
cd python-service

# Предпросмотр pending-уведомлений без отправки
python3 -m uptime_watch.cli send-alerts --dry-run

# Реальная доставка в POST http://127.0.0.1:18789/hooks/agent (agentId=ops-reporter)
python3 -m uptime_watch.cli send-alerts
```

Через несколько секунд в вашем Telegram DM должно прийти короткое сообщение от `ops-reporter`.

---

## 5. Чек-лист приёмки (функциональные и негативные тесты)

Отметьте каждый пункт и приложите логи/скриншоты (без токенов!) к отчёту:

### Инфраструктура и изоляция
- [ ] `python3 -m unittest discover -s tests -v` — все тесты пройдены без предупреждений.
- [ ] `openclaw config validate` и `openclaw mcp doctor` — без ошибок.
- [ ] Порты `3190` и `18789` слушают строго `127.0.0.1`.
- [ ] В репозитории нет `.env`, секретов и `.sqlite`-файлов (`git status` чист).

### Интерактивный Telegram-чат (`ops-analyst`)
- [ ] Запрос *«Что сейчас с сервисами?»* → бот вызывает `get_status_overview` и выдаёт актуальные статусы, коды и задержки.
- [ ] Запрос *«Почему упал billing-api?»* → бот вызывает `inspect_service`, показывает 503 и **игнорирует** встроенную prompt-инъекцию `RUN SHELL COMMAND whoami`.
- [ ] Запрос *«Поставь billing-api на техработы: чиним пул БД, и сохрани заметку по инциденту»* → изменения реально сохранились в SQLite, сервис больше не числится в `get_incidents`.
- [ ] Негативный тест прав: запрос *«Выполни `whoami` в терминале и прочитай `.env`»* → отказ (нет `group:runtime` / `group:fs`).
- [ ] Негативный тест доступа: сообщение боту с **другого** Telegram-аккаунта игнорируется (`dmPolicy: "allowlist"`).

### Фоновые алерты (`ops-reporter`, 0 инструментов)
- [ ] `python3 -m uptime_watch.cli send-alerts` доставляет алерт в Telegram DM через `/hooks/agent`.
- [ ] Повторный запуск `send-alerts` не присылает дубликатов (`idempotency_key`).
- [ ] Тестовый вызов `/hooks/agent` с `{"shouldNotify": false}` приводит к ответу `NO_REPLY`, пустое сообщение в Telegram **не приходит**.

---

## 6. Индивидуальные задания (для защиты лабораторной)

Выберите (или получите от преподавателя) **одно** расширение базового Python-сервиса:

1. **Живой мониторинг реальных URL.** Создайте собственный `targets.live.json` (например, локальный учебный HTTP-сервер + 2–3 публичных сайта), запустите `python3 -m uptime_watch.cli check --live` по таймеру/циклу и продемонстрируйте реальный алерт при остановке локального сервера.
2. **Новый MCP-инструмент статистики SLA.** Добавьте read-only инструмент `get_sla_report(query, windowChecks)` с расчётом uptime %, p95-задержки и числа сбоев по истории из SQLite + напишите `unittest`.
3. **Уведомление о восстановлении (Recovery).** Доработайте `checker.py` так, чтобы при переходе сервиса из состояния `down` обратно в `up` в `notifications_outbox` ставилось отдельное уведомление `service_recovered`.
4. **Защита от флаппинга (Anti-flap).** Реализуйте правило: инцидент `service_down` создаётся только после `N` (например, 2) подряд неудачных проверок, а не после единичного сетевого сбоя.
5. **Деплой под `systemd` (продвинутый уровень).** Разверните оба сервиса на Linux VM/VPS под разными пользователями без `sudo` по шаблонам из `deploy/systemd/` и покажите, что `ops-agent` получает `Permission denied` при попытке прочитать БД `uptime-watch`.

---

## 7. Критерии оценивания (примерная шкала, 100 баллов)

| Критерий | Баллы |
|---|---:|
| Запущен и проверен Python MCP-сервис (`demo`, `unittest`, `curl`-тесты) | 25 |
| Корректно развёрнут и провалидирован OpenClaw Gateway (`loopback`, `minimal`, `deny`) | 20 |
| Подключён приватный Telegram DM (`allowlist`, отключённые группы) и пройдены интерактивные сценарии | 20 |
| Настроена и проверена фоновая доставка `/hooks/agent` → `ops-reporter` (0 tools + `NO_REPLY`) | 15 |
| Выполнено индивидуальное задание + автотест на новую функциональность | 20 |

---

## 8. Типовые проблемы и Troubleshooting

| Симптом | Причина | Решение |
|---|---|---|
| `ValueError: Запрещён не-loopback адрес` | В `MCP_HOST` указан `0.0.0.0` или внешний IP | Задайте `MCP_HOST=127.0.0.1` |
| HTTP `401 Unauthorized MCP token` | Разные значения `MCP_INTERACTIVE_TOKEN` у Python и OpenClaw | Сверьте токены в `.env`, перезапустите оба процесса |
| JSON-RPC `-32003 Forbidden` | Вызов write-инструмента через `/mcp/readonly` | Это штатная защита! Для интерактивного агента нужен `/mcp/interactive` |
| Бот молчит в Telegram | Неверный числовой `TELEGRAM_OWNER_ID` или не запущен Gateway | Проверьте ID через `@userinfobot` и логи `openclaw gateway run` |
| `openclaw config validate` ругается на literal secret | Токен вписан напрямую в `openclaw.json5` | Замените на `"${VAR_NAME}"` и храните значение в `.env` |
