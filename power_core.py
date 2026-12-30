"""Core engine for WattKu: hardware power reader, wall-power estimator,
PLN electricity cost calculator, config store, and SQLite history logger.

Designed for Linux laptops, desktop PCs, and SBCs (e.g. Raspberry Pi)
using sysfs (/sys/class/powercap, /sys/class/power_supply, /sys/class/backlight) and /proc.
Zero third-party dependencies.
"""

from __future__ import annotations

import csv
import fcntl
import io
import json
import math
import os
import platform
import shutil
import sqlite3
import subprocess
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone as dt_timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

APP_NAME = "WattKu"
CONFIG_DIR = Path.home() / ".config" / "wattku"
DATA_DIR = Path.home() / ".local" / "share" / "wattku"
CONFIG_PATH = CONFIG_DIR / "config.json"
DB_PATH = DATA_DIR / "wattku.db"
LOGGER_LOCK_PATH = DATA_DIR / "logger.lock"

POWER_SUPPLY_DIR = Path("/sys/class/power_supply")
RAPL_BASE = Path("/sys/class/powercap")
BACKLIGHT_BASE = Path("/sys/class/backlight")
DRM_BASE = Path("/sys/class/drm")
HWMON_BASE = Path("/sys/class/hwmon")
THERMAL_BASE = Path("/sys/class/thermal")
LEDS_BASE = Path("/sys/class/leds")
CPU_BASE = Path("/sys/devices/system/cpu")
PLATFORM_PROFILE_PATH = Path("/sys/firmware/acpi/platform_profile")

MAX_INTEGRATION_DT_SEC = 30.0
CO2_KG_PER_KWH = 0.85  # Approximate Indonesia grid emission factor

# PLN residential tariff presets (Rp/kWh, editable by user)
PLN_TARIFFS: list[dict[str, Any]] = [
    {"id": "r1_450", "label": "R-1/TR 450 VA (Subsidi)", "rate": 415.0},
    {"id": "r1_900_sub", "label": "R-1/TR 900 VA (Subsidi)", "rate": 605.0},
    {"id": "r1_900_rtm", "label": "R-1/TR 900 VA (RTM)", "rate": 1352.0},
    {"id": "r1_1300", "label": "R-1/TR 1.300 VA", "rate": 1444.70},
    {"id": "r1_2200", "label": "R-1/TR 2.200 VA", "rate": 1444.70},
    {"id": "r2_3500", "label": "R-2/TR 3.500–5.500 VA", "rate": 1699.53},
    {"id": "r3_6600", "label": "R-3/TR ≥ 6.600 VA", "rate": 1699.53},
    {"id": "custom", "label": "Tarif Manual (Custom)", "rate": 1444.70},
]

WORKLOAD_PRESETS: list[dict[str, Any]] = [
    {"id": "idle", "label": "Idle / Membaca", "watts": 9.0, "hours": 8.0, "note": "Layar redup, tanpa beban berat"},
    {"id": "office", "label": "Mengetik / Browser", "watts": 16.0, "hours": 8.0, "note": "Beban kerja harian ringan"},
    {"id": "coding", "label": "Coding / AI Agent", "watts": 26.0, "hours": 8.0, "note": "IDE + Docker + beberapa tab"},
    {"id": "heavy", "label": "Build / Compile / Tes", "watts": 42.0, "hours": 4.0, "note": "CPU mendekati TDP penuh"},
    {"id": "adapter_max", "label": "Adaptor 65W Maksimal", "watts": 65.0, "hours": 3.0, "note": "Batas rating charger bawaan"},
    {"id": "monitor_ext", "label": "Monitor Eksternal 24\"", "watts": 24.0, "hours": 8.0, "note": "Perkiraan panel IPS 1080p"},
    {"id": "router", "label": "Router Wi-Fi (24 jam)", "watts": 10.0, "hours": 24.0, "note": "Menyala sepanjang hari"},
]

TIMEZONE_PRESETS: list[dict[str, Any]] = [
    {"id": "Asia/Jakarta", "label": "WIB — Asia/Jakarta (UTC+07:00)", "abbr": "WIB", "offset_minutes": 420},
    {"id": "Asia/Makassar", "label": "WITA — Asia/Makassar (UTC+08:00)", "abbr": "WITA", "offset_minutes": 480},
    {"id": "Asia/Jayapura", "label": "WIT — Asia/Jayapura (UTC+09:00)", "abbr": "WIT", "offset_minutes": 540},
    {"id": "UTC", "label": "UTC — Universal Time (UTC+00:00)", "abbr": "UTC", "offset_minutes": 0},
    {"id": "system", "label": "Ikuti Zona Waktu Sistem", "abbr": "SYS", "offset_minutes": None},
    {"id": "custom", "label": "Offset UTC Manual (Custom)", "abbr": "UTC", "offset_minutes": None},
]

_ID_DAYS = ["Senin", "Selasa", "Rabu", "Kamis", "Jumat", "Sabtu", "Minggu"]
_ID_DAYS_SHORT = ["Sen", "Sel", "Rab", "Kam", "Jum", "Sab", "Min"]
_ID_MONTHS = [
    "", "Januari", "Februari", "Maret", "April", "Mei", "Juni",
    "Juli", "Agustus", "September", "Oktober", "November", "Desember",
]
_ID_MONTHS_SHORT = [
    "", "Jan", "Feb", "Mar", "Apr", "Mei", "Jun",
    "Jul", "Agu", "Sep", "Okt", "Nov", "Des",
]

DEFAULT_CONFIG: dict[str, Any] = {
    "tariff_id": "r1_1300",
    "tariff_rp_per_kwh": 1444.70,
    "adapter_efficiency": 0.85,  # 85% AC->DC efficiency
    "baseline_w": 4.0,  # SSD, RAM, motherboard, Wi-Fi, fan baseline
    "display_min_w": 0.8,  # Screen power at ~0% brightness
    "display_max_w": 4.5,  # Screen power at 100% brightness
    "log_interval_sec": 5.0,
    "retention_days": 90,
    "co2_kg_per_kwh": CO2_KG_PER_KWH,
    "timezone": "Asia/Jakarta",
    "utc_offset_minutes": 420,
}


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return None


def _read_int(path: Path) -> int | None:
    raw = _read_text(path)
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _parse_uevent(path: Path) -> dict[str, str]:
    raw = _read_text(path)
    data: dict[str, str] = {}
    if not raw:
        return data
    for line in raw.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            data[k.strip()] = v.strip()
    return data


def load_config() -> dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        try:
            stored = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(stored, dict):
                cfg.update(stored)
        except (OSError, json.JSONDecodeError):
            pass
    return _sanitize_config(cfg)


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        num = float(val)
        return num if math.isfinite(num) else default
    except (TypeError, ValueError):
        return default


def _sanitize_config(cfg: dict[str, Any]) -> dict[str, Any]:
    out = dict(DEFAULT_CONFIG)
    out.update({k: v for k, v in cfg.items() if k in DEFAULT_CONFIG})
    out["tariff_id"] = str(out["tariff_id"])
    out["tariff_rp_per_kwh"] = max(0.0, _safe_float(out["tariff_rp_per_kwh"], DEFAULT_CONFIG["tariff_rp_per_kwh"]))
    out["adapter_efficiency"] = min(1.0, max(0.5, _safe_float(out["adapter_efficiency"], DEFAULT_CONFIG["adapter_efficiency"])))
    out["baseline_w"] = min(50.0, max(0.0, _safe_float(out["baseline_w"], DEFAULT_CONFIG["baseline_w"])))
    out["display_min_w"] = min(20.0, max(0.0, _safe_float(out["display_min_w"], DEFAULT_CONFIG["display_min_w"])))
    out["display_max_w"] = max(out["display_min_w"], min(30.0, _safe_float(out["display_max_w"], DEFAULT_CONFIG["display_max_w"])))
    out["log_interval_sec"] = min(60.0, max(1.0, _safe_float(out["log_interval_sec"], DEFAULT_CONFIG["log_interval_sec"])))
    out["retention_days"] = max(7, min(3650, int(_safe_float(out["retention_days"], DEFAULT_CONFIG["retention_days"]))))
    out["co2_kg_per_kwh"] = max(0.0, min(2.0, _safe_float(out["co2_kg_per_kwh"], DEFAULT_CONFIG["co2_kg_per_kwh"])))
    tz_val = str(out.get("timezone") or DEFAULT_CONFIG["timezone"]).strip()
    if tz_val not in ("system", "custom", "UTC"):
        try:
            ZoneInfo(tz_val)
        except ZoneInfoNotFoundError:
            tz_val = DEFAULT_CONFIG["timezone"]
    out["timezone"] = tz_val
    offset_min = _safe_int(out.get("utc_offset_minutes"), DEFAULT_CONFIG["utc_offset_minutes"])
    out["utc_offset_minutes"] = max(-720, min(840, offset_min))
    return out


def save_config(updates: dict[str, Any]) -> dict[str, Any]:
    cfg = load_config()
    cfg.update(updates)
    if "tariff_id" in updates and "tariff_rp_per_kwh" not in updates:
        for preset in PLN_TARIFFS:
            if preset["id"] == updates["tariff_id"] and preset["id"] != "custom":
                cfg["tariff_rp_per_kwh"] = preset["rate"]
                break
    if "timezone" in updates and "utc_offset_minutes" not in updates:
        for preset in TIMEZONE_PRESETS:
            if preset["id"] == updates["timezone"] and preset["offset_minutes"] is not None:
                cfg["utc_offset_minutes"] = preset["offset_minutes"]
                break
    clean = _sanitize_config(cfg)
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    tmp_path = CONFIG_PATH.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(clean, indent=2), encoding="utf-8")
    os.replace(tmp_path, CONFIG_PATH)
    return clean


def _format_utc_offset(offset_minutes: int) -> str:
    sign = "+" if offset_minutes >= 0 else "-"
    abs_min = abs(int(offset_minutes))
    return f"UTC{sign}{abs_min // 60:02d}:{abs_min % 60:02d}"


