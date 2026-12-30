#!/usr/bin/env python3
"""Unified CLI entrypoint for WattKu."""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from power_core import (  # noqa: E402
    LoggerLock,
    PowerSensor,
    WattKuDB,
    calculate_cost,
    detect_system_info,
    load_config,
)


def _fmt_rp(val: float) -> str:
    return f"Rp {round(val):,}".replace(",", ".")


def _fmt_rp_dec(val: float) -> str:
    return f"Rp {val:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")


def cmd_status(_args: argparse.Namespace) -> None:
    cfg = load_config()
    sys_info = detect_system_info()
    sensor = PowerSensor()
    time.sleep(0.5)
    s = sensor.read(cfg=cfg, integrate=False)
    proj_mo = (s.wall_w / 1000.0) * 8.0 * 30.0 * s.tariff_rp_per_kwh

    print(f"WattKu — {sys_info['model_display']} ({sys_info['cpu_model']})")
    print(f"Sumber Daya     : {s.source_label}")
    print(f"Daya Colokan AC : {s.wall_w:.2f} W  ({_fmt_rp_dec(s.cost_rp_per_hour)}/jam | 8j/hari ≈ {_fmt_rp(proj_mo)}/bln)")
    pkg_other = max(0.0, s.pkg_w - s.core_w - s.uncore_w)
    pl1_str = f" | PL1: {s.cpu_pl1_w:.0f} W" if s.cpu_pl1_w else ""
    print(f"  - CPU Package : {s.pkg_w:.2f} W  (Core: {s.core_w:.2f} W | Uncore/iGPU: {s.uncore_w:.2f} W | SoC: {pkg_other:.2f} W{pl1_str})")
    if s.dram_w > 0:
        print(f"  - DRAM (RAPL) : {s.dram_w:.2f} W")
    if s.dgpu_name:
        if s.dgpu_state == "suspended":
            print(f"  - dGPU        : 0.00 W  ({s.dgpu_name} · Tidur/D3cold)")
        else:
            dgpu_bits = [s.dgpu_name]
            if s.dgpu_util_pct is not None:
                dgpu_bits.append(f"Load {s.dgpu_util_pct:.0f}%")
            if s.dgpu_pstate:
                dgpu_bits.append(s.dgpu_pstate)
            if s.dgpu_clock_mhz is not None:
                dgpu_bits.append(f"{s.dgpu_clock_mhz} MHz")
            print(f"  - dGPU        : {s.dgpu_w:.2f} W  ({' · '.join(dgpu_bits)})")
    if s.has_backlight:
        print(f"  - Layar       : {s.display_w:.2f} W  (Brightness {s.brightness_pct:.0f}%)")
    else:
        print(f"  - Layar       : {s.display_w:.2f} W  (tidak ada backlight internal)")
    if s.psys_used:
        print(f"  - Board/Lain  : {s.baseline_w:.2f} W  (Sensor PSys Total: {s.psys_raw_w:.2f} W)")
    else:
        print(f"  - Baseline    : {s.baseline_w:.2f} W  (Estimasi Board/RAM/SSD/Wi-Fi/Fan)")
    print(f"  - Rugi Adaptor: {s.adapter_loss_w:.2f} W  (Efisiensi {round(s.adapter_efficiency * 100)}%)")
    if s.usbc_pd_present:
        pd_state = "Aktif" if s.usbc_pd_online else (s.usbc_pd_status or "Siaga")
        print(f"  - USB-C PD    : {s.usbc_pd_w:.2f} W  ({s.usbc_pd_voltage_v:.2f} V · {s.usbc_pd_current_a:.2f} A · {pd_state})")
    if s.kbd_backlight_level is not None and s.kbd_backlight_max:
        print(f"  - Keyboard LED: Level {s.kbd_backlight_level}/{s.kbd_backlight_max}")
    if s.rapl_status == "permission_denied":
        print("  * Info RAPL   : izin baca /sys/class/powercap/*/energy_uj ditolak (root-only). Jalankan ./install.sh --rapl untuk mengaktifkan.")
    elif s.rapl_status == "unavailable":
        print("  * Info RAPL   : sensor RAPL tidak tersedia di perangkat ini; CPU Package terbaca 0.00 W.")
    if s.psys_ignored:
        print(f"  * psys diabaikan ({s.psys_raw_w:.2f} W — tidak mencerminkan daya sistem penuh)")
    if s.has_battery:
        print(
            f"Baterai         : {s.bat_pct}% ({s.bat_status}, {s.bat_charge_type}) | "
            f"Kesehatan {s.bat_health_pct:.1f}% ({s.bat_energy_full_wh:.2f}/{s.bat_energy_design_wh:.2f} Wh, {s.bat_cycle_count} siklus)"
        )
    else:
        print("Baterai         : Tidak ada (mode PC / SBC)")
    print(f"CPU / RAM       : {s.cpu_pct:.1f}% / {s.ram_pct:.1f}% ({s.ram_used_gib:.1f}/{s.ram_total_gib:.1f} GiB)")
    if s.temps:
        t_parts = [f"{t['label']} {t['temp_c']:.1f}°C" for t in s.temps]
        print(f"Suhu Hardware   : {' | '.join(t_parts)}")
    if s.fans:
        f_parts = [
            f"{f['label']} {f['rpm']} RPM" + (f"/{f['max_rpm']}" if f.get("max_rpm") else "")
            for f in s.fans
        ]
        print(f"Kipas           : {' | '.join(f_parts)}")
    clk_parts: list[str] = []
    if s.cpu_freq_mhz:
        clk_parts.append(f"CPU {s.cpu_freq_mhz} MHz (maks {s.cpu_freq_max_mhz} MHz)")
    if s.igpu_freq_mhz is not None:
        igpu_s = f"iGPU {s.igpu_freq_mhz} MHz" + (f"/{s.igpu_max_freq_mhz}" if s.igpu_max_freq_mhz else "")
        clk_parts.append(igpu_s)
    if s.cpu_governor:
        gov_s = s.cpu_governor + (f"/{s.cpu_epp}" if s.cpu_epp else "")
        clk_parts.append(gov_s)
    if s.cpu_turbo is not None:
        clk_parts.append(f"Turbo {'ON' if s.cpu_turbo else 'OFF'}")
    if s.platform_profile:
        clk_parts.append(f"Profil {s.platform_profile}")
    if clk_parts:
        print(f"Clock & Profil  : {' | '.join(clk_parts)}")
    if s.device_batteries:
        d_parts = []
        for d in s.device_batteries:
            if d.get("online") is False:
                lvl = "Siaga / Sleep"
            elif d.get("pct") is not None:
                lvl = f"{d['pct']}%"
            else:
                lvl = d.get("capacity_level") or d.get("status")
            label = f"{d['manufacturer']} {d['name']}".strip()
            d_parts.append(f"{label} ({lvl})")
        print(f"Periferal       : {' | '.join(d_parts)}")


