# Мастер-класс и лабораторная работа: развёртывание и настройка OpenClaw с Python-сервисом

[![openclaw.png](https://i.postimg.cc/wxLNdcs2/openclaw.png)](https://postimg.cc/fkWycdCS)

Учебный проект и методический комплект для проведения мастер-класса и лабораторной работы по практическому развёртыванию **OpenClaw** в связке с прикладным **Python MCP-сервисом** — на примере **монитора сайтов/API и инцидентов (`uptime_watch`)**.

## Что входит в комплект

| Материал | Назначение |
|---|---|
| [docs/MASTERCLASS.md](docs/MASTERCLASS.md) | Материалы мастер-класса: что такое OpenClaw, чем он отличается от Claude Code и Codex, что такое MCP, зачем нужен поверх Python и разбор кода |
| [docs/LAB_INSTRUCTION.md](docs/LAB_INSTRUCTION.md) | Пошаговая методическая инструкция для **лабораторной работы**: развёртывание OpenClaw, запуск Python-монитора (офлайн или с реальными HTTP-проверками), Telegram allowlist, `/hooks/agent`, чек-лист безопасности и варианты заданий |
| [python-service/](python-service/) | Универсальный Python-сервис `uptime_watch` на стандартной библиотеке (Python 3.10+, без `pip`-зависимостей): SQLite WAL, HTTP-пробер (офлайн-фикстура + `--live`), loopback Streamable HTTP MCP (`/mcp/readonly` и `/mcp/interactive`), клиент `/hooks/agent` и автотесты |
| [openclaw/](openclaw/) | Шаблон конфига [openclaw.json5.template](openclaw/openclaw.json5.template), системные промпты (`ops-analyst`, `ops-reporter`) и [.env.example](openclaw/.env.example) |
| [deploy/systemd/](deploy/systemd/) | Шаблоны `systemd`-юнитов с изоляцией прав (`ProtectSystem=strict`, `InaccessiblePaths`) для развёртывания на Linux VPS |

## Архитектура связки

```text
[Дежурный / владелец в Telegram DM]
          │  (dmPolicy: allowlist, groupPolicy: disabled)
          ▼
[OpenClaw Gateway] (127.0.0.1:18789, tools.deny: runtime/fs/web/ui/automation)
   ├─ Чат: agent `ops-analyst`   ──POST /mcp/interactive (Bearer)──► [Python: uptime_watch]
   │                                                                  (127.0.0.1:3190)
   └─ Алерты: agent `ops-reporter` (0 tools) ◄──POST /hooks/agent───┘        │
                                                                             ▼
                                                                  [SQLite WAL + Outbox]
```

## Быстрый старт (локальное демо за 30 секунд)

Внешние пакеты Python, интернет и реальные секреты для первого запуска **не требуются**:

```bash
cd python-service

# 1. Сквозной демо-прогон: проверки -> SQLite -> MCP readonly/interactive -> OpenClaw hook mock
python -m uptime_watch.cli demo

# 2. Запуск автотестов (loopback, живой HTTP-пробер, 401/-32003, maintenance, untrustedExternalText, hooks)
python -m unittest discover -s tests -v
```

> Пошаговая инструкция по установке OpenClaw и подключению Telegram-бота находится в [docs/LAB_INSTRUCTION.md](docs/LAB_INSTRUCTION.md).