def resolve_tzinfo(cfg: dict[str, Any] | None = None) -> tuple[Any, str, str]:
    """Return (tzinfo, timezone_id, abbr) based on config."""
    c = cfg if cfg is not None else load_config()
    tz_id = str(c.get("timezone") or "Asia/Jakarta")
    if tz_id == "system":
        local_tz = datetime.now().astimezone().tzinfo or dt_timezone.utc
        abbr = datetime.now(local_tz).tzname() or "LOCAL"
        return local_tz, "system", abbr
    if tz_id == "custom":
        offset_min = max(-720, min(840, _safe_int(c.get("utc_offset_minutes"), 420)))
        tz = dt_timezone(timedelta(minutes=offset_min))
        return tz, "custom", _format_utc_offset(offset_min)
    if tz_id == "UTC":
        return dt_timezone.utc, "UTC", "UTC"
    try:
        tz = ZoneInfo(tz_id)
        abbr_map = {"Asia/Jakarta": "WIB", "Asia/Makassar": "WITA", "Asia/Jayapura": "WIT"}
        abbr = abbr_map.get(tz_id) or (datetime.now(tz).tzname() or tz_id)
        return tz, tz_id, abbr
    except ZoneInfoNotFoundError:
        return dt_timezone(timedelta(hours=7)), "Asia/Jakarta", "WIB"


def _format_id_date(dt: datetime, short: bool = False) -> str:
    day_name = (_ID_DAYS_SHORT if short else _ID_DAYS)[dt.weekday()]
    month_name = (_ID_MONTHS_SHORT if short else _ID_MONTHS)[dt.month]
    return f"{day_name}, {dt.day} {month_name} {dt.year}"


def _format_id_short_no_day(dt: datetime) -> str:
    return f"{dt.day} {_ID_MONTHS_SHORT[dt.month]} {dt.year}"


def format_date_key_info(date_key: str) -> dict[str, str]:
    try:
        d = datetime.strptime(date_key, "%Y-%m-%d")
        return {
            "day_name": _ID_DAYS[d.weekday()],
            "day_short": _ID_DAYS_SHORT[d.weekday()],
            "date_label": f"{d.day} {_ID_MONTHS_SHORT[d.month]} {d.year}",
            "date_full": _format_id_date(d, short=False),
            "day_label": _format_id_date(d, short=True),
        }
    except ValueError:
        return {"day_name": "", "day_short": "", "date_label": date_key, "date_full": date_key, "day_label": date_key}


def get_time_info(cfg: dict[str, Any] | None = None, ts: float | None = None) -> dict[str, Any]:
    now_ts = time.time() if ts is None else float(ts)
    tz, tz_id, abbr = resolve_tzinfo(cfg)
    dt = datetime.fromtimestamp(now_ts, tz=tz)
    y_dt = dt - timedelta(days=1)
    offset_td = dt.utcoffset() or timedelta(0)
    offset_minutes = int(round(offset_td.total_seconds() / 60.0))
    offset_str = _format_utc_offset(offset_minutes)
    display_tz = abbr if abbr.startswith("UTC") else f"{abbr} ({offset_str})"
    return {
        "ts": now_ts,
        "timezone": tz_id,
        "abbr": abbr,
        "offset_minutes": offset_minutes,
        "offset_str": offset_str,
        "sql_modifier": f"{offset_minutes:+d} minutes",
        "tz_label": display_tz,
        "date_key": dt.strftime("%Y-%m-%d"),
        "yesterday_key": y_dt.strftime("%Y-%m-%d"),
        "day_name": _ID_DAYS[dt.weekday()],
        "day_short": _ID_DAYS_SHORT[dt.weekday()],
        "date_display": _format_id_date(dt, short=False),
        "date_short": _format_id_short_no_day(dt),
        "yesterday_display": _format_id_date(y_dt, short=True),
        "yesterday_short": _format_id_short_no_day(y_dt),
        "time_display": dt.strftime("%H:%M:%S"),
        "iso_datetime": dt.isoformat(),
    }


def get_day_bounds(
    cfg: dict[str, Any] | None = None,
    day_offset: int = 0,
    now_ts: float | None = None,
) -> tuple[float, float, str]:
    now_ts = time.time() if now_ts is None else float(now_ts)
    tz, _tz_id, _abbr = resolve_tzinfo(cfg)
    dt = datetime.fromtimestamp(now_ts, tz=tz)
    target_date = (dt + timedelta(days=day_offset)).date()
    start_dt = datetime(target_date.year, target_date.month, target_date.day, 0, 0, 0, tzinfo=tz)
    end_dt = start_dt + timedelta(days=1)
    return start_dt.timestamp(), end_dt.timestamp(), target_date.strftime("%Y-%m-%d")


class LoggerLock:
    """Non-blocking advisory file lock to prevent duplicate SQLite logging
    when multiple WattKu processes (e.g. web + gui + log) run concurrently.
    """

    def __init__(self, lock_path: Path = LOGGER_LOCK_PATH) -> None:
        self.lock_path = lock_path
        self._fd: int | None = None

    @property
    def held(self) -> bool:
        return self._fd is not None

    def acquire(self) -> bool:
        if self._fd is not None:
            return True
        try:
            self.lock_path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.ftruncate(fd, 0)
            os.write(fd, str(os.getpid()).encode("ascii"))
            self._fd = fd
            return True
        except OSError:
            if "fd" in locals():
                try:
                    os.close(fd)
                except OSError:
                    pass
            return False

    def release(self) -> None:
        if self._fd is None:
            return
        try:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
            os.close(self._fd)
        except OSError:
            pass
        self._fd = None


def detect_system_info() -> dict[str, Any]:
    vendor = _read_text(Path("/sys/devices/virtual/dmi/id/sys_vendor")) or ""
    product = _read_text(Path("/sys/devices/virtual/dmi/id/product_name")) or ""
    version = _read_text(Path("/sys/devices/virtual/dmi/id/product_version")) or ""
    dt_model = ""
    dt_path = Path("/proc/device-tree/model")
    if dt_path.exists():
        try:
            dt_model = dt_path.read_text(encoding="utf-8", errors="ignore").replace("\x00", "").strip()
        except OSError:
            dt_model = ""

    if dt_model and not product:
        model_display = dt_model
        product = dt_model
    elif version and "LENOVO" in vendor.upper():
        model_display = version
    elif vendor or product:
        model_display = f"{vendor} {product}".strip()
    else:
        model_display = platform.node() or "Linux System"

    cpu_model = ""
    cpu_info = _read_text(Path("/proc/cpuinfo"))
    if cpu_info:
        for key in ("model name", "Model", "Hardware", "Processor"):
            for line in cpu_info.splitlines():
                if line.lower().startswith(f"{key.lower()}"):
                    parts = line.split(":", 1)
                    if len(parts) == 2 and parts[0].strip().lower() == key.lower() and parts[1].strip():
                        cpu_model = parts[1].strip()
                        break
            if cpu_model:
                break
    if not cpu_model:
        cpu_model = platform.machine() or "Unknown CPU"

    return {
        "vendor": vendor or "Unknown",
        "product": product or model_display,
        "version": version,
        "model_display": model_display,
        "cpu_model": cpu_model,
        "cpu_count": os.cpu_count() or 1,
        "arch": platform.machine() or "unknown",
        "has_battery": _find_battery_path() is not None,
    }


def _find_rapl_domains_with_status() -> tuple[dict[str, tuple[Path, int]], str]:
    """Return (domain_map, status) where status is 'ok', 'permission_denied', or 'unavailable'."""
    domains: dict[str, tuple[Path, int]] = {}
    if not RAPL_BASE.exists():
        return domains, "unavailable"
    saw_energy_file = False
    for entry in sorted(RAPL_BASE.iterdir()):
        # Support intel-rapl:* and amd-rapl:* while ignoring -mmio duplicates
        if "-mmio" in entry.name or ":" not in entry.name:
            continue
        name = _read_text(entry / "name")
        energy_path = entry / "energy_uj"
        if not name or not energy_path.exists():
            continue
        saw_energy_file = True
        val = _read_int(energy_path)
        if val is None:
            continue
        max_range = _read_int(entry / "max_energy_range_uj") or (1 << 32)
        if name not in domains:
            domains[name] = (energy_path, max_range)
    if domains:
        return domains, "ok"
    if saw_energy_file:
        return domains, "permission_denied"
    return domains, "unavailable"


def _find_rapl_domains() -> dict[str, tuple[Path, int]]:
    """Return mapping of domain name -> (energy_uj_path, max_energy_range_uj)."""
    domains, _ = _find_rapl_domains_with_status()
    return domains


def _find_battery_path() -> Path | None:
    if not POWER_SUPPLY_DIR.exists():
        return None
    fallback: Path | None = None
    for entry in sorted(POWER_SUPPLY_DIR.iterdir()):
        ptype = _read_text(entry / "type")
        if not ptype or ptype.lower() != "battery":
            continue
        scope = _read_text(entry / "scope")
        if scope and scope.lower() == "device":
            continue
        if entry.name.startswith("BAT"):
            return entry
        if fallback is None:
            fallback = entry
    return fallback


def _find_ac_paths() -> list[Path]:
    paths: list[Path] = []
    if not POWER_SUPPLY_DIR.exists():
        return paths
    usb_paths: list[Path] = []
    for entry in sorted(POWER_SUPPLY_DIR.iterdir()):
        t = _read_text(entry / "type")
        if not t:
            continue
        tl = t.lower()
        if tl == "mains":
            paths.append(entry)
        elif tl in ("usb", "usb_pd", "usb_c") and (entry / "online").exists():
            usb_paths.append(entry)
    return paths if paths else usb_paths


def _find_backlight_path() -> Path | None:
    if not BACKLIGHT_BASE.exists():
        return None
    candidates = sorted(BACKLIGHT_BASE.iterdir())
    return candidates[0] if candidates else None


def _find_amdgpu_devices() -> list[dict[str, Any]]:
    """Return list of AMD GPU descriptors with hwmon power/temp/util paths."""
    devices: list[dict[str, Any]] = []
    if not DRM_BASE.exists():
        return devices
    seen: set[Path] = set()
    for card in sorted(DRM_BASE.iterdir()):
        if not card.name.startswith("card") or "-" in card.name:
            continue
        hwmon_root = card / "device" / "hwmon"
        if not hwmon_root.exists():
            continue
        for hm in sorted(hwmon_root.iterdir()):
            name = (_read_text(hm / "name") or "").strip().lower()
            if name != "amdgpu":
                continue
            for fname in ("power1_average", "power1_input"):
                p = hm / fname
                if p.exists() and p not in seen:
                    seen.add(p)
                    label = _read_text(card / "device" / "product_name") or "AMD Radeon GPU"
                    devices.append({
                        "label": label.strip(),
                        "card": card,
                        "hwmon": hm,
                        "power_path": p,
                    })
                    break
    return devices


