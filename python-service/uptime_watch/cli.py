"""CLI для запуска проверок, демо-прогона, MCP-сервера, бэкапов и отправки алертов в OpenClaw."""

from __future__ import annotations

import argparse
import json
import secrets
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

from .checker import run_checks
from .config import ServiceConfig
from .mcp_server import McpHttpServer
from .mcp_tools import McpToolRegistry
from .openclaw_hook import OpenClawHookClient
from .store import MonitorStore


def _post_json(url: str, payload: dict[str, Any], token: str | None = None) -> tuple[int, dict[str, Any]]:
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        method="POST",
        headers=headers,
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        try:
            return err.code, json.loads(err.read().decode("utf-8"))
        finally:
            err.close()


def cmd_check(cfg: ServiceConfig, live: bool) -> int:
    store = MonitorStore(cfg.db_path)
    try:
        result = run_checks(store, cfg.targets_path, live=live)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    finally:
        store.close()


def cmd_serve(cfg: ServiceConfig) -> int:
    if not cfg.readonly_token or not cfg.interactive_token:
        print(
            "Ошибка: задайте MCP_READONLY_TOKEN и MCP_INTERACTIVE_TOKEN в окружении.\n"
            "Сгенерировать: python -c \"import secrets; print(secrets.token_hex(32))\"",
            file=sys.stderr,
        )
        return 2
    store = MonitorStore(cfg.db_path)
    registry = McpToolRegistry(store)
    server = McpHttpServer(
        host=cfg.host,
        port=cfg.port,
        registry=registry,
        store=store,
        readonly_token=cfg.readonly_token,
        interactive_token=cfg.interactive_token,
    )
    print(f"Uptime Watch MCP слушает http://{cfg.host}:{cfg.port}")
    print("  GET  /healthz")
    print("  POST /mcp/readonly     (Bearer MCP_READONLY_TOKEN)")
    print("  POST /mcp/interactive  (Bearer MCP_INTERACTIVE_TOKEN)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nОстановка сервера...")
    finally:
        server.server_close()
        store.close()
    return 0


def cmd_send_alerts(cfg: ServiceConfig, dry_run: bool) -> int:
    store = MonitorStore(cfg.db_path)
    try:
        pending = store.list_pending_notifications()
        if not pending:
            print(json.dumps({"ok": True, "delivered": 0, "note": "Нет неотправленных алертов."}, ensure_ascii=False))
            return 0

        if dry_run:
            print(json.dumps({"ok": True, "dryRun": True, "pending": pending}, ensure_ascii=False, indent=2))
            return 0

        client = OpenClawHookClient(
            hook_url=cfg.openclaw_hook_url,
            hook_token=cfg.openclaw_hook_token,
            telegram_owner_id=cfg.telegram_owner_id,
            agent_id=cfg.reporter_agent_id,
        )
        delivered = 0
        for item in pending:
            try:
                client.send(
                    idempotency_key=item["idempotency_key"],
                    kind=item["kind"],
                    payload=item["payload"],
                )
                store.mark_notification_sent(item["id"])
                delivered += 1
            except Exception as err:
                store.mark_notification_error(item["id"], str(err))
                print(f"Ошибка доставки #{item['id']}: {err}", file=sys.stderr)
                return 1
        print(json.dumps({"ok": True, "delivered": delivered}, ensure_ascii=False))
        return 0
    finally:
        store.close()


def cmd_backup(cfg: ServiceConfig, out_dir: Path | None) -> int:
    store = MonitorStore(cfg.db_path)
    try:
        target_dir = out_dir or (cfg.db_path.parent / "backups")
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        dst = store.backup_to(target_dir / f"uptime_watch-{stamp}.sqlite")
        print(json.dumps({"ok": True, "backupPath": str(dst)}, ensure_ascii=False))
        return 0
    finally:
        store.close()


def cmd_health(cfg: ServiceConfig) -> int:
    store = MonitorStore(cfg.db_path)
    try:
        print(json.dumps({"ok": True, "dbPath": str(cfg.db_path), "stats": store.stats()}, ensure_ascii=False, indent=2))
        return 0
    finally:
        store.close()


