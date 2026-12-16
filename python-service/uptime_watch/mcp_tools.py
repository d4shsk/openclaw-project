"""Типизированный реестр MCP-инструментов с жёстким разделением /mcp/readonly и /mcp/interactive."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from .checker import evaluate_incidents
from .store import MonitorStore, format_msk, utc_now_iso


class McpToolError(Exception):
    def __init__(self, message: str, rpc_code: int = -32000) -> None:
        super().__init__(message)
        self.rpc_code = rpc_code


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    scope: str  # "readonly" | "interactive"
    input_schema: dict[str, Any]
    handler: Callable[[dict[str, Any]], dict[str, Any]]


class McpToolRegistry:
    """Предоставляет агенту только узкие типизированные инструменты и контролирует scope."""

    def __init__(self, store: MonitorStore) -> None:
        self.store = store
        self._tools: dict[str, ToolSpec] = {}
        self._register_defaults()

    def _register(self, spec: ToolSpec) -> None:
        self._tools[spec.name] = spec

    def list_tools(self, scope: str) -> list[dict[str, Any]]:
        allowed_scopes = {"readonly"} if scope == "readonly" else {"readonly", "interactive"}
        return [
            {
                "name": t.name,
                "description": t.description,
                "inputSchema": t.input_schema,
            }
            for t in self._tools.values()
            if t.scope in allowed_scopes
        ]

    def call_tool(self, name: str, arguments: dict[str, Any], *, scope: str) -> dict[str, Any]:
        spec = self._tools.get(name)
        if spec is None:
            raise McpToolError(f"Инструмент не найден: {name}", rpc_code=-32601)
        if scope == "readonly" and spec.scope != "readonly":
            raise McpToolError(
                f"Forbidden: инструмент {name!r} запрещён на /mcp/readonly (требуется /mcp/interactive).",
                rpc_code=-32003,
            )
        return spec.handler(arguments or {})

    def _register_defaults(self) -> None:
        self._register(
            ToolSpec(
                name="get_status_overview",
                description="Сводка по всем отслеживаемым сервисам: статус (up/down/degraded/maintenance), HTTP-код, задержка, активные инциденты и последние заметки.",
                scope="readonly",
                input_schema={"type": "object", "properties": {}, "additionalProperties": False},
                handler=self._tool_get_status_overview,
            )
        )
        self._register(
            ToolSpec(
                name="inspect_service",
                description="Подробный разбор одного сервиса: история проверок, uptime %, тексты ошибок (с пометкой untrustedExternalText) и заметки по инцидентам.",
                scope="readonly",
                input_schema={
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "ID или часть названия сервиса (например, 'billing-api' или 'docs').",
                        }
                    },
                    "required": ["query"],
                    "additionalProperties": False,
                },
                handler=self._tool_inspect_service,
            )
        )
        self._register(
            ToolSpec(
                name="get_incidents",
                description="Возвращает список текущих активных инцидентов (падения и превышения порога задержки) для сервисов вне режима maintenance.",
                scope="readonly",
                input_schema={"type": "object", "properties": {}, "additionalProperties": False},
                handler=self._tool_get_incidents,
            )
        )
        self._register(
            ToolSpec(
                name="set_maintenance",
                description="Включить или выключить режим техработ (maintenance) для сервиса, чтобы не слать ложные алерты во время деплоя.",
                scope="interactive",
                input_schema={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "ID или название сервиса."},
                        "enabled": {"type": "boolean"},
                        "reason": {"type": "string", "maxLength": 200},
                    },
                    "required": ["query", "enabled"],
                    "additionalProperties": False,
                },
                handler=self._tool_set_maintenance,
            )
        )
        self._register(
            ToolSpec(
                name="set_latency_threshold",
                description="Изменить порог допустимой задержки ответа (maxLatencyMs) для сервиса.",
                scope="interactive",
                input_schema={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "ID или название сервиса."},
                        "maxLatencyMs": {
                            "type": "integer",
                            "minimum": 50,
                            "maximum": 30000,
                            "description": "Порог задержки в миллисекундах.",
                        },
                    },
                    "required": ["query", "maxLatencyMs"],
                    "additionalProperties": False,
                },
                handler=self._tool_set_latency_threshold,
            )
        )
        self._register(
            ToolSpec(
                name="add_incident_note",
                description="Сохранить заметку или итог разбора инцидента (post-mortem) в SQLite.",
                scope="interactive",
                input_schema={
                    "type": "object",
                    "properties": {
                        "text": {"type": "string", "minLength": 3, "maxLength": 500},
                        "query": {"type": "string", "description": "Опционально: сервис, к которому относится заметка."},
                        "severity": {
                            "type": "string",
                            "enum": ["info", "warning", "critical"],
                            "default": "info",
                        },
                    },
                    "required": ["text"],
                    "additionalProperties": False,
                },
                handler=self._tool_add_incident_note,
            )
        )

    def _classify_state(self, svc: dict[str, Any], check: dict[str, Any] | None) -> str:
        if svc["maintenance"]:
            return "maintenance"
        if check is None:
            return "unknown"
        if not check["ok"]:
            return "down"
        if check["latency_ms"] > svc["max_latency_ms"]:
            return "degraded"
        return "up"

    def _tool_get_status_overview(self, _args: dict[str, Any]) -> dict[str, Any]:
        board: list[dict[str, Any]] = []
        for svc in self.store.list_services():
            check = self.store.get_latest_check(svc["service_id"])
            board.append(
                {
                    "serviceId": svc["service_id"],
                    "name": svc["name"],
                    "url": svc["url"],
                    "state": self._classify_state(svc, check),
                    "maintenance": bool(svc["maintenance"]),
                    "maintenanceReason": svc["maintenance_reason"],
                    "httpStatus": check["http_status"] if check else None,
                    "latencyMs": check["latency_ms"] if check else None,
                    "maxLatencyMs": svc["max_latency_ms"],
                    "checkedAtMsk": format_msk(check["checked_at_utc"]) if check else None,
                }
            )
        incidents = evaluate_incidents(self.store)
        return {
            "ok": True,
            "asOfMsk": format_msk(utc_now_iso()),
            "services": board,
            "incidentsCount": len(incidents),
            "incidents": incidents,
            "recentNotes": self.store.list_notes(limit=5),
        }

    def _tool_inspect_service(self, args: dict[str, Any]) -> dict[str, Any]:
        query = str(args.get("query", "")).strip()
        svc = self.store.resolve_service(query)
        if not svc:
            return {
                "ok": False,
                "error": f"Не удалось однозначно найти сервис по запросу {query!r}.",
                "availableServices": [
                    {"serviceId": s["service_id"], "name": s["name"]}
                    for s in self.store.list_services()
                ],
            }
        checks = self.store.get_recent_checks(svc["service_id"], limit=10)
        ok_count = sum(1 for c in checks if c["ok"])
        uptime_pct = round((ok_count / len(checks)) * 100, 1) if checks else None
        formatted_checks = [
            {
                "checkedAtMsk": format_msk(c["checked_at_utc"]),
                "ok": bool(c["ok"]),
                "httpStatus": c["http_status"],
                "latencyMs": c["latency_ms"],
                "errorSnippet": c["error_snippet"],
                "untrustedExternalText": bool(c["error_snippet"]),
            }
            for c in checks
        ]
        return {
            "ok": True,
            "asOfMsk": format_msk(utc_now_iso()),
            "service": {
                "serviceId": svc["service_id"],
                "name": svc["name"],
                "url": svc["url"],
                "state": self._classify_state(svc, checks[0] if checks else None),
                "expectedStatus": svc["expected_status"],
                "maxLatencyMs": svc["max_latency_ms"],
                "maintenance": bool(svc["maintenance"]),
                "maintenanceReason": svc["maintenance_reason"],
                "recentUptimePct": uptime_pct,
            },
            "recentChecks": formatted_checks,
            "notes": self.store.list_notes(service_id=svc["service_id"], limit=5),
        }

    def _tool_get_incidents(self, _args: dict[str, Any]) -> dict[str, Any]:
        incidents = evaluate_incidents(self.store)
        return {
            "ok": True,
            "asOfMsk": format_msk(utc_now_iso()),
            "shouldNotify": len(incidents) > 0,
            "incidentsCount": len(incidents),
            "incidents": incidents,
        }

    def _tool_set_maintenance(self, args: dict[str, Any]) -> dict[str, Any]:
        query = str(args.get("query", "")).strip()
        svc = self.store.resolve_service(query)
        if not svc:
            return {"ok": False, "error": f"Сервис {query!r} не найден."}
        enabled = bool(args.get("enabled"))
        reason = str(args.get("reason", "")).strip() or None
        updated = self.store.set_maintenance(svc["service_id"], enabled=enabled, reason=reason)
        return {
            "ok": True,
            "serviceId": updated["service_id"],
            "name": updated["name"],
            "maintenance": bool(updated["maintenance"]),
            "maintenanceReason": updated["maintenance_reason"],
        }

    def _tool_set_latency_threshold(self, args: dict[str, Any]) -> dict[str, Any]:
        query = str(args.get("query", "")).strip()
        svc = self.store.resolve_service(query)
        if not svc:
            return {"ok": False, "error": f"Сервис {query!r} не найден."}
        threshold = int(args["maxLatencyMs"])
        if threshold < 50 or threshold > 30000:
            return {"ok": False, "error": "maxLatencyMs должен быть в диапазоне 50..30000 мс."}
        updated = self.store.set_latency_threshold(svc["service_id"], threshold)
        return {
            "ok": True,
            "serviceId": updated["service_id"],
            "name": updated["name"],
            "maxLatencyMs": updated["max_latency_ms"],
        }

    def _tool_add_incident_note(self, args: dict[str, Any]) -> dict[str, Any]:
        text = str(args.get("text", "")).strip()
        if len(text) < 3:
            return {"ok": False, "error": "Текст заметки слишком короткий."}
        service_id = None
        if args.get("query"):
            svc = self.store.resolve_service(str(args["query"]))
            if not svc:
                return {"ok": False, "error": f"Сервис {args['query']!r} не найден."}
            service_id = svc["service_id"]
        severity = str(args.get("severity", "info"))
        note = self.store.add_note(text, service_id=service_id, severity=severity)
        return {"ok": True, "note": note}