def _find_nvidia_drm_cards() -> list[Path]:
    """Return DRM card paths whose PCI vendor is NVIDIA (0x10de)."""
    cards: list[Path] = []
    if not DRM_BASE.exists():
        return cards
    for card in sorted(DRM_BASE.iterdir()):
        if not card.name.startswith("card") or "-" in card.name:
            continue
        vendor = (_read_text(card / "device" / "vendor") or "").strip().lower()
        if vendor == "0x10de":
            cards.append(card)
    return cards


def _is_drm_card_suspended(card: Path) -> bool:
    status = (_read_text(card / "device" / "power" / "runtime_status") or "").strip().lower()
    return status == "suspended"


def _find_igpu_drm_card() -> Path | None:
    """Return Intel iGPU DRM card path exposing gt_cur_freq_mhz."""
    if not DRM_BASE.exists():
        return None
    for card in sorted(DRM_BASE.iterdir()):
        if not card.name.startswith("card") or "-" in card.name:
            continue
        if (card / "gt_cur_freq_mhz").exists():
            return card
    return None


def _find_usbc_pd_paths() -> list[Path]:
    """Return power_supply entries for USB / USB-C Power Delivery."""
    paths: list[Path] = []
    if not POWER_SUPPLY_DIR.exists():
        return paths
    for entry in sorted(POWER_SUPPLY_DIR.iterdir()):
        t = (_read_text(entry / "type") or "").strip().lower()
        if t in ("usb", "usb_pd", "usb_c"):
            paths.append(entry)
    return paths


def _find_kbd_backlight_path() -> Path | None:
    """Return sysfs LED path for keyboard backlight if present."""
    if not LEDS_BASE.exists():
        return None
    for entry in sorted(LEDS_BASE.iterdir()):
        n = entry.name.lower()
        if "kbd_backlight" in n or "keyboard" in n:
            if (entry / "brightness").exists() and (entry / "max_brightness").exists():
                return entry
    return None


def _query_nvidia_smi() -> dict[str, Any] | None:
    """Query NVIDIA GPU power, temp, utilization, pstate, and graphics clock in one call."""
    if not shutil.which("nvidia-smi"):
        return None
    try:
        res = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=name,power.draw,temperature.gpu,utilization.gpu,utilization.memory,pstate,clocks.current.graphics",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0 or not res.stdout.strip():
        return None
    names: list[str] = []
    total_w = 0.0
    max_temp: float | None = None
    max_util: float | None = None
    max_mem: float | None = None
    pstate = ""
    clock_mhz: int | None = None
    for line in res.stdout.strip().splitlines():
        parts = [p.strip() for p in line.split(",")]
        if not parts:
            continue
        if parts[0]:
            names.append(parts[0])
        if len(parts) >= 2:
            val = _safe_float(parts[1], -1.0)
            if val >= 0.0:
                total_w += val
        if len(parts) >= 3:
            t = _safe_float(parts[2], -999.0)
            if -50.0 < t < 150.0:
                max_temp = t if max_temp is None else max(max_temp, t)
        if len(parts) >= 4:
            u = _safe_float(parts[3], -1.0)
            if 0.0 <= u <= 100.0:
                max_util = u if max_util is None else max(max_util, u)
        if len(parts) >= 5:
            m = _safe_float(parts[4], -1.0)
            if 0.0 <= m <= 100.0:
                max_mem = m if max_mem is None else max(max_mem, m)
        if len(parts) >= 6 and not pstate and parts[5] not in ("", "[N/A]", "N/A"):
            pstate = parts[5]
        if len(parts) >= 7 and clock_mhz is None:
            c = _safe_float(parts[6], -1.0)
            if c >= 0.0:
                clock_mhz = int(round(c))
    if not names:
        return None
    label = names[0] if len(names) == 1 else f"{names[0]} (+{len(names) - 1})"
    return {
        "name": label,
        "power_w": round(total_w, 2),
        "temp_c": round(max_temp, 1) if max_temp is not None else None,
        "util_pct": round(max_util, 1) if max_util is not None else None,
        "mem_pct": round(max_mem, 1) if max_mem is not None else None,
        "pstate": pstate,
        "clock_mhz": clock_mhz,
    }


def _read_cpu_freq_and_profile() -> dict[str, Any]:
    """Read live CPU clock (avg/max MHz), governor, EPP, turbo status, and platform profile."""
    freqs_khz: list[int] = []
    if CPU_BASE.exists():
        for entry in CPU_BASE.iterdir():
            name = entry.name
            if not name.startswith("cpu") or not name[3:].isdigit():
                continue
            val = _read_int(entry / "cpufreq" / "scaling_cur_freq")
            if val and val > 0:
                freqs_khz.append(val)
    avg_mhz = int(round((sum(freqs_khz) / len(freqs_khz)) / 1000.0)) if freqs_khz else 0
    max_mhz = int(round(max(freqs_khz) / 1000.0)) if freqs_khz else 0

    cpu0_cpufreq = CPU_BASE / "cpu0" / "cpufreq"
    governor = _read_text(cpu0_cpufreq / "scaling_governor") or ""
    epp = _read_text(cpu0_cpufreq / "energy_performance_preference") or ""

    turbo: bool | None = None
    no_turbo = _read_int(CPU_BASE / "intel_pstate" / "no_turbo")
    if no_turbo is not None:
        turbo = no_turbo == 0
    else:
        boost = _read_int(CPU_BASE / "cpufreq" / "boost")
        if boost is not None:
            turbo = boost == 1

    platform_profile = _read_text(PLATFORM_PROFILE_PATH) or ""
    return {
        "avg_mhz": avg_mhz,
        "max_mhz": max_mhz,
        "governor": governor,
        "epp": epp,
        "turbo": turbo,
        "platform_profile": platform_profile,
    }


def _read_hwmon_temps_and_fans() -> tuple[list[dict[str, Any]], list[dict[str, Any]], float | None, float | None]:
    """Read categorized component temperatures and fan speeds from /sys/class/hwmon."""
    temps: list[dict[str, Any]] = []
    fans: list[dict[str, Any]] = []
    cpu_temp_c: float | None = None
    nvme_temp_c: float | None = None
    seen_ids: set[str] = set()

    def _add_temp(tid: str, label: str, temp_c: float, source: str) -> None:
        if tid in seen_ids or not (-20.0 <= temp_c <= 140.0):
            return
        seen_ids.add(tid)
        temps.append({
            "id": tid,
            "label": label,
            "temp_c": round(temp_c, 1),
            "source": source,
        })

    if HWMON_BASE.exists():
        for hm in sorted(HWMON_BASE.iterdir()):
            hname = (_read_text(hm / "name") or "").strip()
            hlow = hname.lower()

            # Fans
            for fan_in in sorted(hm.glob("fan*_input")):
                rpm = _read_int(fan_in)
                if rpm is None or rpm < 0:
                    continue
                idx = fan_in.name.replace("fan", "").replace("_input", "")
                label = _read_text(hm / f"fan{idx}_label") or f"Fan {idx}"
                max_rpm = _read_int(hm / f"fan{idx}_max")
                fans.append({
                    "id": f"{hlow}_fan{idx}",
                    "label": label,
                    "rpm": rpm,
                    "max_rpm": max_rpm if (max_rpm and max_rpm > 0) else None,
                    "source": hname,
                })

            # Temperatures
            temp_inputs = sorted(hm.glob("temp*_input"))
            if not temp_inputs:
                continue

            if hlow in ("coretemp", "k10temp", "zenpower", "cpu_thermal"):
                chosen_mc: int | None = None
                for tp in temp_inputs:
                    idx = tp.name.replace("temp", "").replace("_input", "")
                    lbl = (_read_text(hm / f"temp{idx}_label") or "").lower()
                    val = _read_int(tp)
                    if val is None or val <= 0:
                        continue
                    if any(k in lbl for k in ("package", "tctl", "tdie")):
                        chosen_mc = val
                        break
                    if chosen_mc is None:
                        chosen_mc = val
                if chosen_mc is not None:
                    cpu_temp_c = round(chosen_mc / 1000.0, 1)
                    _add_temp("cpu", "CPU Package", cpu_temp_c, hname)

            elif hlow == "nvme":
                chosen_mc = None
                for tp in temp_inputs:
                    idx = tp.name.replace("temp", "").replace("_input", "")
                    lbl = (_read_text(hm / f"temp{idx}_label") or "").lower()
                    val = _read_int(tp)
                    if val is None or val <= 0:
                        continue
                    if "composite" in lbl:
                        chosen_mc = val
                        break
                    if chosen_mc is None:
                        chosen_mc = val
                if chosen_mc is not None:
                    tc = round(chosen_mc / 1000.0, 1)
                    if nvme_temp_c is None:
                        nvme_temp_c = tc
                    tid = "nvme" if "nvme" not in seen_ids else f"nvme_{hm.name}"
                    lbl = "NVMe SSD" if tid == "nvme" else f"NVMe ({hm.name})"
                    _add_temp(tid, lbl, tc, hname)

            elif hlow.startswith("pch"):
                val = _read_int(temp_inputs[0])
                if val is not None and val > 0:
                    _add_temp("pch", "Chipset (PCH)", val / 1000.0, hname)

            elif any(hlow.startswith(p) for p in ("iwlwifi", "mt79", "ath", "rtw")):
                val = _read_int(temp_inputs[0])
                if val is not None and val > 0:
                    _add_temp("wifi", "Wi-Fi", val / 1000.0, hname)

            elif any(k in hlow for k in ("dell_smm", "thinkpad", "asus", "nct", "it87", "applesmc")):
                valid_c: list[float] = []
                for tp in temp_inputs:
                    val = _read_int(tp)
                    if val is not None and 5000 <= val <= 125000:
                        valid_c.append(val / 1000.0)
                if valid_c:
                    _add_temp("board", "Board / Sasis", max(valid_c), hname)

    # Fallback CPU temp via /sys/class/thermal if coretemp/k10temp unavailable (e.g. Raspberry Pi / SBC)
    if cpu_temp_c is None and THERMAL_BASE.exists():
        for tz in sorted(THERMAL_BASE.glob("thermal_zone*")):
            ttype = (_read_text(tz / "type") or "").lower()
            if any(k in ttype for k in ("x86_pkg_temp", "cpu-thermal", "cpu_thermal", "soc_thermal", "acpitz")):
                val = _read_int(tz / "temp")
                if val is not None and 5000 <= val <= 125000:
                    cpu_temp_c = round(val / 1000.0, 1)
                    _add_temp("cpu", "CPU / SoC", cpu_temp_c, ttype)
                    break

    return temps, fans, cpu_temp_c, nvme_temp_c