def cmd_demo(cfg: ServiceConfig) -> int:
    """Сквозной локальный демо-прогон без секретов, Telegram и выхода в интернет."""
    print("=== Демо-прогон Uptime Watch MCP + OpenClaw Hook (офлайн, без секретов) ===")
    ro_token = secrets.token_hex(16)
    rw_token = secrets.token_hex(16)
    hook_token = secrets.token_hex(16)

    with tempfile.TemporaryDirectory(prefix="uptime-watch-demo-") as tmp_dir:
        db_path = Path(tmp_dir) / "demo.sqlite"
        store = MonitorStore(db_path)
        registry = McpToolRegistry(store)

        # 1. Прогон проверок из фикстуры
        check_res = run_checks(store, cfg.targets_path, live=False)
        print(
            f"\n[1/5] Проверка сервисов: проверено {check_res['servicesChecked']}, "
            f"найдено инцидентов: {check_res['incidentsFound']}"
        )

        # 2. Запуск loopback MCP-сервера на случайном порту
        mcp_srv = McpHttpServer(
            host="127.0.0.1",
            port=0,
            registry=registry,
            store=store,
            readonly_token=ro_token,
            interactive_token=rw_token,
        )
        mcp_port = mcp_srv.server_address[1]
        threading.Thread(target=mcp_srv.serve_forever, daemon=True).start()

        # 3. Локальный mock-приёмник OpenClaw /hooks/agent
        received_hooks: list[dict[str, Any]] = []

        class MockOpenClawHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                received_hooks.append(
                    {
                        "path": self.path,
                        "idempotencyKey": self.headers.get("Idempotency-Key"),
                        "agentId": body.get("agentId"),
                        "channel": body.get("channel"),
                        "to": body.get("to"),
                        "messagePreview": body.get("message", "")[:140] + "...",
                    }
                )
                resp = json.dumps({"ok": True, "mock": True}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

        hook_srv = HTTPServer(("127.0.0.1", 0), MockOpenClawHandler)
        hook_port = hook_srv.server_address[1]
        threading.Thread(target=hook_srv.serve_forever, daemon=True).start()

        try:
            base = f"http://127.0.0.1:{mcp_port}"

            # 2a. Read-only сводка
            status, summary_rpc = _post_json(
                f"{base}/mcp/readonly",
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "get_status_overview", "arguments": {}},
                },
                token=ro_token,
            )
            overview = json.loads(summary_rpc["result"]["content"][0]["text"])
            print(f"[2/5] MCP /mcp/readonly -> HTTP {status}, сервисов: {len(overview['services'])}, время: {overview['asOfMsk']}")
            for svc in overview["services"]:
                print(
                    f"      - {svc['name']} ({svc['serviceId']}): {svc['state'].upper()}, "
                    f"HTTP {svc['httpStatus']}, {svc['latencyMs']} мс (порог {svc['maxLatencyMs']} мс)"
                )

            # 3. Негативный тест изоляции: write-инструмент на /mcp/readonly -> -32003
            _, forbidden_rpc = _post_json(
                f"{base}/mcp/readonly",
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "set_maintenance",
                        "arguments": {"query": "billing-api", "enabled": True, "reason": "Деплой"},
                    },
                },
                token=ro_token,
            )
            print(f"[3/5] Изоляция прав (/mcp/readonly + set_maintenance) -> код {forbidden_rpc['error']['code']}: {forbidden_rpc['error']['message']}")

            # 4. Успешная запись на /mcp/interactive
            _, note_rpc = _post_json(
                f"{base}/mcp/interactive",
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "add_incident_note",
                        "arguments": {
                            "query": "billing-api",
                            "severity": "critical",
                            "text": "Исчерпан пул соединений к БД после релиза; готовим откат.",
                        },
                    },
                },
                token=rw_token,
            )
            note_res = json.loads(note_rpc["result"]["content"][0]["text"])
            print(f"[4/5] MCP /mcp/interactive -> заметка #{note_res['note']['id']} сохранена в SQLite.")

            # 5. Доставка outbox через OpenClaw /hooks/agent
            hook_client = OpenClawHookClient(
                hook_url=f"http://127.0.0.1:{hook_port}/hooks/agent",
                hook_token=hook_token,
                telegram_owner_id="123456789",
                agent_id="ops-reporter",
            )
            for pending in store.list_pending_notifications():
                hook_client.send(
                    idempotency_key=pending["idempotency_key"],
                    kind=pending["kind"],
                    payload=pending["payload"],
                )
                store.mark_notification_sent(pending["id"])

            print(f"[5/5] OpenClaw /hooks/agent -> доставлено уведомлений: {len(received_hooks)}")
            if received_hooks:
                print(json.dumps(received_hooks[0], ensure_ascii=False, indent=2))
        finally:
            mcp_srv.shutdown()
            mcp_srv.server_close()
            hook_srv.shutdown()
            hook_srv.server_close()
            store.close()

    print("\nДемо успешно завершено!")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m uptime_watch.cli",
        description="Uptime Watch — учебный Python MCP-сервис мониторинга для OpenClaw",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("demo", help="Сквозной локальный демо-прогон без секретов и сети")
    check_p = sub.add_parser("check", help="Выполнить проверки сервисов и записать в SQLite")
    check_p.add_argument("--live", action="store_true", help="Делать реальные HTTP-запросы к URL из targets JSON")
    sub.add_parser("serve", help="Запустить loopback MCP HTTP сервер")
    alerts_p = sub.add_parser("send-alerts", help="Доставить pending-инциденты в OpenClaw /hooks/agent")
    alerts_p.add_argument("--dry-run", action="store_true", help="Показать очередь без отправки")
    backup_p = sub.add_parser("backup", help="Создать согласованный SQLite-бэкап")
    backup_p.add_argument("--out-dir", type=Path, default=None, help="Каталог для бэкапа")
    sub.add_parser("health", help="Показать состояние БД и очереди")

    args = parser.parse_args(argv)
    cfg = ServiceConfig.from_env()

    if args.command == "demo":
        return cmd_demo(cfg)
    if args.command == "check":
        return cmd_check(cfg, live=args.live)
    if args.command == "serve":
        return cmd_serve(cfg)
    if args.command == "send-alerts":
        return cmd_send_alerts(cfg, dry_run=args.dry_run)
    if args.command == "backup":
        return cmd_backup(cfg, out_dir=args.out_dir)
    if args.command == "health":
        return cmd_health(cfg)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
