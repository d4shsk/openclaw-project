"""Фоновый пробер доступности (офлайн-фикстура или живой HTTP) и детектор инцидентов."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .store import MonitorStore, format_msk, utc_now_iso


def probe_http_url(url: str, *, expected_status: int = 200, timeout_seconds: float = 5.0) -> dict[str, Any]:
    """Живая HTTP-проверка URL через stdlib urllib с замером задержки и санитизацией ответа."""
    req = urllib.request.Request(url, method="GET", headers={"User-Agent": "uptime-watch-lab/0.1"})
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            status = int(resp.status)
            ok = status == expected_status
            snippet = None if ok else resp.read(240).decode("utf-8", errors="replace").strip()
            return {"ok": ok, "httpStatus": status, "latencyMs": elapsed_ms, "errorSnippet": snippet}
    except urllib.error.HTTPError as err:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        try:
            body = err.read(240).decode("utf-8", errors="replace").strip()
        finally:
            err.close()
        return {
            "ok": False,
            "httpStatus": int(err.code),
            "latencyMs": elapsed_ms,
            "errorSnippet": body or f"HTTP {err.code}",
        }
    except Exception as err:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        return {
            "ok": False,
            "httpStatus": None,
            "latencyMs": elapsed_ms,
            "errorSnippet": f"{type(err).__name__}: {err}"[:240],
        }


def evaluate_incidents(store: MonitorStore) -> list[dict[str, Any]]:
    """Определяет активные инциденты (падение или деградация задержки) для сервисов не в maintenance."""
    incidents: list[dict[str, Any]] = []
    for svc in store.list_services():
        if svc["maintenance"]:
            continue
        check = store.get_latest_check(svc["service_id"])
        if not check:
            continue

        if not check["ok"]:
            incidents.append(
                {
                    "severity": "critical",
                    "type": "service_down",
                    "serviceId": svc["service_id"],
                    "name": svc["name"],
                    "url": svc["url"],
                    "httpStatus": check["http_status"],
                    "expectedStatus": svc["expected_status"],
                    "latencyMs": check["latency_ms"],
                    "errorSnippet": check["error_snippet"],
                    "untrustedExternalText": bool(check["error_snippet"]),
                    "checkedAtMsk": format_msk(check["checked_at_utc"]),
                }
            )
        elif check["latency_ms"] > svc["max_latency_ms"]:
            incidents.append(
                {
                    "severity": "warning",
                    "type": "high_latency",
                    "serviceId": svc["service_id"],
                    "name": svc["name"],
                    "url": svc["url"],
                    "httpStatus": check["http_status"],
                    "latencyMs": check["latency_ms"],
                    "maxLatencyMs": svc["max_latency_ms"],
                    "checkedAtMsk": format_msk(check["checked_at_utc"]),
                }
            )
    return incidents


def run_checks(store: MonitorStore, targets_path: Path, *, live: bool = False) -> dict[str, Any]:
    """Выполняет проверки всех целей, пишет историю в SQLite и ставит алерты в notifications_outbox."""
    raw = json.loads(targets_path.read_text(encoding="utf-8"))
    services = raw.get("services", [])
    checked_at = utc_now_iso()
    checked_count = 0

    for entry in services:
        service_id = str(entry["serviceId"])
        expected_status = int(entry.get("expectedStatus", 200))
        max_latency_ms = int(entry.get("maxLatencyMs", 500))
        url = str(entry["url"])

        store.upsert_service(
            service_id=service_id,
            name=str(entry["name"]),
            url=url,
            expected_status=expected_status,
            max_latency_ms=max_latency_ms,
        )

        if live or "simulated" not in entry:
            probe = probe_http_url(url, expected_status=expected_status)
        else:
            sim = entry["simulated"]
            http_status = sim.get("httpStatus")
            probe = {
                "ok": http_status == expected_status,
                "httpStatus": http_status,
                "latencyMs": int(sim.get("latencyMs", 0)),
                "errorSnippet": sim.get("errorSnippet"),
            }

        store.insert_check(
            service_id=service_id,
            ok=probe["ok"],
            http_status=probe["httpStatus"],
            latency_ms=probe["latencyMs"],
            error_snippet=probe["errorSnippet"],
            checked_at_utc=checked_at,
        )
        checked_count += 1

    incidents = evaluate_incidents(store)
    hour_bucket = datetime.now(timezone.utc).strftime("%Y%m%d%H")
    enqueued = 0
    if incidents:
        payload = {
            "asOfMsk": format_msk(checked_at),
            "shouldNotify": True,
            "incidentsCount": len(incidents),
            "incidents": incidents,
        }
        if store.enqueue_notification(
            idempotency_key=f"ops-incidents-{hour_bucket}",
            kind="ops_incidents",
            payload=payload,
        ):
            enqueued += 1

    return {
        "ok": True,
        "mode": "live" if live else "simulated",
        "source": raw.get("source", str(targets_path.name)),
        "checkedAtMsk": format_msk(checked_at),
        "servicesChecked": checked_count,
        "incidentsFound": len(incidents),
        "notificationsEnqueued": enqueued,
    }