def _read_device_batteries() -> list[dict[str, Any]]:
    """Read peripheral device batteries (wireless mouse, keyboard, headset) from power_supply."""
    devices: list[dict[str, Any]] = []
    if not POWER_SUPPLY_DIR.exists():
        return devices
    for entry in sorted(POWER_SUPPLY_DIR.iterdir()):
        ptype = (_read_text(entry / "type") or "").strip().lower()
        if ptype != "battery":
            continue
        scope = (_read_text(entry / "scope") or "").strip().lower()
        if scope != "device":
            continue
        ue = _parse_uevent(entry / "uevent")
        model = ue.get("POWER_SUPPLY_MODEL_NAME") or entry.name
        mfr = ue.get("POWER_SUPPLY_MANUFACTURER") or ""
        pct_raw = ue.get("POWER_SUPPLY_CAPACITY")
        pct = _safe_int(pct_raw) if pct_raw is not None and pct_raw.isdigit() else None
        cap_level = ue.get("POWER_SUPPLY_CAPACITY_LEVEL") or ""
        status = ue.get("POWER_SUPPLY_STATUS") or "Unknown"
        online_raw = ue.get("POWER_SUPPLY_ONLINE")
        online = True if online_raw is None else (_safe_int(online_raw) == 1)
        devices.append({
            "id": entry.name,
            "name": model,
            "manufacturer": mfr,
            "status": status,
            "online": online,
            "pct": pct,
            "capacity_level": cap_level,
        })
    return devices


class _ProcCpuTracker:
    def __init__(self) -> None:
        self._prev_total = 0
        self._prev_idle = 0
        self.sample()

    def sample(self) -> float:
        raw = _read_text(Path("/proc/stat"))
        if not raw:
            return 0.0
        first = raw.splitlines()[0].split()
        if len(first) < 5 or first[0] != "cpu":
            return 0.0
        nums = [int(x) for x in first[1:9]]
        idle = nums[3] + (nums[4] if len(nums) > 4 else 0)
        total = sum(nums)
        dt = total - self._prev_total
        di = idle - self._prev_idle
        self._prev_total = total
        self._prev_idle = idle
        if dt <= 0:
            return 0.0
        return max(0.0, min(100.0, (dt - di) / dt * 100.0))


def _read_ram_percent() -> tuple[float, float, float]:
    """Return (used_pct, used_gib, total_gib)."""
    raw = _read_text(Path("/proc/meminfo"))
    if not raw:
        return (0.0, 0.0, 0.0)
    kv: dict[str, int] = {}
    for line in raw.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            parts = v.strip().split()
            if parts and parts[0].isdigit():
                kv[k.strip()] = int(parts[0])
    total_kb = kv.get("MemTotal", 0)
    avail_kb = kv.get("MemAvailable", kv.get("MemFree", 0))
    if total_kb <= 0:
        return (0.0, 0.0, 0.0)
    used_kb = max(0, total_kb - avail_kb)
    return (
        used_kb / total_kb * 100.0,
        used_kb / (1024 * 1024),
        total_kb / (1024 * 1024),
    )


