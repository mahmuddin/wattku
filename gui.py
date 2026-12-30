"""Native GTK3 desktop window for WattKu (lightweight GNOME/Zorin OS companion)."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
import webbrowser
from pathlib import Path

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk  # noqa: E402

from power_core import (  # noqa: E402
    MAX_INTEGRATION_DT_SEC,
    LoggerLock,
    WattKuDB,
    calculate_cost,
    detect_system_info,
    load_config,
)

APP_DIR = Path(__file__).resolve().parent


def _fmt_rp(n: float) -> str:
    return f"Rp {round(n):,}".replace(",", ".")


def _fmt_rp_dec(n: float) -> str:
    return f"Rp {n:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")


def _port_open(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.3)
        return s.connect_ex((host, port)) == 0


class WattKuWindow(Gtk.Window):
    def __init__(self) -> None:
        super().__init__(title="WattKu — Monitor & Kalkulator Listrik")
        self.set_default_size(460, 560)
        self.set_border_width(14)

        from power_core import PowerSensor

        self.sensor = PowerSensor()
        self.db = WattKuDB()
        self.cfg = load_config()
        self.sys_info = detect_system_info()
        self.logger_lock = LoggerLock()
        self.log_enabled = self.logger_lock.acquire()
        self.last_log_ts = time.time()
        self.pending_dt = 0.0
        self.pending_wh = 0.0
        self.pending_rp = 0.0

        self._apply_css()
        self._build_ui()

        self.connect("destroy", self._on_destroy)
        time.sleep(0.15)
        self._tick()
        GLib.timeout_add(1500, self._tick)

    def _on_destroy(self, *_args) -> None:
        self.logger_lock.release()
        Gtk.main_quit()

    def _apply_css(self) -> None:
        css = b"""
        .hero-watt { font-size: 38px; font-weight: 700; }
        .hero-sub { font-size: 13px; opacity: 0.78; }
        .section-lbl { font-size: 11px; font-weight: 700; opacity: 0.65; }
        .mono { font-family: monospace; }
        """
        provider = Gtk.CssProvider()
        provider.load_from_data(css)
        screen = self.get_screen()
        if screen:
            Gtk.StyleContext.add_provider_for_screen(
                screen, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
            )

    def _build_ui(self) -> None:
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self.add(root)

        # Header
        hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        title_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        lbl_title = Gtk.Label(label="WattKu", xalign=0)
        lbl_title.set_markup("<b>WattKu</b>")
        lbl_model = Gtk.Label(
            label=f"{self.sys_info['model_display']} · {self.sys_info['cpu_model']}",
            xalign=0,
        )
        lbl_model.set_ellipsize(3)
        lbl_model.get_style_context().add_class("hero-sub")
        title_box.pack_start(lbl_title, False, False, 0)
        title_box.pack_start(lbl_model, False, False, 0)
        hdr.pack_start(title_box, True, True, 0)

        self.btn_log = Gtk.ToggleButton(label="Logger: ON" if self.log_enabled else "Logger: STANDBY")
        self.btn_log.set_active(self.log_enabled)
        self.btn_log.connect("toggled", self._on_toggle_log)
        hdr.pack_end(self.btn_log, False, False, 0)
        root.pack_start(hdr, False, False, 0)

        root.pack_start(Gtk.Separator(), False, False, 0)

        # Hero power reading
        self.lbl_source = Gtk.Label(label="Mendeteksi…", xalign=0)
        self.lbl_source.get_style_context().add_class("section-lbl")
        root.pack_start(self.lbl_source, False, False, 0)

        self.lbl_watt = Gtk.Label(label="-- W", xalign=0)
        self.lbl_watt.get_style_context().add_class("hero-watt")
        self.lbl_watt.get_style_context().add_class("mono")
        root.pack_start(self.lbl_watt, False, False, 0)

        self.lbl_cost = Gtk.Label(label="Rp --/jam · Proyeksi 8 jam/hari: Rp --/bln", xalign=0)
        self.lbl_cost.get_style_context().add_class("hero-sub")
        root.pack_start(self.lbl_cost, False, False, 0)

        # Breakdown bars
        grid = Gtk.Grid(column_spacing=10, row_spacing=6)
        self.bars: dict[str, tuple[Gtk.ProgressBar, Gtk.Label]] = {}
        self.bar_names: dict[str, Gtk.Label] = {}
        rows = [
            ("core", "CPU Core"),
            ("uncore", "iGPU / Uncore"),
            ("pkgother", "CPU SoC / Lain"),
            ("dram", "DRAM (RAPL)"),
            ("dgpu", "dGPU"),
            ("display", "Layar"),
            ("base", "Platform / Board"),
            ("loss", "Rugi Adaptor"),
            ("bat", "Baterai"),
        ]
        for idx, (key, label) in enumerate(rows):
            l_name = Gtk.Label(label=label, xalign=0)
            bar = Gtk.ProgressBar()
            bar.set_hexpand(True)
            bar.set_valign(Gtk.Align.CENTER)
            l_val = Gtk.Label(label="--", xalign=1)
            l_val.get_style_context().add_class("mono")
            grid.attach(l_name, 0, idx, 1, 1)
            grid.attach(bar, 1, idx, 1, 1)
            grid.attach(l_val, 2, idx, 1, 1)
            self.bars[key] = (bar, l_val)
            self.bar_names[key] = l_name
        root.pack_start(grid, False, False, 2)

        self.lbl_bat_info = Gtk.Label(label="Baterai: --", xalign=0)
        self.lbl_bat_info.get_style_context().add_class("hero-sub")
        root.pack_start(self.lbl_bat_info, False, False, 0)

        self.lbl_hw_temps = Gtk.Label(label="Suhu: --", xalign=0)
        self.lbl_hw_temps.set_ellipsize(3)
        self.lbl_hw_temps.get_style_context().add_class("hero-sub")
        root.pack_start(self.lbl_hw_temps, False, False, 0)

        self.lbl_hw_fans = Gtk.Label(label="Kipas & Clock: --", xalign=0)
        self.lbl_hw_fans.set_ellipsize(3)
        self.lbl_hw_fans.get_style_context().add_class("hero-sub")
        root.pack_start(self.lbl_hw_fans, False, False, 0)

        self.lbl_today = Gtk.Label(label="Hari ini: 0,000 kWh · Rp 0", xalign=0)
        self.lbl_today.get_style_context().add_class("mono")
        root.pack_start(self.lbl_today, False, False, 0)

        root.pack_start(Gtk.Separator(), False, False, 4)

        # Quick PLN Calculator
        calc_title = Gtk.Label(label="KALKULATOR PLN CEPAT", xalign=0)
        calc_title.get_style_context().add_class("section-lbl")
        root.pack_start(calc_title, False, False, 0)

        cgrid = Gtk.Grid(column_spacing=8, row_spacing=6)
        self.sp_watts = Gtk.SpinButton.new_with_range(0, 5000, 1)
        self.sp_watts.set_value(25)
        self.sp_hours = Gtk.SpinButton.new_with_range(0, 24, 0.5)
        self.sp_hours.set_value(8)
        self.sp_days = Gtk.SpinButton.new_with_range(1, 31, 1)
        self.sp_days.set_value(30)
        self.sp_tariff = Gtk.SpinButton.new_with_range(0, 20000, 10)
        self.sp_tariff.set_digits(2)
        self.sp_tariff.set_value(float(self.cfg["tariff_rp_per_kwh"]))

        for sp in (self.sp_watts, self.sp_hours, self.sp_days, self.sp_tariff):
            sp.connect("value-changed", self._update_calc)

        cgrid.attach(Gtk.Label(label="Watt:", xalign=0), 0, 0, 1, 1)
        cgrid.attach(self.sp_watts, 1, 0, 1, 1)
        cgrid.attach(Gtk.Label(label="Jam/hari:", xalign=0), 2, 0, 1, 1)
        cgrid.attach(self.sp_hours, 3, 0, 1, 1)
        cgrid.attach(Gtk.Label(label="Hari/bln:", xalign=0), 0, 1, 1, 1)
        cgrid.attach(self.sp_days, 1, 1, 1, 1)
        cgrid.attach(Gtk.Label(label="Rp/kWh:", xalign=0), 2, 1, 1, 1)
        cgrid.attach(self.sp_tariff, 3, 1, 1, 1)
        root.pack_start(cgrid, False, False, 0)

        self.lbl_calc_res = Gtk.Label(label="", xalign=0)
        self.lbl_calc_res.get_style_context().add_class("mono")
        root.pack_start(self.lbl_calc_res, False, False, 2)
        self._update_calc()

        # Footer buttons
        btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        btn_live_w = Gtk.Button(label="Pakai Daya Live")
        btn_live_w.connect("clicked", self._use_live_watt)
        btn_web = Gtk.Button(label="Buka Web Dashboard")
        btn_web.connect("clicked", self._open_web_dashboard)
        btns.pack_start(btn_live_w, True, True, 0)
        btns.pack_start(btn_web, True, True, 0)
        root.pack_end(btns, False, False, 0)

        self._last_wall_w = 25.0

    def _on_toggle_log(self, btn: Gtk.ToggleButton) -> None:
        want = btn.get_active()
        if want:
            if self.logger_lock.acquire():
                self.log_enabled = True
                self.last_log_ts = time.time()
                self.pending_dt = 0.0
                self.pending_wh = 0.0
                self.pending_rp = 0.0
                btn.set_label("Logger: ON")
            else:
                self.log_enabled = False
                btn.set_active(False)
                btn.set_label("Logger: STANDBY")
        else:
            self.log_enabled = False
            self.pending_dt = 0.0
            self.pending_wh = 0.0
            self.pending_rp = 0.0
            self.logger_lock.release()
            btn.set_label("Logger: OFF")

    def _use_live_watt(self, _btn: Gtk.Button) -> None:
        self.sp_watts.set_value(round(self._last_wall_w, 1))

    def _open_web_dashboard(self, _btn: Gtk.Button) -> None:
        url = "http://127.0.0.1:8765"
        if not _port_open("127.0.0.1", 8765):
            subprocess.Popen(
                [sys.executable, str(APP_DIR / "server.py")],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            GLib.timeout_add(900, lambda: (webbrowser.open(url), False)[1])
        else:
            webbrowser.open(url)

    def _update_calc(self, *_args) -> None:
        res = calculate_cost(
            watts=self.sp_watts.get_value(),
            hours_per_day=self.sp_hours.get_value(),
            days_per_month=self.sp_days.get_value(),
            tariff_rp_per_kwh=self.sp_tariff.get_value(),
        )
        self.lbl_calc_res.set_markup(
            f"<b>{_fmt_rp(res['cost_per_month'])}/bln</b> ({res['kwh_per_month']:.3f} kWh)  ·  "
            f"{_fmt_rp(res['cost_per_day'])}/hr  ·  {_fmt_rp(res['cost_per_year'])}/thn"
        )

    def _tick(self) -> bool:
        self.cfg = load_config()
        s = self.sensor.read(cfg=self.cfg, integrate=True)
        self._last_wall_w = s.wall_w

        now = time.time()
        if self.log_enabled and self.logger_lock.held:
            if 0.0 < s.dt <= MAX_INTEGRATION_DT_SEC:
                self.pending_dt += s.dt
                self.pending_wh += s.energy_wh_delta
                self.pending_rp += s.cost_rp_delta
            if self.pending_dt > 0 and (now - self.last_log_ts) >= float(self.cfg["log_interval_sec"]) * 0.9:
                self.db.insert_sample(
                    s,
                    dt_override=self.pending_dt,
                    wh_override=self.pending_wh,
                    rp_override=self.pending_rp,
                )
                self.pending_dt = 0.0
                self.pending_wh = 0.0
                self.pending_rp = 0.0
                self.last_log_ts = now

        proj_mo = (s.wall_w / 1000.0) * 8.0 * 30.0 * s.tariff_rp_per_kwh
        self.lbl_source.set_text(s.source_label.upper())
        self.lbl_watt.set_text(f"{s.wall_w:.1f} W")
        self.lbl_cost.set_text(
            f"{_fmt_rp_dec(s.cost_rp_per_hour)}/jam  ·  Proyeksi 8 jam/hari: {_fmt_rp(proj_mo)}/bln"
        )

        scale = max(25.0, s.wall_w)
        pkg_other = max(0.0, s.pkg_w - s.core_w - s.uncore_w)
        self.bars["core"][0].set_fraction(min(1.0, s.core_w / scale))
        self.bars["core"][1].set_text(f"{s.core_w:.2f} W")
        self.bars["uncore"][0].set_fraction(min(1.0, s.uncore_w / scale))
        self.bars["uncore"][1].set_text(f"{s.uncore_w:.2f} W")
        self.bars["pkgother"][0].set_fraction(min(1.0, pkg_other / scale))
        self.bars["pkgother"][1].set_text(f"{pkg_other:.2f} W")
        self.bars["dram"][0].set_fraction(min(1.0, s.dram_w / scale))
        self.bars["dram"][1].set_text(f"{s.dram_w:.2f} W")
        self.bars["dgpu"][0].set_fraction(min(1.0, s.dgpu_w / scale))
        if s.dgpu_name:
            self.bar_names["dgpu"].set_tooltip_text(s.dgpu_name)
            if s.dgpu_state == "suspended":
                self.bars["dgpu"][1].set_text("0.00 W (D3cold)")
            else:
                extra = f" · {s.dgpu_temp_c:.0f}°C" if s.dgpu_temp_c is not None else ""
                if s.dgpu_util_pct is not None:
                    extra += f" · {s.dgpu_util_pct:.0f}%"
                self.bars["dgpu"][1].set_text(f"{s.dgpu_w:.2f} W{extra}")
        else:
            self.bars["dgpu"][1].set_text("Tidak terdeteksi")
        self.bars["display"][0].set_fraction(min(1.0, s.display_w / scale))
        self.bars["display"][1].set_text(f"{s.display_w:.2f} W ({s.brightness_pct:.0f}%)")
        self.bars["base"][0].set_fraction(min(1.0, s.baseline_w / scale))
        if s.psys_used:
            self.bar_names["base"].set_text("Board (PSys)")
            self.bars["base"][1].set_text(f"{s.baseline_w:.2f} W (PSys {s.psys_raw_w:.1f}W)")
        else:
            self.bar_names["base"].set_text("Baseline Sistem")
            self.bars["base"][1].set_text(f"{s.baseline_w:.1f} W")
        self.bars["loss"][0].set_fraction(min(1.0, s.adapter_loss_w / scale))
        self.bars["loss"][1].set_text(f"{s.adapter_loss_w:.2f} W")
        if s.has_battery:
            self.bars["bat"][0].set_fraction(min(1.0, s.bat_pct / 100.0))
            self.bars["bat"][1].set_text(f"{s.bat_pct}% ({s.bat_status})")
            self.lbl_bat_info.set_text(
                f"Kesehatan {s.bat_health_pct:.1f}% ({s.bat_energy_full_wh:.2f}/{s.bat_energy_design_wh:.2f} Wh) · "
                f"{s.bat_cycle_count} siklus · {s.bat_charge_type}"
            )
        else:
            self.bars["bat"][0].set_fraction(0.0)
            self.bars["bat"][1].set_text("Tidak ada (PC / SBC)")
            self.lbl_bat_info.set_text("Perangkat tanpa baterai · Mode Listrik AC")

        if s.temps:
            t_txt = " · ".join(f"{t['label'].split(' (')[0]} {t['temp_c']:.0f}°C" for t in s.temps[:5])
            self.lbl_hw_temps.set_text(f"Suhu: {t_txt}")
            self.lbl_hw_temps.set_tooltip_text(" | ".join(f"{t['label']}: {t['temp_c']:.1f}°C" for t in s.temps))
        else:
            self.lbl_hw_temps.set_text("Suhu: tidak tersedia")

        fc_parts: list[str] = []
        if s.fans:
            fc_parts.append(" / ".join(f"{f['rpm']} RPM" for f in s.fans))
        if s.cpu_freq_mhz:
            fc_parts.append(f"CPU {s.cpu_freq_mhz} MHz")
        if s.igpu_freq_mhz is not None:
            fc_parts.append(f"iGPU {s.igpu_freq_mhz} MHz")
        if s.cpu_governor:
            fc_parts.append(s.cpu_governor)
        if s.kbd_backlight_level is not None and s.kbd_backlight_max:
            fc_parts.append(f"Kbd {s.kbd_backlight_level}/{s.kbd_backlight_max}")
        self.lbl_hw_fans.set_text(f"Kipas & Clock: {' · '.join(fc_parts) if fc_parts else '--'}")

        totals = self.db.get_totals()
        self.lbl_today.set_text(
            f"Hari ini: {totals['today_kwh']:.4f} kWh · {_fmt_rp(totals['today_rp'])} "
            f"({totals['today_hours']:.2f} jam)"
        )
        return True


def run_gui() -> None:
    if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
        print(
            "Error: tidak ada sesi desktop grafis (DISPLAY/WAYLAND_DISPLAY kosong).\n"
            "Gunakan 'wattku status' atau 'wattku web --no-open' untuk mode headless.",
            file=sys.stderr,
        )
        raise SystemExit(1)
    win = WattKuWindow()
    win.show_all()
    Gtk.main()


if __name__ == "__main__":
    run_gui()