def cmd_watch(args: argparse.Namespace) -> None:
    sensor = PowerSensor()
    db = WattKuDB() if args.log else None
    lock = LoggerLock() if args.log else None
    if lock and not lock.acquire():
        print("Peringatan: logger WattKu lain sedang aktif; mode watch berjalan tanpa menulis duplikat ke DB.")
        db = None
    interval = max(1.0, float(args.interval))
    print(f"Memantau daya setiap {interval:.1f}s (Ctrl+C untuk berhenti){' + logging SQLite' if db else ''}...")
    print(f"{'WAKTU':<10} {'MODE':<10} {'WALL W':>8} {'PKG W':>7} {'DRAM W':>7} {'DGPU W':>7} {'CPU°C':>6} {'GPU°C':>6} {'BAT':>6} {'RP/JAM':>10}")
    try:
        while True:
            time.sleep(interval)
            cfg = load_config()
            s = sensor.read(cfg=cfg, integrate=True)
            if db:
                db.insert_sample(s)
            ts = time.strftime("%H:%M:%S")
            ct = f"{s.cpu_temp_c:.0f}°C" if s.cpu_temp_c is not None else "-"
            gt = f"{s.dgpu_temp_c:.0f}°C" if s.dgpu_temp_c is not None else "-"
            print(
                f"{ts:<10} {s.source_mode:<10} {s.wall_w:>8.2f} {s.pkg_w:>7.2f} "
                f"{s.dram_w:>7.2f} {s.dgpu_w:>7.2f} {ct:>6} {gt:>6} {s.bat_pct:>5}% "
                f"Rp {s.cost_rp_per_hour:>7.1f}"
            )
    except KeyboardInterrupt:
        print("\nSelesai.")
    finally:
        if lock:
            lock.release()