@dataclass
class PowerSample:
    ts: float
    dt: float
    source_mode: str  # "battery" | "charging" | "ac_idle"
    source_label: str
    ac_online: bool
    bat_status: str
    bat_charge_type: str
    bat_pct: int
    bat_voltage_v: float
    bat_power_w: float
    bat_energy_now_wh: float
    bat_energy_full_wh: float
    bat_energy_design_wh: float
    bat_health_pct: float
    bat_cycle_count: int
    bat_model: str
    bat_manufacturer: str
    bat_eta_hours: float | None
    pkg_w: float
    core_w: float
    uncore_w: float
    psys_raw_w: float
    psys_ignored: bool
    brightness_pct: float
    display_w: float
    baseline_w: float
    dc_total_w: float
    adapter_loss_w: float
    adapter_efficiency: float
    wall_w: float
    cpu_pct: float
    ram_pct: float
    ram_used_gib: float
    ram_total_gib: float
    tariff_rp_per_kwh: float
    cost_rp_per_hour: float
    energy_wh_delta: float
    cost_rp_delta: float
    has_battery: bool = True
    has_backlight: bool = True
    rapl_status: str = "ok"
    dram_w: float = 0.0
    dgpu_w: float = 0.0
    dgpu_name: str = ""
    psys_used: bool = False
    config_baseline_w: float = 4.0
    cpu_pl1_w: float | None = None
    dgpu_state: str = "unavailable"
    dgpu_temp_c: float | None = None
    dgpu_util_pct: float | None = None
    dgpu_mem_pct: float | None = None
    dgpu_pstate: str = ""
    dgpu_clock_mhz: int | None = None
    usbc_pd_present: bool = False
    usbc_pd_online: bool = False
    usbc_pd_status: str = ""
    usbc_pd_voltage_v: float = 0.0
    usbc_pd_current_a: float = 0.0
    usbc_pd_w: float = 0.0
    kbd_backlight_level: int | None = None
    kbd_backlight_max: int | None = None
    cpu_temp_c: float | None = None
    nvme_temp_c: float | None = None
    cpu_freq_mhz: int = 0
    cpu_freq_max_mhz: int = 0
    cpu_governor: str = ""
    cpu_epp: str = ""
    cpu_turbo: bool | None = None
    platform_profile: str = ""
    igpu_freq_mhz: int | None = None
    igpu_max_freq_mhz: int | None = None
    temps: list[dict[str, Any]] = field(default_factory=list)
    fans: list[dict[str, Any]] = field(default_factory=list)
    device_batteries: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class PowerSensor:
    """Thread-safe reader for Linux power sensors with RAPL wraparound handling."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._rapl, self._rapl_status = _find_rapl_domains_with_status()
        self._bat_path = _find_battery_path()
        self._ac_paths = _find_ac_paths()
        self._backlight_path = _find_backlight_path()
        self._usbc_pd_paths = _find_usbc_pd_paths()
        self._kbd_backlight_path = _find_kbd_backlight_path()
        self._igpu_card = _find_igpu_drm_card()
        self._amdgpu_devices = _find_amdgpu_devices()
        self._nvidia_cards = _find_nvidia_drm_cards()
        self._has_nvidia = False
        self._dgpu_name = ""
        if self._amdgpu_devices:
            self._dgpu_name = self._amdgpu_devices[0]["label"]
        elif shutil.which("nvidia-smi"):
            if self._nvidia_cards and all(_is_drm_card_suspended(c) for c in self._nvidia_cards):
                self._has_nvidia = True
                self._dgpu_name = "NVIDIA GPU"
            else:
                nv = _query_nvidia_smi()
                if nv is not None:
                    self._has_nvidia = True
                    self._dgpu_name = nv["name"]
        self._cpu = _ProcCpuTracker()
        self._last_ts = time.monotonic()
        self._last_energy: dict[str, int] = {}
        for name, (path, _) in self._rapl.items():
            val = _read_int(path)
            if val is not None:
                self._last_energy[name] = val

    def _read_rapl_watts(self, now_mono: float, dt: float) -> dict[str, float]:
        watts: dict[str, float] = {}
        for name, (path, max_range) in self._rapl.items():
            cur = _read_int(path)
            if cur is None:
                watts[name] = 0.0
                continue
            prev = self._last_energy.get(name)
            self._last_energy[name] = cur
            if prev is None or dt <= 0.05:
                watts[name] = 0.0
                continue
            diff = cur - prev
            if diff < 0:
                diff += max_range
            w = (diff / 1_000_000.0) / dt
            # Sanity clamp for Intel mobile laptops
            watts[name] = round(w, 3) if 0.0 <= w <= 250.0 else 0.0
        return watts

    def _read_battery(self) -> dict[str, Any]:
        if not self._bat_path:
            return {
                "status": "Tidak terdeteksi",
                "charge_type": "N/A",
                "pct": 0,
                "voltage_v": 0.0,
                "power_w": 0.0,
                "energy_now_wh": 0.0,
                "energy_full_wh": 0.0,
                "energy_design_wh": 0.0,
                "health_pct": 0.0,
                "cycle_count": 0,
                "model": "-",
                "manufacturer": "-",
            }
        ue = _parse_uevent(self._bat_path / "uevent")
        voltage_v = _safe_int(ue.get("POWER_SUPPLY_VOLTAGE_NOW")) / 1_000_000.0
        power_now_uw = _safe_int(ue.get("POWER_SUPPLY_POWER_NOW"))
        if power_now_uw == 0 and "POWER_SUPPLY_CURRENT_NOW" in ue:
            cur_ua = _safe_int(ue.get("POWER_SUPPLY_CURRENT_NOW"))
            power_now_uw = int(cur_ua * voltage_v)
        power_w = abs(power_now_uw) / 1_000_000.0

        energy_now_wh = _safe_int(ue.get("POWER_SUPPLY_ENERGY_NOW")) / 1_000_000.0
        energy_full_wh = _safe_int(ue.get("POWER_SUPPLY_ENERGY_FULL")) / 1_000_000.0
        energy_design_wh = _safe_int(ue.get("POWER_SUPPLY_ENERGY_FULL_DESIGN")) / 1_000_000.0
        if energy_full_wh == 0 and "POWER_SUPPLY_CHARGE_FULL" in ue:
            v_des = _safe_int(ue.get("POWER_SUPPLY_VOLTAGE_MIN_DESIGN")) / 1_000_000.0
            if v_des > 0:
                energy_now_wh = (_safe_int(ue.get("POWER_SUPPLY_CHARGE_NOW")) / 1_000_000.0) * v_des
                energy_full_wh = (_safe_int(ue.get("POWER_SUPPLY_CHARGE_FULL")) / 1_000_000.0) * v_des
                energy_design_wh = (_safe_int(ue.get("POWER_SUPPLY_CHARGE_FULL_DESIGN")) / 1_000_000.0) * v_des

        health_pct = (energy_full_wh / energy_design_wh * 100.0) if energy_design_wh > 0 else 0.0
        return {
            "status": ue.get("POWER_SUPPLY_STATUS", "Unknown"),
            "charge_type": ue.get("POWER_SUPPLY_CHARGE_TYPES", ue.get("POWER_SUPPLY_CHARGE_TYPE", "Standard")),
            "pct": _safe_int(ue.get("POWER_SUPPLY_CAPACITY")),
            "voltage_v": round(voltage_v, 2),
            "power_w": round(power_w, 3),
            "energy_now_wh": round(energy_now_wh, 2),
            "energy_full_wh": round(energy_full_wh, 2),
            "energy_design_wh": round(energy_design_wh, 2),
            "health_pct": round(health_pct, 1),
            "cycle_count": _safe_int(ue.get("POWER_SUPPLY_CYCLE_COUNT")),
            "model": ue.get("POWER_SUPPLY_MODEL_NAME", "-"),
            "manufacturer": ue.get("POWER_SUPPLY_MANUFACTURER", "-"),
        }

    def _read_ac_online(self) -> bool:
        for path in self._ac_paths:
            val = _read_int(path / "online")
            if val == 1:
                return True
        return False

    def _read_brightness_pct(self) -> float:
        if not self._backlight_path:
            return 0.0
        cur = _read_int(self._backlight_path / "brightness")
        mx = _read_int(self._backlight_path / "max_brightness")
        if cur is None or not mx or mx <= 0:
            return 0.0
        return round(max(0.0, min(100.0, cur / mx * 100.0)), 1)

    def _read_dgpu(self) -> dict[str, Any]:
        empty: dict[str, Any] = {
            "w": 0.0,
            "name": self._dgpu_name,
            "state": "unavailable",
            "temp_c": None,
            "util_pct": None,
            "mem_pct": None,
            "pstate": "",
            "clock_mhz": None,
        }
        if self._amdgpu_devices:
            if all(_is_drm_card_suspended(d["card"]) for d in self._amdgpu_devices):
                empty["state"] = "suspended"
                return empty
            total_w = 0.0
            max_temp: float | None = None
            max_util: float | None = None
            clock_mhz: int | None = None
            for d in self._amdgpu_devices:
                if _is_drm_card_suspended(d["card"]):
                    continue
                uw = _read_int(d["power_path"])
                if uw is not None and uw >= 0:
                    total_w += uw / 1_000_000.0
                t_mc = _read_int(d["hwmon"] / "temp1_input")
                if t_mc is not None and 0 < t_mc < 150000:
                    tc = round(t_mc / 1000.0, 1)
                    max_temp = tc if max_temp is None else max(max_temp, tc)
                busy = _read_int(d["card"] / "device" / "gpu_busy_percent")
                if busy is not None and 0 <= busy <= 100:
                    max_util = float(busy) if max_util is None else max(max_util, float(busy))
                freq_hz = _read_int(d["hwmon"] / "freq1_input")
                if freq_hz is not None and freq_hz > 0 and clock_mhz is None:
                    clock_mhz = int(round(freq_hz / 1_000_000.0))
            return {
                "w": round(total_w, 2),
                "name": self._dgpu_name,
                "state": "active",
                "temp_c": max_temp,
                "util_pct": max_util,
                "mem_pct": None,
                "pstate": "",
                "clock_mhz": clock_mhz,
            }
        if self._has_nvidia:
            # Guard RTD3: never call nvidia-smi when NVIDIA GPU is in D3cold runtime suspend
            if self._nvidia_cards and all(_is_drm_card_suspended(c) for c in self._nvidia_cards):
                empty["state"] = "suspended"
                return empty
            nv = _query_nvidia_smi()
            if nv is not None:
                self._dgpu_name = nv["name"]
                return {
                    "w": nv["power_w"],
                    "name": nv["name"],
                    "state": "active",
                    "temp_c": nv["temp_c"],
                    "util_pct": nv["util_pct"],
                    "mem_pct": nv["mem_pct"],
                    "pstate": nv["pstate"],
                    "clock_mhz": nv["clock_mhz"],
                }
            return empty
        return empty

    def _read_usbc_pd(self) -> dict[str, Any]:
        if not self._usbc_pd_paths:
            return {
                "present": False,
                "online": False,
                "status": "",
                "voltage_v": 0.0,
                "current_a": 0.0,
                "w": 0.0,
            }
        chosen: dict[str, Any] | None = None
        for p in self._usbc_pd_paths:
            ue = _parse_uevent(p / "uevent")
            online = _safe_int(ue.get("POWER_SUPPLY_ONLINE")) == 1
            v = _safe_int(ue.get("POWER_SUPPLY_VOLTAGE_NOW")) / 1_000_000.0
            a = abs(_safe_int(ue.get("POWER_SUPPLY_CURRENT_NOW"))) / 1_000_000.0
            w = v * a
            info = {
                "present": True,
                "online": online,
                "status": ue.get("POWER_SUPPLY_STATUS", ""),
                "voltage_v": round(v, 2),
                "current_a": round(a, 2),
                "w": round(w, 2),
            }
            if online or w > 0.1:
                return info
            if chosen is None:
                chosen = info
        return chosen or {
            "present": False,
            "online": False,
            "status": "",
            "voltage_v": 0.0,
            "current_a": 0.0,
            "w": 0.0,
        }

    def _read_kbd_backlight(self) -> tuple[int | None, int | None]:
        if not self._kbd_backlight_path:
            return None, None
        cur = _read_int(self._kbd_backlight_path / "brightness")
        mx = _read_int(self._kbd_backlight_path / "max_brightness")
        if cur is None or not mx or mx <= 0:
            return None, None
        return cur, mx

    def _read_igpu_freq(self) -> tuple[int | None, int | None]:
        if not self._igpu_card:
            return None, None
        cur = _read_int(self._igpu_card / "gt_cur_freq_mhz")
        mx = _read_int(self._igpu_card / "gt_max_freq_mhz")
        return cur, mx

    def _read_cpu_pl1_w(self) -> float | None:
        pkg = self._rapl.get("package-0")
        if not pkg:
            return None
        pl_uw = _read_int(pkg[0].parent / "constraint_0_power_limit_uw")
        if pl_uw and pl_uw > 0:
            return round(pl_uw / 1_000_000.0, 1)
        return None

    def read(self, cfg: dict[str, Any] | None = None, integrate: bool = True) -> PowerSample:
        cfg = cfg or load_config()
        with self._lock:
            now_wall = time.time()
            now_mono = time.monotonic()
            dt = now_mono - self._last_ts
            if dt < 0.05:
                # Avoid tiny division spikes; wait briefly only on very rapid consecutive reads
                time.sleep(0.15)
                now_mono = time.monotonic()
                now_wall = time.time()
                dt = now_mono - self._last_ts
            self._last_ts = now_mono

            rapl_w = self._read_rapl_watts(now_mono, dt)
            bat = self._read_battery()
            ac_online = self._read_ac_online()
            brightness_pct = self._read_brightness_pct()
            dgpu = self._read_dgpu()
            usbc_pd = self._read_usbc_pd()
            kbd_cur, kbd_max = self._read_kbd_backlight()
            igpu_cur_mhz, igpu_max_mhz = self._read_igpu_freq()
            cpu_pl1_w = self._read_cpu_pl1_w()
            cpu_prof = _read_cpu_freq_and_profile()
            temps, fans, cpu_temp_c, nvme_temp_c = _read_hwmon_temps_and_fans()
            dev_bats = _read_device_batteries()
            cpu_pct = round(self._cpu.sample(), 1)
            ram_pct, ram_used_gib, ram_total_gib = _read_ram_percent()

        dgpu_w = float(dgpu["w"])
        dgpu_name = str(dgpu["name"])
        dgpu_temp_c = dgpu["temp_c"]
        if dgpu_temp_c is not None:
            temps.append({
                "id": "dgpu",
                "label": "dGPU",
                "temp_c": dgpu_temp_c,
                "source": dgpu_name or ("nvidia-smi" if self._has_nvidia else "amdgpu"),
            })
        _temp_order = {"cpu": 0, "dgpu": 1, "nvme": 2, "pch": 3, "wifi": 4, "board": 5}
        temps.sort(key=lambda t: (_temp_order.get(t["id"].split("_")[0], 99), t["label"]))

        pkg_w = rapl_w.get("package-0", 0.0)
        core_w = rapl_w.get("core", 0.0)
        uncore_w = rapl_w.get("uncore", 0.0)
        dram_w = rapl_w.get("dram", 0.0)
        psys_raw_w = rapl_w.get("psys", 0.0)
        # Validate psys (MSR_PLATFORM_ENERGY_COUNTER): on some laptops (e.g. IdeaPad 5 14ITL05),
        # psys reports ~0.08 W and does not track full platform draw. Use psys only when it
        # meaningfully exceeds CPU package + DRAM draw.
        psys_valid = "psys" in rapl_w and psys_raw_w >= max(1.5, pkg_w + dram_w + 0.2)
        psys_ignored = "psys" in rapl_w and not psys_valid
        psys_used = psys_valid

        disp_min = float(cfg["display_min_w"])
        disp_max = float(cfg["display_max_w"])
        has_battery = self._bat_path is not None
        has_backlight = self._backlight_path is not None
        display_w = (
            round(disp_min + (disp_max - disp_min) * (brightness_pct / 100.0), 2)
            if has_backlight
            else 0.0
        )
        config_baseline_w = float(cfg["baseline_w"])
        if psys_used:
            measured_sub = pkg_w + dram_w + dgpu_w + display_w
            if psys_raw_w >= measured_sub:
                effective_other_w = max(0.0, psys_raw_w - measured_sub)
                dc_system_est_w = psys_raw_w
            else:
                # dGPU or display rail likely bypasses psys on this board
                effective_other_w = max(0.0, psys_raw_w - pkg_w - dram_w)
                dc_system_est_w = pkg_w + dram_w + dgpu_w + display_w + effective_other_w
        else:
            effective_other_w = config_baseline_w
            dc_system_est_w = pkg_w + dram_w + dgpu_w + display_w + effective_other_w

        baseline_w = effective_other_w
        eff = float(cfg["adapter_efficiency"])

        bat_status = bat["status"]
        bat_w = bat["power_w"]
        eta_hours: float | None = None

        if not has_battery:
            # Desktop PC, Mini PC, Raspberry Pi / SBC, or VM without a battery
            if self._ac_paths:
                ac_online = self._read_ac_online()
            else:
                ac_online = True
            source_mode = "ac_idle"
            source_label = "Listrik AC (PC / SBC)"
            dc_total_w = dc_system_est_w
            wall_w = dc_total_w / eff
            adapter_loss_w = max(0.0, wall_w - dc_total_w)
        elif not ac_online or bat_status.lower() == "discharging":
            source_mode = "battery"
            source_label = "Baterai (DC Langsung)"
            # Use battery power_now if valid, else fall back to RAPL/PSys estimate
            dc_total_w = bat_w if bat_w > 0.5 else dc_system_est_w
            wall_w = dc_total_w
            adapter_loss_w = 0.0
            if bat_w > 0.5 and bat["energy_now_wh"] > 0:
                eta_hours = round(bat["energy_now_wh"] / bat_w, 2)
        elif bat_status.lower() == "charging" and bat_w > 0.5:
            source_mode = "charging"
            source_label = "Charger Aktif (Mengisi Baterai)"
            dc_system_w = dc_system_est_w
            dc_total_w = dc_system_w + bat_w
            wall_w = dc_total_w / eff
            adapter_loss_w = max(0.0, wall_w - dc_total_w)
            rem = max(0.0, bat["energy_full_wh"] - bat["energy_now_wh"])
            if rem > 0.05:
                eta_hours = round(rem / bat_w, 2)
        else:
            source_mode = "ac_idle"
            if bat["charge_type"].lower() == "long life":
                source_label = "Charger (Conservation / Long Life)"
            else:
                source_label = "Charger (Baterai Siaga)"
            dc_total_w = dc_system_est_w
            wall_w = dc_total_w / eff
            adapter_loss_w = max(0.0, wall_w - dc_total_w)

        tariff = float(cfg["tariff_rp_per_kwh"])
        billable = source_mode != "battery" and ac_online
        cost_rp_per_hour = ((wall_w / 1000.0) * tariff) if billable else 0.0

        if integrate and 0.0 < dt <= MAX_INTEGRATION_DT_SEC:
            energy_wh_delta = wall_w * (dt / 3600.0)
            cost_rp_delta = ((energy_wh_delta / 1000.0) * tariff) if billable else 0.0
        else:
            energy_wh_delta = 0.0
            cost_rp_delta = 0.0

        return PowerSample(
            ts=now_wall,
            dt=round(dt, 3),
            source_mode=source_mode,
            source_label=source_label,
            ac_online=ac_online,
            bat_status=bat_status,
            bat_charge_type=bat["charge_type"],
            bat_pct=bat["pct"],
            bat_voltage_v=bat["voltage_v"],
            bat_power_w=round(bat_w, 2),
            bat_energy_now_wh=bat["energy_now_wh"],
            bat_energy_full_wh=bat["energy_full_wh"],
            bat_energy_design_wh=bat["energy_design_wh"],
            bat_health_pct=bat["health_pct"],
            bat_cycle_count=bat["cycle_count"],
            bat_model=bat["model"],
            bat_manufacturer=bat["manufacturer"],
            bat_eta_hours=eta_hours,
            pkg_w=round(pkg_w, 2),
            core_w=round(core_w, 2),
            uncore_w=round(uncore_w, 2),
            psys_raw_w=round(psys_raw_w, 2),
            psys_ignored=psys_ignored,
            brightness_pct=brightness_pct,
            display_w=display_w,
            baseline_w=round(baseline_w, 2),
            dc_total_w=round(dc_total_w, 2),
            adapter_loss_w=round(adapter_loss_w, 2),
            adapter_efficiency=eff,
            wall_w=round(wall_w, 2),
            cpu_pct=cpu_pct,
            ram_pct=round(ram_pct, 1),
            ram_used_gib=round(ram_used_gib, 2),
            ram_total_gib=round(ram_total_gib, 2),
            tariff_rp_per_kwh=tariff,
            cost_rp_per_hour=round(cost_rp_per_hour, 2),
            energy_wh_delta=energy_wh_delta,
            cost_rp_delta=cost_rp_delta,
            has_battery=has_battery,
            has_backlight=has_backlight,
            rapl_status=self._rapl_status,
            dram_w=round(dram_w, 2),
            dgpu_w=round(dgpu_w, 2),
            dgpu_name=dgpu_name,
            psys_used=psys_used,
            config_baseline_w=round(config_baseline_w, 2),
            cpu_pl1_w=cpu_pl1_w,
            dgpu_state=str(dgpu["state"]),
            dgpu_temp_c=dgpu_temp_c,
            dgpu_util_pct=dgpu["util_pct"],
            dgpu_mem_pct=dgpu["mem_pct"],
            dgpu_pstate=str(dgpu["pstate"]),
            dgpu_clock_mhz=dgpu["clock_mhz"],
            usbc_pd_present=bool(usbc_pd["present"]),
            usbc_pd_online=bool(usbc_pd["online"]),
            usbc_pd_status=str(usbc_pd["status"]),
            usbc_pd_voltage_v=float(usbc_pd["voltage_v"]),
            usbc_pd_current_a=float(usbc_pd["current_a"]),
            usbc_pd_w=float(usbc_pd["w"]),
            kbd_backlight_level=kbd_cur,
            kbd_backlight_max=kbd_max,
            cpu_temp_c=cpu_temp_c,
            nvme_temp_c=nvme_temp_c,
            cpu_freq_mhz=int(cpu_prof["avg_mhz"]),
            cpu_freq_max_mhz=int(cpu_prof["max_mhz"]),
            cpu_governor=str(cpu_prof["governor"]),
            cpu_epp=str(cpu_prof["epp"]),
            cpu_turbo=cpu_prof["turbo"],
            platform_profile=str(cpu_prof["platform_profile"]),
            igpu_freq_mhz=igpu_cur_mhz,
            igpu_max_freq_mhz=igpu_max_mhz,
            temps=temps,
            fans=fans,
            device_batteries=dev_bats,
        )


def calculate_cost(
    watts: float,
    hours_per_day: float,
    days_per_month: float,
    tariff_rp_per_kwh: float,
    include_adapter_loss: bool = False,
    adapter_efficiency: float = 0.85,
    co2_kg_per_kwh: float = CO2_KG_PER_KWH,
) -> dict[str, Any]:
    watts = max(0.0, _safe_float(watts, 0.0))
    hours_per_day = max(0.0, min(24.0, _safe_float(hours_per_day, 0.0)))
    days_per_month = max(0.0, min(31.0, _safe_float(days_per_month, 30.0)))
    tariff = max(0.0, _safe_float(tariff_rp_per_kwh, 0.0))
    eff = min(1.0, max(0.5, _safe_float(adapter_efficiency, 0.85)))
    co2_kg_per_kwh = max(0.0, _safe_float(co2_kg_per_kwh, CO2_KG_PER_KWH))

    effective_w = (watts / eff) if include_adapter_loss else watts
    wh_day = effective_w * hours_per_day
    kwh_day = wh_day / 1000.0
    kwh_week = kwh_day * min(7.0, days_per_month)
    kwh_month = kwh_day * days_per_month
    kwh_year = kwh_month * 12.0

    cost_hour = (effective_w / 1000.0) * tariff
    return {
        "input_watts": round(watts, 2),
        "effective_watts": round(effective_w, 2),
        "include_adapter_loss": bool(include_adapter_loss),
        "adapter_efficiency": eff,
        "hours_per_day": hours_per_day,
        "days_per_month": days_per_month,
        "tariff_rp_per_kwh": tariff,
        "wh_per_day": round(wh_day, 2),
        "kwh_per_day": round(kwh_day, 4),
        "kwh_per_week": round(kwh_week, 4),
        "kwh_per_month": round(kwh_month, 3),
        "kwh_per_year": round(kwh_year, 2),
        "cost_per_hour": round(cost_hour, 2),
        "cost_per_day": round(kwh_day * tariff, 0),
        "cost_per_week": round(kwh_week * tariff, 0),
        "cost_per_month": round(kwh_month * tariff, 0),
        "cost_per_year": round(kwh_year * tariff, 0),
        "co2_kg_per_month": round(kwh_month * co2_kg_per_kwh, 2),
    }


class WattKuDB:
    """SQLite storage for power samples and daily aggregations."""

    def __init__(self, db_path: Path = DB_PATH) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS samples (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    dt REAL NOT NULL,
                    source_mode TEXT NOT NULL,
                    ac_online INTEGER NOT NULL,
                    bat_status TEXT NOT NULL,
                    bat_pct INTEGER NOT NULL,
                    pkg_w REAL NOT NULL,
                    core_w REAL NOT NULL,
                    uncore_w REAL NOT NULL,
                    dram_w REAL NOT NULL DEFAULT 0.0,
                    dgpu_w REAL NOT NULL DEFAULT 0.0,
                    psys_w REAL NOT NULL DEFAULT 0.0,
                    bat_w REAL NOT NULL,
                    display_w REAL NOT NULL,
                    baseline_w REAL NOT NULL,
                    dc_total_w REAL NOT NULL,
                    wall_w REAL NOT NULL,
                    brightness_pct REAL NOT NULL,
                    cpu_pct REAL NOT NULL,
                    ram_pct REAL NOT NULL,
                    cpu_temp_c REAL,
                    dgpu_temp_c REAL,
                    energy_wh_delta REAL NOT NULL,
                    cost_rp_delta REAL NOT NULL
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_samples_ts ON samples(ts);")
            existing_cols = {r["name"] for r in conn.execute("PRAGMA table_info(samples)").fetchall()}
            if "dram_w" not in existing_cols:
                conn.execute("ALTER TABLE samples ADD COLUMN dram_w REAL NOT NULL DEFAULT 0.0")
            if "dgpu_w" not in existing_cols:
                conn.execute("ALTER TABLE samples ADD COLUMN dgpu_w REAL NOT NULL DEFAULT 0.0")
            if "psys_w" not in existing_cols:
                conn.execute("ALTER TABLE samples ADD COLUMN psys_w REAL NOT NULL DEFAULT 0.0")
            if "cpu_temp_c" not in existing_cols:
                conn.execute("ALTER TABLE samples ADD COLUMN cpu_temp_c REAL")
            if "dgpu_temp_c" not in existing_cols:
                conn.execute("ALTER TABLE samples ADD COLUMN dgpu_temp_c REAL")

    def insert_sample(
        self,
        s: PowerSample,
        dt_override: float | None = None,
        wh_override: float | None = None,
        rp_override: float | None = None,
    ) -> None:
        dt_val = s.dt if dt_override is None else dt_override
        wh_val = s.energy_wh_delta if wh_override is None else wh_override
        rp_val = s.cost_rp_delta if rp_override is None else rp_override
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO samples (
                    ts, dt, source_mode, ac_online, bat_status, bat_pct,
                    pkg_w, core_w, uncore_w, dram_w, dgpu_w, psys_w, bat_w, display_w, baseline_w,
                    dc_total_w, wall_w, brightness_pct, cpu_pct, ram_pct,
                    cpu_temp_c, dgpu_temp_c, energy_wh_delta, cost_rp_delta
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    s.ts, round(dt_val, 3), s.source_mode, 1 if s.ac_online else 0,
                    s.bat_status, s.bat_pct, s.pkg_w, s.core_w, s.uncore_w,
                    s.dram_w, s.dgpu_w, s.psys_raw_w if s.psys_used else 0.0,
                    s.bat_power_w, s.display_w, s.baseline_w,
                    s.dc_total_w, s.wall_w, s.brightness_pct, s.cpu_pct, s.ram_pct,
                    s.cpu_temp_c, s.dgpu_temp_c, wh_val, rp_val,
                ),
            )

    def prune_old(self, retention_days: int) -> int:
        cutoff = time.time() - max(1, retention_days) * 86400
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM samples WHERE ts < ?", (cutoff,))
            return cur.rowcount

    def get_recent_samples(self, limit: int = 120) -> list[dict[str, Any]]:
        limit = max(1, min(1000, int(limit)))
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT ts, dt, source_mode, pkg_w, core_w, uncore_w, dram_w, dgpu_w, psys_w, bat_w,
                       display_w, baseline_w, dc_total_w, wall_w, brightness_pct,
                       bat_pct, cpu_pct, ram_pct, cpu_temp_c, dgpu_temp_c, energy_wh_delta, cost_rp_delta
                FROM samples
                ORDER BY ts DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [dict(r) for r in reversed(rows)]

    def get_daily_summary(self, days: int = 30, cfg: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        c = cfg if cfg is not None else load_config()
        tinfo = get_time_info(c)
        sql_mod = tinfo["sql_modifier"]
        today_key = tinfo["date_key"]
        yesterday_key = tinfo["yesterday_key"]
        n_days = max(1, min(3650, int(days)))
        start_ts, _end_ts, _key = get_day_bounds(c, day_offset=-(n_days - 1), now_ts=tinfo["ts"])
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    strftime('%Y-%m-%d', ts, 'unixepoch', ?) AS day,
                    COUNT(*) AS samples,
                    SUM(CASE WHEN dt <= 120.0 THEN dt ELSE 0 END) AS duration_sec,
                    SUM(CASE WHEN dt <= 120.0 AND ac_online = 1 AND source_mode != 'battery' THEN dt ELSE 0 END) AS ac_duration_sec,
                    SUM(CASE WHEN dt <= 120.0 AND (ac_online = 0 OR source_mode = 'battery') THEN dt ELSE 0 END) AS bat_duration_sec,
                    AVG(wall_w) AS avg_wall_w,
                    MAX(wall_w) AS max_wall_w,
                    MIN(wall_w) AS min_wall_w,
                    AVG(pkg_w) AS avg_pkg_w,
                    SUM(energy_wh_delta) AS total_wh,
                    SUM(CASE WHEN ac_online = 1 AND source_mode != 'battery' THEN energy_wh_delta ELSE 0 END) AS ac_wh,
                    SUM(CASE WHEN ac_online = 0 OR source_mode = 'battery' THEN energy_wh_delta ELSE 0 END) AS bat_wh,
                    SUM(CASE WHEN ac_online = 1 AND source_mode != 'battery' THEN cost_rp_delta ELSE 0 END) AS total_rp
                FROM samples
                WHERE ts >= ?
                GROUP BY day
                ORDER BY day DESC
                """,
                (sql_mod, start_ts),
            ).fetchall()
        result: list[dict[str, Any]] = []
        for r in rows:
            day_key = r["day"]
            total_wh = float(r["total_wh"] or 0.0)
            ac_wh = float(r["ac_wh"] or 0.0)
            bat_wh = float(r["bat_wh"] or 0.0)
            dinfo = format_date_key_info(day_key)
            result.append(
                {
                    "day": day_key,
                    "day_name": dinfo["day_name"],
                    "day_short": dinfo["day_short"],
                    "date_label": dinfo["date_label"],
                    "day_label": dinfo["day_label"],
                    "is_today": day_key == today_key,
                    "is_yesterday": day_key == yesterday_key,
                    "samples": int(r["samples"]),
                    "duration_hours": round(float(r["duration_sec"] or 0.0) / 3600.0, 2),
                    "ac_hours": round(float(r["ac_duration_sec"] or 0.0) / 3600.0, 2),
                    "bat_hours": round(float(r["bat_duration_sec"] or 0.0) / 3600.0, 2),
                    "avg_wall_w": round(float(r["avg_wall_w"] or 0.0), 2),
                    "max_wall_w": round(float(r["max_wall_w"] or 0.0), 2),
                    "min_wall_w": round(float(r["min_wall_w"] or 0.0), 2),
                    "avg_pkg_w": round(float(r["avg_pkg_w"] or 0.0), 2),
                    "total_wh": round(total_wh, 2),
                    "total_kwh": round(total_wh / 1000.0, 4),
                    "ac_wh": round(ac_wh, 2),
                    "ac_kwh": round(ac_wh / 1000.0, 4),
                    "bat_wh": round(bat_wh, 2),
                    "bat_kwh": round(bat_wh / 1000.0, 4),
                    "total_rp": round(float(r["total_rp"] or 0.0), 0),
                }
            )
        return result

    def get_hourly_breakdown(
        self,
        date_key: str | None = None,
        cfg: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        c = cfg if cfg is not None else load_config()
        tinfo = get_time_info(c)
        target_key = (date_key or tinfo["date_key"]).strip()
        parsed_date = datetime.strptime(target_key, "%Y-%m-%d").date()
        tz, _tz_id, _abbr = resolve_tzinfo(c)
        start_dt = datetime(parsed_date.year, parsed_date.month, parsed_date.day, 0, 0, 0, tzinfo=tz)
        end_dt = start_dt + timedelta(days=1)
        start_ts = start_dt.timestamp()
        end_ts = end_dt.timestamp()
        sql_mod = tinfo["sql_modifier"]
        dinfo = format_date_key_info(target_key)

        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    strftime('%H', ts, 'unixepoch', ?) AS hr,
                    COUNT(*) AS samples,
                    SUM(CASE WHEN dt <= 120.0 THEN dt ELSE 0 END) AS duration_sec,
                    SUM(CASE WHEN dt <= 120.0 AND ac_online = 1 AND source_mode = 'ac_idle' THEN dt ELSE 0 END) AS ac_idle_sec,
                    SUM(CASE WHEN dt <= 120.0 AND ac_online = 1 AND source_mode = 'charging' THEN dt ELSE 0 END) AS charging_sec,
                    SUM(CASE WHEN dt <= 120.0 AND (ac_online = 0 OR source_mode = 'battery') THEN dt ELSE 0 END) AS bat_sec,
                    AVG(wall_w) AS avg_wall_w,
                    MAX(wall_w) AS max_wall_w,
                    AVG(pkg_w) AS avg_pkg_w,
                    SUM(energy_wh_delta) AS total_wh,
                    SUM(CASE WHEN ac_online = 1 AND source_mode = 'ac_idle' THEN energy_wh_delta ELSE 0 END) AS ac_idle_wh,
                    SUM(CASE WHEN ac_online = 1 AND source_mode = 'charging' THEN energy_wh_delta ELSE 0 END) AS charging_wh,
                    SUM(CASE WHEN ac_online = 1 AND source_mode != 'battery' THEN energy_wh_delta ELSE 0 END) AS ac_wh,
                    SUM(CASE WHEN ac_online = 0 OR source_mode = 'battery' THEN energy_wh_delta ELSE 0 END) AS bat_wh,
                    SUM(CASE WHEN ac_online = 1 AND source_mode = 'ac_idle' THEN cost_rp_delta ELSE 0 END) AS ac_idle_rp,
                    SUM(CASE WHEN ac_online = 1 AND source_mode = 'charging' THEN cost_rp_delta ELSE 0 END) AS charging_rp,
                    SUM(CASE WHEN ac_online = 1 AND source_mode != 'battery' THEN cost_rp_delta ELSE 0 END) AS total_rp
                FROM samples
                WHERE ts >= ? AND ts < ?
                GROUP BY hr
                ORDER BY hr ASC
                """,
                (sql_mod, start_ts, end_ts),
            ).fetchall()

        hours: list[dict[str, Any]] = []
        tot_samples = 0
        tot_sec = 0.0
        tot_ac_idle_sec = 0.0
        tot_charging_sec = 0.0
        tot_bat_sec = 0.0
        tot_wh = 0.0
        tot_ac_idle_wh = 0.0
        tot_charging_wh = 0.0
        tot_ac_wh = 0.0
        tot_bat_wh = 0.0
        tot_ac_idle_rp = 0.0
        tot_charging_rp = 0.0
        tot_rp = 0.0
        max_w = 0.0

        for r in rows:
            hr = str(r["hr"])
            samples = int(r["samples"] or 0)
            dur_sec = float(r["duration_sec"] or 0.0)
            ac_idle_sec = float(r["ac_idle_sec"] or 0.0)
            charging_sec = float(r["charging_sec"] or 0.0)
            bat_sec = float(r["bat_sec"] or 0.0)
            wh = float(r["total_wh"] or 0.0)
            ac_idle_wh = float(r["ac_idle_wh"] or 0.0)
            charging_wh = float(r["charging_wh"] or 0.0)
            ac_wh = float(r["ac_wh"] or 0.0)
            bat_wh = float(r["bat_wh"] or 0.0)
            ac_idle_rp = float(r["ac_idle_rp"] or 0.0)
            charging_rp = float(r["charging_rp"] or 0.0)
            rp = float(r["total_rp"] or 0.0)
            peak_w = float(r["max_wall_w"] or 0.0)

            tot_samples += samples
            tot_sec += dur_sec
            tot_ac_idle_sec += ac_idle_sec
            tot_charging_sec += charging_sec
            tot_bat_sec += bat_sec
            tot_wh += wh
            tot_ac_idle_wh += ac_idle_wh
            tot_charging_wh += charging_wh
            tot_ac_wh += ac_wh
            tot_bat_wh += bat_wh
            tot_ac_idle_rp += ac_idle_rp
            tot_charging_rp += charging_rp
            tot_rp += rp
            if peak_w > max_w:
                max_w = peak_w

            hours.append(
                {
                    "hour": hr,
                    "label": f"{hr}:00–{hr}:59",
                    "samples": samples,
                    "duration_min": round(dur_sec / 60.0, 1),
                    "ac_min": round((ac_idle_sec + charging_sec) / 60.0, 1),
                    "ac_idle_min": round(ac_idle_sec / 60.0, 1),
                    "charging_min": round(charging_sec / 60.0, 1),
                    "bat_min": round(bat_sec / 60.0, 1),
                    "avg_wall_w": round(float(r["avg_wall_w"] or 0.0), 1),
                    "max_wall_w": round(peak_w, 1),
                    "avg_pkg_w": round(float(r["avg_pkg_w"] or 0.0), 1),
                    "total_wh": round(wh, 2),
                    "ac_wh": round(ac_wh, 2),
                    "ac_idle_wh": round(ac_idle_wh, 2),
                    "charging_wh": round(charging_wh, 2),
                    "bat_wh": round(bat_wh, 2),
                    "ac_idle_rp": round(ac_idle_rp, 2),
                    "charging_rp": round(charging_rp, 2),
                    "total_rp": round(rp, 2),
                }
            )

        avg_w_weighted = (tot_wh / (tot_sec / 3600.0)) if tot_sec > 0 else 0.0
        eff_rate = (tot_rp / (tot_ac_wh / 1000.0)) if tot_ac_wh > 0.01 else float(c.get("tariff_rp_per_kwh", 1444.7))
        return {
            "date": target_key,
            "day_label": dinfo["date_full"],
            "day_short": dinfo["day_short"],
            "is_today": target_key == tinfo["date_key"],
            "is_yesterday": target_key == tinfo["yesterday_key"],
            "tz_label": tinfo["tz_label"],
            "hours": hours,
            "summary": {
                "samples": tot_samples,
                "duration_min": round(tot_sec / 60.0, 1),
                "duration_hours": round(tot_sec / 3600.0, 2),
                "ac_min": round((tot_ac_idle_sec + tot_charging_sec) / 60.0, 1),
                "ac_idle_min": round(tot_ac_idle_sec / 60.0, 1),
                "charging_min": round(tot_charging_sec / 60.0, 1),
                "bat_min": round(tot_bat_sec / 60.0, 1),
                "avg_wall_w": round(avg_w_weighted, 1),
                "max_wall_w": round(max_w, 1),
                "total_wh": round(tot_wh, 2),
                "total_kwh": round(tot_wh / 1000.0, 4),
                "ac_wh": round(tot_ac_wh, 2),
                "ac_kwh": round(tot_ac_wh / 1000.0, 4),
                "ac_idle_wh": round(tot_ac_idle_wh, 2),
                "charging_wh": round(tot_charging_wh, 2),
                "bat_wh": round(tot_bat_wh, 2),
                "bat_kwh": round(tot_bat_wh / 1000.0, 4),
                "ac_idle_rp": round(tot_ac_idle_rp, 2),
                "charging_rp": round(tot_charging_rp, 2),
                "total_rp": round(tot_rp, 2),
                "effective_tariff_rp": round(eff_rate, 2),
            },
        }

    def get_totals(self, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
        c = cfg if cfg is not None else load_config()
        now = time.time()
        tinfo = get_time_info(c, now)
        today_start, today_end, today_key = get_day_bounds(c, day_offset=0, now_ts=now)
        yest_start, yest_end, yest_key = get_day_bounds(c, day_offset=-1, now_ts=now)
        with self._lock, self._connect() as conn:
            row_all = conn.execute(
                """
                SELECT COUNT(*) AS samples,
                       MIN(ts) AS oldest_ts,
                       SUM(CASE WHEN dt <= 120.0 THEN dt ELSE 0 END) AS duration_sec,
                       SUM(energy_wh_delta) AS total_wh,
                       SUM(CASE WHEN ac_online = 1 AND source_mode != 'battery' THEN cost_rp_delta ELSE 0 END) AS total_rp,
                       AVG(wall_w) AS avg_wall_w,
                       COUNT(DISTINCT strftime('%Y-%m-%d', ts, 'unixepoch', ?)) AS days_recorded
                FROM samples
                """,
                (tinfo["sql_modifier"],),
            ).fetchone()
            row_today = conn.execute(
                """
                SELECT COUNT(*) AS samples,
                       SUM(CASE WHEN dt <= 120.0 THEN dt ELSE 0 END) AS duration_sec,
                       SUM(energy_wh_delta) AS total_wh,
                       SUM(CASE WHEN ac_online = 1 AND source_mode != 'battery' THEN cost_rp_delta ELSE 0 END) AS total_rp,
                       AVG(wall_w) AS avg_wall_w
                FROM samples
                WHERE ts >= ? AND ts < ?
                """,
                (today_start, today_end),
            ).fetchone()
            row_yest = conn.execute(
                """
                SELECT COUNT(*) AS samples,
                       SUM(CASE WHEN dt <= 120.0 THEN dt ELSE 0 END) AS duration_sec,
                       SUM(energy_wh_delta) AS total_wh,
                       SUM(CASE WHEN ac_online = 1 AND source_mode != 'battery' THEN cost_rp_delta ELSE 0 END) AS total_rp,
                       AVG(wall_w) AS avg_wall_w
                FROM samples
                WHERE ts >= ? AND ts < ?
                """,
                (yest_start, yest_end),
            ).fetchone()
        all_wh = float(row_all["total_wh"] or 0.0)
        today_wh = float(row_today["total_wh"] or 0.0)
        yest_wh = float(row_yest["total_wh"] or 0.0)
        all_duration_sec = float(row_all["duration_sec"] or 0.0)
        today_duration_sec = float(row_today["duration_sec"] or 0.0)
        yest_duration_sec = float(row_yest["duration_sec"] or 0.0)
        oldest_ts = row_all["oldest_ts"]
        oldest_info = get_time_info(c, float(oldest_ts)) if oldest_ts is not None else None
        return {
            "total_samples": int(row_all["samples"] or 0),
            "days_recorded": int(row_all["days_recorded"] or 0),
            "retention_days": int(c.get("retention_days", 90)),
            "oldest_ts": float(oldest_ts) if oldest_ts is not None else None,
            "oldest_date": oldest_info["date_key"] if oldest_info else None,
            "oldest_date_label": oldest_info["date_display"] if oldest_info else None,
            "all_duration_sec": round(all_duration_sec, 1),
            "all_hours": round(all_duration_sec / 3600.0, 2),
            "all_wh": round(all_wh, 2),
            "all_kwh": round(all_wh / 1000.0, 4),
            "all_rp": round(float(row_all["total_rp"] or 0.0), 0),
            "all_avg_wall_w": round(float(row_all["avg_wall_w"] or 0.0), 2),
            "today_date": today_key,
            "today_day_name": tinfo["day_name"],
            "today_date_short": tinfo["date_short"],
            "today_date_display": tinfo["date_display"],
            "today_samples": int(row_today["samples"] or 0),
            "today_duration_sec": round(today_duration_sec, 1),
            "today_hours": round(today_duration_sec / 3600.0, 2),
            "today_wh": round(today_wh, 2),
            "today_kwh": round(today_wh / 1000.0, 4),
            "today_rp": round(float(row_today["total_rp"] or 0.0), 0),
            "today_avg_wall_w": round(float(row_today["avg_wall_w"] or 0.0), 2),
            "yesterday_date": yest_key,
            "yesterday_date_short": tinfo["yesterday_short"],
            "yesterday_date_display": tinfo["yesterday_display"],
            "yesterday_samples": int(row_yest["samples"] or 0),
            "yesterday_duration_sec": round(yest_duration_sec, 1),
            "yesterday_hours": round(yest_duration_sec / 3600.0, 2),
            "yesterday_wh": round(yest_wh, 2),
            "yesterday_kwh": round(yest_wh / 1000.0, 4),
            "yesterday_rp": round(float(row_yest["total_rp"] or 0.0), 0),
            "yesterday_avg_wall_w": round(float(row_yest["avg_wall_w"] or 0.0), 2),
            "timezone": tinfo["timezone"],
            "tz_label": tinfo["tz_label"],
            "utc_offset_str": tinfo["offset_str"],
            "db_path": str(self.db_path),
            "db_size_kb": round(self.db_path.stat().st_size / 1024.0, 1) if self.db_path.exists() else 0.0,
        }

    def export_csv(self, days: int = 30, cfg: dict[str, Any] | None = None) -> str:
        c = cfg if cfg is not None else load_config()
        tinfo = get_time_info(c)
        cutoff = time.time() - max(1, min(3650, int(days))) * 86400
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([
            "timestamp", "local_time", "dt_sec", "source_mode", "ac_online",
            "bat_status", "bat_pct", "pkg_w", "core_w", "uncore_w", "dram_w", "dgpu_w", "psys_w", "bat_w",
            "display_w", "baseline_w", "dc_total_w", "wall_w", "brightness_pct",
            "cpu_pct", "ram_pct", "cpu_temp_c", "dgpu_temp_c", "energy_wh_delta", "cost_rp_delta", "utc_offset",
        ])
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT ts, strftime('%Y-%m-%d %H:%M:%S', ts, 'unixepoch', ?) AS local_time,
                       dt, source_mode, ac_online, bat_status, bat_pct, pkg_w, core_w,
                       uncore_w, dram_w, dgpu_w, psys_w, bat_w, display_w, baseline_w, dc_total_w, wall_w,
                       brightness_pct, cpu_pct, ram_pct, cpu_temp_c, dgpu_temp_c, energy_wh_delta, cost_rp_delta
                FROM samples
                WHERE ts >= ?
                ORDER BY ts ASC
                """,
                (tinfo["sql_modifier"], cutoff),
            ).fetchall()
            for r in rows:
                writer.writerow([*list(r), tinfo["offset_str"]])
        return buf.getvalue()

    def clear_all(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM samples")
