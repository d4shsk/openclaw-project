"""Загрузка и валидация конфигурации сервиса из переменных окружения."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

ALLOWED_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def ensure_loopback_host(host: str, label: str = "host") -> str:
    """Разрешаем биндиться и отправлять хуки строго на loopback (127.0.0.1 / localhost / ::1)."""
    normalized = host.strip().lower()
    if normalized not in ALLOWED_LOOPBACK_HOSTS:
        raise ValueError(
            f"Запрещён не-loopback адрес для {label}: {host!r}. "
            f"Разрешены только: {', '.join(sorted(ALLOWED_LOOPBACK_HOSTS))}."
        )
    return normalized


def ensure_loopback_url(url: str, label: str = "URL") -> str:
    """Проверяет, что HTTP-URL указывает только на локальный loopback-интерфейс."""
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError(f"Некорректный {label}: {url!r}")
    ensure_loopback_host(parsed.hostname, label=label)
    return url


@dataclass(frozen=True)
class ServiceConfig:
    host: str
    port: int
    db_path: Path
    targets_path: Path
    readonly_token: str
    interactive_token: str
    openclaw_hook_url: str
    openclaw_hook_token: str
    telegram_owner_id: str
    reporter_agent_id: str = "ops-reporter"

    @classmethod
    def from_env(cls, base_dir: Path | None = None) -> "ServiceConfig":
        root = base_dir or Path(__file__).resolve().parent.parent
        host = ensure_loopback_host(os.getenv("MCP_HOST", "127.0.0.1"), label="MCP_HOST")
        port = int(os.getenv("MCP_PORT", "3190"))
        db_path = Path(os.getenv("DB_PATH", str(root / "data" / "uptime_watch.sqlite")))
        targets_path = Path(os.getenv("TARGETS_PATH", str(root / "data" / "targets.sample.json")))

        readonly_token = os.getenv("MCP_READONLY_TOKEN", "").strip()
        interactive_token = os.getenv("MCP_INTERACTIVE_TOKEN", "").strip()

        hook_url = ensure_loopback_url(
            os.getenv("OPENCLAW_HOOK_URL", "http://127.0.0.1:18789/hooks/agent"),
            label="OPENCLAW_HOOK_URL",
        )
        hook_token = os.getenv("OPENCLAW_HOOK_TOKEN", "").strip()
        telegram_owner_id = os.getenv("TELEGRAM_OWNER_ID", "").strip()
        reporter_agent_id = os.getenv("OPENCLAW_REPORTER_AGENT_ID", "ops-reporter").strip()

        return cls(
            host=host,
            port=port,
            db_path=db_path,
            targets_path=targets_path,
            readonly_token=readonly_token,
            interactive_token=interactive_token,
            openclaw_hook_url=hook_url,
            openclaw_hook_token=hook_token,
            telegram_owner_id=telegram_owner_id,
            reporter_agent_id=reporter_agent_id,
        )