def cmd_calc(args: argparse.Namespace) -> None:
    cfg = load_config()
    tariff = float(args.tariff) if args.tariff is not None else float(cfg["tariff_rp_per_kwh"])
    res = calculate_cost(
        watts=args.watts,
        hours_per_day=args.hours,
        days_per_month=args.days,
        tariff_rp_per_kwh=tariff,
        include_adapter_loss=args.loss,
        adapter_efficiency=float(cfg["adapter_efficiency"]),
    )
    print(f"Input      : {res['input_watts']:.1f} W -> Dihitung {res['effective_watts']:.2f} W | {res['hours_per_day']} jam/hari x {res['days_per_month']} hari")
    print(f"Tarif PLN  : {_fmt_rp_dec(res['tariff_rp_per_kwh'])} / kWh")
    print(f"Per jam    : {_fmt_rp_dec(res['cost_per_hour'])}")
    print(f"Per hari   : {_fmt_rp(res['cost_per_day'])}  ({res['kwh_per_day']:.4f} kWh)")
    print(f"Per minggu : {_fmt_rp(res['cost_per_week'])}  ({res['kwh_per_week']:.4f} kWh)")
    print(f"Per bulan  : {_fmt_rp(res['cost_per_month'])}  ({res['kwh_per_month']:.3f} kWh)")
    print(f"Per tahun  : {_fmt_rp(res['cost_per_year'])}  ({res['kwh_per_year']:.2f} kWh)")
    print(f"Est. CO2   : {res['co2_kg_per_month']:.2f} kg / bulan")


def cmd_history(args: argparse.Namespace) -> None:
    db = WattKuDB()
    rows = db.get_daily_summary(days=args.days)
    totals = db.get_totals()
    if not rows:
        print(f"Belum ada riwayat di {totals['db_path']}.")
        return
    print(f"{'TANGGAL':<12} {'JAM':>7} {'AVG W':>7} {'MAX W':>7} {'KWH':>9} {'BIAYA':>12}")
    for r in rows:
        print(
            f"{r['day']:<12} {r['duration_hours']:>7.2f} {r['avg_wall_w']:>7.1f} "
            f"{r['max_wall_w']:>7.1f} {r['total_kwh']:>9.4f} {_fmt_rp(r['total_rp']):>12}"
        )
    print("-" * 60)
    print(f"Total tercatat: {totals['all_kwh']:.4f} kWh | {_fmt_rp(totals['all_rp'])} ({totals['total_samples']} sampel)")


def cmd_export(args: argparse.Namespace) -> None:
    db = WattKuDB()
    csv_data = db.export_csv(days=args.days)
    if args.output:
        out = Path(args.output)
        out.write_text(csv_data, encoding="utf-8")
        print(f"CSV diekspor ke {out}")
    else:
        sys.stdout.write(csv_data)


