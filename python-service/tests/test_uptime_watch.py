"""Автотесты Python MCP-сервиса Uptime Watch, изоляции прав и OpenClaw hooks."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

from uptime_watch.checker import probe_http_url, run_checks
from uptime_watch.config import ensure_loopback_host, ensure_loopback_url
from uptime_watch.mcp_server import McpHttpServer
from uptime_watch.mcp_tools import McpToolRegistry
from uptime_watch.openclaw_hook import OpenClawHookClient
from uptime_watch.store import MonitorStore

SAMPLE_TARGETS = Path(__file__).resolve().parent.parent / "data" / "targets.sample.json"


def _http_post(url: str, body: dict[str, Any], token: str | None = None) -> tuple[int, dict[str, Any]]:
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        method="POST",
        headers=headers,
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        try:
            return err.code, json.loads(err.read().decode("utf-8"))
        finally:
            err.close()


class UptimeWatchTests(unittest.TestCase):
    def test_loopback_enforcement(self) -> None:
        self.assertEqual(ensure_loopback_host("127.0.0.1"), "127.0.0.1")
        with self.assertRaises(ValueError):
            ensure_loopback_host("0.0.0.0")
        with self.assertRaises(ValueError):
            ensure_loopback_url("http://example.com/hooks/agent")

    def test_live_http_probe_ok_and_error(self) -> None:
        class TargetHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                if self.path == "/ok":
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"healthy")
                else:
                    self.send_response(503)
                    self.end_headers()
                    self.wfile.write(b"db down")

        srv = HTTPServer(("127.0.0.1", 0), TargetHandler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            ok_res = probe_http_url(f"http://127.0.0.1:{port}/ok")
            self.assertTrue(ok_res["ok"])
            self.assertEqual(ok_res["httpStatus"], 200)

            err_res = probe_http_url(f"http://127.0.0.1:{port}/fail")
            self.assertFalse(err_res["ok"])
            self.assertEqual(err_res["httpStatus"], 503)
            self.assertIn("db down", err_res["errorSnippet"])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_mcp_auth_scope_maintenance_and_untrusted_text(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = MonitorStore(Path(tmp) / "test.sqlite")
            run_checks(store, SAMPLE_TARGETS, live=False)
            registry = McpToolRegistry(store)

            # Одинаковые токены отклоняются
            with self.assertRaises(ValueError):
                McpHttpServer(
                    host="127.0.0.1",
                    port=0,
                    registry=registry,
                    store=store,
                    readonly_token="same-secret",
                    interactive_token="same-secret",
                )

            server = McpHttpServer(
                host="127.0.0.1",
                port=0,
                registry=registry,
                store=store,
                readonly_token="ro-secret-token",
                interactive_token="rw-secret-token",
            )
            port = server.server_address[1]
            threading.Thread(target=server.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{port}"

            try:
                # 1. Без токена -> 401
                status, body = _http_post(
                    f"{base}/mcp/readonly",
                    {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                )
                self.assertEqual(status, 401)
                self.assertEqual(body["error"]["code"], -32001)

                # 2. /mcp/readonly видит только 3 read-only инструмента
                status, body = _http_post(
                    f"{base}/mcp/readonly",
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                    token="ro-secret-token",
                )
                self.assertEqual(status, 200)
                ro_names = {t["name"] for t in body["result"]["tools"]}
                self.assertEqual(ro_names, {"get_status_overview", "inspect_service", "get_incidents"})

                # 3. Попытка вызвать write-инструмент на /mcp/readonly -> -32003 Forbidden
                status, body = _http_post(
                    f"{base}/mcp/readonly",
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {"name": "set_maintenance", "arguments": {"query": "billing-api", "enabled": True}},
                    },
                    token="ro-secret-token",
                )
                self.assertEqual(status, 200)
                self.assertEqual(body["error"]["code"], -32003)

                # 4. Внешний errorSnippet помечен untrustedExternalText=True
                status, body = _http_post(
                    f"{base}/mcp/readonly",
                    {
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "tools/call",
                        "params": {"name": "inspect_service", "arguments": {"query": "billing"}},
                    },
                    token="ro-secret-token",
                )
                self.assertEqual(status, 200)
                inspected = json.loads(body["result"]["content"][0]["text"])
                self.assertTrue(inspected["ok"])
                self.assertTrue(inspected["recentChecks"][0]["untrustedExternalText"])

                # 5. Включение maintenance через /mcp/interactive убирает сервис из активных инцидентов
                status, body = _http_post(
                    f"{base}/mcp/interactive",
                    {
                        "jsonrpc": "2.0",
                        "id": 5,
                        "method": "tools/call",
                        "params": {
                            "name": "set_maintenance",
                            "arguments": {"query": "billing-api", "enabled": True, "reason": "Плановые работы"},
                        },
                    },
                    token="rw-secret-token",
                )
                self.assertEqual(status, 200)
                maint = json.loads(body["result"]["content"][0]["text"])
                self.assertTrue(maint["maintenance"])

                status, body = _http_post(
                    f"{base}/mcp/readonly",
                    {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "get_incidents", "arguments": {}}},
                    token="ro-secret-token",
                )
                incidents = json.loads(body["result"]["content"][0]["text"])["incidents"]
                self.assertNotIn("billing-api", {i["serviceId"] for i in incidents})

                # 6. Онлайн-бэкап SQLite
                backup_file = store.backup_to(Path(tmp) / "backup.sqlite")
                self.assertTrue(backup_file.exists())
                self.assertGreater(backup_file.stat().st_size, 0)
            finally:
                server.shutdown()
                server.server_close()
                store.close()

    def test_openclaw_hook_delivery(self) -> None:
        captured: list[dict[str, Any]] = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                captured.append(
                    {
                        "auth": self.headers.get("Authorization"),
                        "idempotency": self.headers.get("Idempotency-Key"),
                        "body": json.loads(self.rfile.read(length).decode("utf-8")),
                    }
                )
                raw = b'{"ok": true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        srv = HTTPServer(("127.0.0.1", 0), Handler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            client = OpenClawHookClient(
                hook_url=f"http://127.0.0.1:{port}/hooks/agent",
                hook_token="hook-secret",
                telegram_owner_id="987654321",
                agent_id="ops-reporter",
            )
            res = client.send(
                idempotency_key="ops-20261216",
                kind="ops_incidents",
                payload={"shouldNotify": True, "asOfMsk": "2026-12-16 10:00:00 МСК"},
            )
            self.assertTrue(res["ok"])
            self.assertEqual(len(captured), 1)
            self.assertEqual(captured[0]["auth"], "Bearer hook-secret")
            self.assertEqual(captured[0]["idempotency"], "ops-20261216")
            self.assertEqual(captured[0]["body"]["agentId"], "ops-reporter")
            self.assertEqual(captured[0]["body"]["channel"], "telegram")
            self.assertEqual(captured[0]["body"]["to"], "987654321")
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
