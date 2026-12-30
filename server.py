"""Local HTTP server for WattKu Web Dashboard.

Zero third-party dependencies. Runs on 127.0.0.1 only for safety.
Includes an in-process background sampler and SQLite logger.
"""

from __future__ import annotations

import json
import mimetypes
import os
import threading
import time
import webbrowser
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from power_core import (
    MAX_INTEGRATION_DT_SEC,
    PLN_TARIFFS,
    TIMEZONE_PRESETS,
    WORKLOAD_PRESETS,
    LoggerLock,
    PowerSample,
    PowerSensor,
    WattKuDB,
    calculate_cost,
    detect_system_info,
    get_time_info,
    load_config,
    save_config,
)

STATIC_DIR = Path(__file__).resolve().parent / "static"


class AppState:
    def __init__(self, db: WattKuDB | None = None, start_logger: bool = True) -> None:
        self.sensor = PowerSensor()
        self.db = db or WattKuDB()
        self.system_info = detect_system_info()
        self.lock = threading.Lock()
        self.ring: deque[dict[str, Any]] = deque(maxlen=240)
        self.latest: PowerSample | None = None
        self.logger_lock = LoggerLock()
        self.logging_enabled = start_logger and self.logger_lock.acquire()
        self.logger_standby = start_logger and not self.logging_enabled
        self.stop_event = threading.Event()
        self.last_logged_ts = time.time()
        self.last_sample_mono = time.monotonic()
        self.last_prune_ts = 0.0
        self.pending_dt = 0.0
        self.pending_wh = 0.0
        self.pending_rp = 0.0

        # Seed ring buffer with recent persisted samples if available
        for row in self.db.get_recent_samples(limit=120):
            self.ring.append(row)

        # Prime initial live reading
        cfg = load_config()
        time.sleep(0.2)
        first = self.sensor.read(cfg=cfg, integrate=False)
        self.latest = first
        self._append_ring(first)

        self._thread = threading.Thread(target=self._run_loop, name="wattku-sampler", daemon=True)
        self._thread.start()

    def _append_ring(self, s: PowerSample) -> None:
        self.ring.append(
            {
                "ts": s.ts,
                "dt": s.dt,
                "source_mode": s.source_mode,
                "pkg_w": s.pkg_w,
                "core_w": s.core_w,
                "uncore_w": s.uncore_w,
                "dram_w": s.dram_w,
                "dgpu_w": s.dgpu_w,
                "psys_w": s.psys_raw_w if s.psys_used else 0.0,
                "bat_w": s.bat_power_w,
                "display_w": s.display_w,
                "baseline_w": s.baseline_w,
                "dc_total_w": s.dc_total_w,
                "wall_w": s.wall_w,
                "brightness_pct": s.brightness_pct,
                "bat_pct": s.bat_pct,
                "cpu_pct": s.cpu_pct,
                "ram_pct": s.ram_pct,
                "cpu_temp_c": s.cpu_temp_c,
                "dgpu_temp_c": s.dgpu_temp_c,
                "energy_wh_delta": s.energy_wh_delta,
                "cost_rp_delta": s.cost_rp_delta,
            }
        )

    def _run_loop(self) -> None:
        while not self.stop_event.is_set():
            cfg = load_config()
            interval = 1.5
            self.stop_event.wait(interval)
            if self.stop_event.is_set():
                break
            try:
                sample = self.sensor.read(cfg=cfg, integrate=True)
                now = time.time()
                now_mono = time.monotonic()
                with self.lock:
                    self.latest = sample
                    self.last_sample_mono = now_mono
                    self._append_ring(sample)
                    if self.logging_enabled:
                        if not self.logger_lock.held:
                            if self.logger_lock.acquire():
                                self.logger_standby = False
                                self.last_logged_ts = now
                                self.pending_dt = 0.0
                                self.pending_wh = 0.0
                                self.pending_rp = 0.0
                            else:
                                self.logger_standby = True
                        if self.logger_lock.held:
                            if 0.0 < sample.dt <= MAX_INTEGRATION_DT_SEC:
                                self.pending_dt += sample.dt
                                self.pending_wh += sample.energy_wh_delta
                                self.pending_rp += sample.cost_rp_delta
                            if self.pending_dt > 0 and (now - self.last_logged_ts) >= float(cfg["log_interval_sec"]) * 0.9:
                                self.db.insert_sample(
                                    sample,
                                    dt_override=self.pending_dt,
                                    wh_override=self.pending_wh,
                                    rp_override=self.pending_rp,
                                )
                                self.pending_dt = 0.0
                                self.pending_wh = 0.0
                                self.pending_rp = 0.0
                                self.last_logged_ts = now
                    else:
                        self.pending_dt = 0.0
                        self.pending_wh = 0.0
                        self.pending_rp = 0.0
                if now - self.last_prune_ts > 3600:
                    self.db.prune_old(int(cfg["retention_days"]))
                    self.last_prune_ts = now
            except Exception as exc:
                print(f"[wattku] sampler error: {exc}")

    def get_totals_live(self, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
        c = cfg if cfg is not None else load_config()
        now = time.time()
        with self.lock:
            totals = self.db.get_totals(cfg=c)
            active = bool(self.logging_enabled and self.logger_lock.held)
            pending_dt = self.pending_dt
            pending_wh = self.pending_wh
            pending_rp = self.pending_rp
            last_logged_ts = self.last_logged_ts
            in_flight_dt = min(3.0, max(0.0, time.monotonic() - self.last_sample_mono)) if active else 0.0

        extra_dt = 0.0
        extra_wh = 0.0
        extra_rp = 0.0
        if active:
            same_day = get_time_info(c, last_logged_ts)["date_key"] == get_time_info(c, now)["date_key"]
            if same_day:
                extra_dt = pending_dt + in_flight_dt
                extra_wh = pending_wh
                extra_rp = pending_rp

        today_sec = float(totals.get("today_duration_sec", 0.0)) + extra_dt
        all_sec = float(totals.get("all_duration_sec", 0.0)) + extra_dt
        today_wh = float(totals.get("today_wh", 0.0)) + extra_wh
        all_wh = float(totals.get("all_wh", 0.0)) + extra_wh
        today_rp = float(totals.get("today_rp", 0.0)) + extra_rp
        all_rp = float(totals.get("all_rp", 0.0)) + extra_rp

        totals["today_duration_sec"] = round(today_sec, 1)
        totals["today_hours"] = round(today_sec / 3600.0, 2)
        totals["today_wh"] = round(today_wh, 2)
        totals["today_kwh"] = round(today_wh / 1000.0, 4)
        totals["today_rp"] = round(today_rp, 0)
        totals["all_duration_sec"] = round(all_sec, 1)
        totals["all_hours"] = round(all_sec / 3600.0, 2)
        totals["all_wh"] = round(all_wh, 2)
        totals["all_kwh"] = round(all_wh / 1000.0, 4)
        totals["all_rp"] = round(all_rp, 0)
        totals["live_ticking"] = active
        return totals

    def get_live_payload(self) -> dict[str, Any]:
        cfg = load_config()
        with self.lock:
            latest_dict = self.latest.to_dict() if self.latest else None
            ring_list = list(self.ring)
            logging_enabled = self.logging_enabled
        return {
            "sample": latest_dict,
            "series": ring_list[-120:],
            "totals": self.get_totals_live(cfg=cfg),
            "logging_enabled": logging_enabled,
            "config": cfg,
            "time_info": get_time_info(cfg),
        }

    def stop(self) -> None:
        self.stop_event.set()
        self.logger_lock.release()


def make_handler(state: AppState):
    class WattKuHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            # Keep terminal output quiet unless debugging
            pass

        def _safe_send(self, fn) -> None:
            try:
                fn()
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _send_json(self, payload: Any, status: int = 200) -> None:
            body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")

            def _write() -> None:
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            self._safe_send(_write)

        def _parse_int_param(self, qs: dict[str, list[str]], name: str, default: int, lo: int, hi: int) -> int:
            raw = (qs.get(name) or [str(default)])[0]
            try:
                return max(lo, min(hi, int(raw)))
            except ValueError:
                return default

        def _read_json_body(self) -> dict[str, Any]:
            try:
                length = int(self.headers.get("Content-Length", "0") or 0)
            except ValueError:
                return {}
            if length <= 0 or length > 1_000_000:
                return {}
            raw = self.rfile.read(length)
            try:
                data = json.loads(raw.decode("utf-8"))
                return data if isinstance(data, dict) else {}
            except (UnicodeDecodeError, json.JSONDecodeError):
                return {}

        def _serve_static(self, rel_path: str) -> None:
            target = (STATIC_DIR / rel_path).resolve()
            if not str(target).startswith(str(STATIC_DIR.resolve())) or not target.is_file():
                self.send_error(404, "Not found")
                return
            mime, _ = mimetypes.guess_type(str(target))
            content = target.read_bytes()

            def _write() -> None:
                self.send_response(200)
                self.send_header("Content-Type", f"{mime or 'application/octet-stream'}; charset=utf-8")
                self.send_header("Content-Length", str(len(content)))
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                self.wfile.write(content)

            self._safe_send(_write)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if path == "/" or path == "/index.html":
                self._serve_static("index.html")
                return
            if path.startswith("/static/"):
                self._serve_static(path[len("/static/"):])
                return
            if path == "/api/bootstrap":
                cfg = load_config()
                ret_days = max(1, min(3650, int(cfg.get("retention_days", 90))))
                with state.lock:
                    latest_dict = state.latest.to_dict() if state.latest else None
                    series = list(state.ring)[-120:]
                self._send_json(
                    {
                        "system": state.system_info,
                        "tariffs": PLN_TARIFFS,
                        "timezones": TIMEZONE_PRESETS,
                        "presets": WORKLOAD_PRESETS,
                        "config": cfg,
                        "time_info": get_time_info(cfg),
                        "sample": latest_dict,
                        "series": series,
                        "totals": state.get_totals_live(cfg=cfg),
                        "daily": state.db.get_daily_summary(days=ret_days, cfg=cfg),
                        "logging_enabled": state.logging_enabled,
                    }
                )
                return
            if path == "/api/live":
                self._send_json(state.get_live_payload())
                return
            if path == "/api/history":
                cfg = load_config()
                default_days = max(1, min(3650, int(cfg.get("retention_days", 90))))
                days = self._parse_int_param(qs, "days", default_days, 1, 3650)
                self._send_json(
                    {
                        "days": days,
                        "daily": state.db.get_daily_summary(days=days, cfg=cfg),
                        "totals": state.db.get_totals(cfg=cfg),
                        "time_info": get_time_info(cfg),
                    }
                )
                return
            if path == "/api/hourly":
                cfg = load_config()
                tinfo = get_time_info(cfg)
                date_param = (qs.get("date") or [tinfo["date_key"]])[0].strip()
                try:
                    payload = state.db.get_hourly_breakdown(date_key=date_param, cfg=cfg)
                except ValueError:
                    self._send_json({"error": "invalid date format (YYYY-MM-DD)"}, status=400)
                    return
                payload["time_info"] = tinfo
                self._send_json(payload)
                return
            if path == "/api/samples":
                limit = self._parse_int_param(qs, "limit", 120, 1, 1000)
                self._send_json({"samples": state.db.get_recent_samples(limit=limit)})
                return
            if path == "/api/config":
                cfg = load_config()
                self._send_json({
                    "config": cfg,
                    "tariffs": PLN_TARIFFS,
                    "timezones": TIMEZONE_PRESETS,
                    "time_info": get_time_info(cfg),
                })
                return
            if path == "/api/export.csv":
                cfg = load_config()
                default_days = max(1, min(3650, int(cfg.get("retention_days", 90))))
                days = self._parse_int_param(qs, "days", default_days, 1, 3650)
                csv_data = state.db.export_csv(days=days, cfg=cfg).encode("utf-8")

                def _write_csv() -> None:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/csv; charset=utf-8")
                    self.send_header("Content-Disposition", 'attachment; filename="wattku-history.csv"')
                    self.send_header("Content-Length", str(len(csv_data)))
                    self.end_headers()
                    self.wfile.write(csv_data)

                self._safe_send(_write_csv)
                return
            self.send_error(404, "Not found")

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            body = self._read_json_body()

            if path == "/api/calculate":
                cfg = load_config()
                res = calculate_cost(
                    watts=body.get("watts", 20.0),
                    hours_per_day=body.get("hours_per_day", 8.0),
                    days_per_month=body.get("days_per_month", 30.0),
                    tariff_rp_per_kwh=body.get("tariff_rp_per_kwh", cfg["tariff_rp_per_kwh"]),
                    include_adapter_loss=bool(body.get("include_adapter_loss", False)),
                    adapter_efficiency=body.get("adapter_efficiency", cfg["adapter_efficiency"]),
                    co2_kg_per_kwh=cfg["co2_kg_per_kwh"],
                )
                self._send_json(res)
                return

            if path == "/api/config":
                updated = save_config(body)
                with state.lock:
                    if state.latest is not None:
                        state.latest.tariff_rp_per_kwh = float(updated["tariff_rp_per_kwh"])
                        is_billable = state.latest.source_mode != "battery" and state.latest.ac_online
                        state.latest.cost_rp_per_hour = round(
                            (state.latest.wall_w / 1000.0) * state.latest.tariff_rp_per_kwh, 2
                        ) if is_billable else 0.0
                self._send_json({
                    "config": updated,
                    "time_info": get_time_info(updated),
                    "totals": state.get_totals_live(cfg=updated),
                    "ok": True,
                })
                return

            if path == "/api/logger/toggle":
                want = bool(body["enabled"]) if "enabled" in body else (not state.logging_enabled)
                with state.lock:
                    if want:
                        acquired = state.logger_lock.acquire()
                        state.logging_enabled = acquired
                        state.logger_standby = not acquired
                        if acquired:
                            state.last_logged_ts = time.time()
                            state.last_sample_mono = time.monotonic()
                            state.pending_dt = 0.0
                            state.pending_wh = 0.0
                            state.pending_rp = 0.0
                    else:
                        state.logging_enabled = False
                        state.logger_standby = False
                        state.pending_dt = 0.0
                        state.pending_wh = 0.0
                        state.pending_rp = 0.0
                        state.logger_lock.release()
                self._send_json({"logging_enabled": state.logging_enabled, "standby": state.logger_standby})
                return

            if path == "/api/history/clear":
                if body.get("confirm") is not True:
                    self._send_json({"error": "confirm required"}, status=400)
                    return
                state.db.clear_all()
                with state.lock:
                    state.ring.clear()
                    state.pending_dt = 0.0
                    state.pending_wh = 0.0
                    state.pending_rp = 0.0
                self._send_json({"ok": True, "totals": state.get_totals_live()})
                return

            self.send_error(404, "Not found")

    return WattKuHandler


def run_server(host: str = "127.0.0.1", port: int = 8765, open_browser: bool = False) -> None:
    state = AppState(start_logger=True)
    server = ThreadingHTTPServer((host, port), make_handler(state))
    url = f"http://{host}:{port}"
    print(f"WattKu Web Dashboard aktif di {url} (Ctrl+C untuk berhenti)")
    if open_browser and (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nMenghentikan WattKu...")
    finally:
        state.stop()
        server.server_close()


if __name__ == "__main__":
    run_server()