def cmd_log(args: argparse.Namespace) -> None:
    cfg = load_config()
    lock = LoggerLock()
    if not lock.acquire():
        print("Error: logger WattKu lain sudah berjalan (cegah duplikasi data SQLite).", file=sys.stderr)
        sys.exit(1)
    sensor = PowerSensor()
    db = WattKuDB()
    interval = max(1.0, float(args.interval or cfg["log_interval_sec"]))
    print(f"WattKu background logger aktif (interval {interval:.1f}s, DB: {db.db_path})")
    last_prune = 0.0
    try:
        while True:
            time.sleep(interval)
            cfg = load_config()
            s = sensor.read(cfg=cfg, integrate=True)
            db.insert_sample(s)
            now = time.time()
            if now - last_prune > 3600:
                db.prune_old(int(cfg["retention_days"]))
                last_prune = now
    except KeyboardInterrupt:
        print("\nLogger dihentikan.")
    finally:
        lock.release()


def cmd_web(args: argparse.Namespace) -> None:
    from server import run_server

    run_server(host=args.host, port=args.port, open_browser=not args.no_open)


def cmd_gui(_args: argparse.Namespace) -> None:
    try:
        from gui import run_gui
    except ImportError as exc:
        print(
            "Error: GTK3 / PyGObject (modul 'gi') belum terpasang di Python.\n"
            "  - Fedora/RHEL : sudo dnf install python3-gobject gtk3\n"
            "  - Ubuntu/Debian: sudo apt install python3-gi gir1.2-gtk-3.0\n"
            "  - Arch Linux  : sudo pacman -S python-gobject gtk3\n"
            "Alternatif tanpa GUI: jalankan 'wattku status' atau 'wattku web'.",
            file=sys.stderr,
        )
        raise SystemExit(1) from exc

    run_gui()


def main() -> None:
    parser = argparse.ArgumentParser(prog="wattku", description="Monitor & Kalkulator Listrik Laptop")
    sub = parser.add_subparsers(dest="command")

    p_status = sub.add_parser("status", help="Tampilkan pembacaan daya saat ini")
    p_status.set_defaults(func=cmd_status)

    p_watch = sub.add_parser("watch", help="Pantau daya secara live di terminal")
    p_watch.add_argument("-i", "--interval", type=float, default=2.0)
    p_watch.add_argument("--log", action="store_true", help="Sekaligus simpan ke SQLite")
    p_watch.set_defaults(func=cmd_watch)

    p_calc = sub.add_parser("calc", help="Kalkulator biaya listrik PLN manual")
    p_calc.add_argument("-w", "--watts", type=float, required=True)
    p_calc.add_argument("-H", "--hours", type=float, default=8.0)
    p_calc.add_argument("-d", "--days", type=float, default=30.0)
    p_calc.add_argument("-t", "--tariff", type=float, default=None)
    p_calc.add_argument("--loss", action="store_true", help="Tambahkan rugi adaptor AC->DC")
    p_calc.set_defaults(func=cmd_calc)

    p_hist = sub.add_parser("history", help="Lihat ringkasan harian dari SQLite")
    p_hist.add_argument("-d", "--days", type=int, default=30)
    p_hist.set_defaults(func=cmd_history)

    p_exp = sub.add_parser("export", help="Ekspor riwayat ke CSV")
    p_exp.add_argument("output", nargs="?", default=None)
    p_exp.add_argument("-d", "--days", type=int, default=90)
    p_exp.set_defaults(func=cmd_export)

    p_log = sub.add_parser("log", help="Jalankan logger SQLite di terminal/background")
    p_log.add_argument("-i", "--interval", type=float, default=None)
    p_log.set_defaults(func=cmd_log)

    p_web = sub.add_parser("web", help="Jalankan Web Dashboard lokal")
    p_web.add_argument("--host", default="127.0.0.1")
    p_web.add_argument("--port", type=int, default=8765)
    p_web.add_argument("--no-open", action="store_true")
    p_web.set_defaults(func=cmd_web)

    p_gui = sub.add_parser("gui", help="Buka jendela desktop native GTK3")
    p_gui.set_defaults(func=cmd_gui)

    args = parser.parse_args()
    if not hasattr(args, "func"):
        cmd_status(args)
        return
    args.func(args)


if __name__ == "__main__":
    main()
