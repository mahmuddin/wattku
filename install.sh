#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="$HOME/.local/bin"
BIN_PATH="$BIN_DIR/wattku"
SYSTEMD_DIR="$HOME/.config/systemd/user"
SERVICE_PATH="$SYSTEMD_DIR/wattku-web.service"
APP_DIR="$HOME/.local/share/applications"
DESKTOP_PATH="$APP_DIR/wattku.desktop"
ICON_DIR="$HOME/.local/share/icons/hicolor/scalable/apps"
ICON_PATH="$ICON_DIR/wattku.svg"

UNINSTALL=0
NO_SERVICE=0
ENABLE_RAPL=0
PORT=8765

usage() {
  cat <<EOF
Penggunaan: ./install.sh [opsi]

Opsi:
  --port <PORT>   Port Web Dashboard untuk service systemd (default: 8765)
  --no-service    Jangan pasang/aktifkan unit systemd --user
  --rapl          Pasang aturan udev (butuh sudo) agar Intel/AMD RAPL bisa dibaca user biasa
  --uninstall     Hapus wrapper CLI, service systemd, shortcut desktop, dan ikon
  -h, --help      Tampilkan bantuan ini
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --uninstall)
      UNINSTALL=1
      shift
      ;;
    --no-service)
      NO_SERVICE=1
      shift
      ;;
    --rapl)
      ENABLE_RAPL=1
      shift
      ;;
    --port)
      PORT="${2:-}"
      if [[ -z "$PORT" ]]; then
        echo "Error: --port membutuhkan nilai angka." >&2
        exit 1
      fi
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Opsi tidak dikenal: $1" >&2
      usage
      exit 1
      ;;
  esac
done

if [[ "$UNINSTALL" -eq 1 ]]; then
  echo "Menghapus instalasi WattKu..."
  if command -v systemctl >/dev/null 2>&1; then
    systemctl --user disable --now wattku-web.service 2>/dev/null || true
  fi
  rm -f "$BIN_PATH" "$SERVICE_PATH" "$DESKTOP_PATH" "$ICON_PATH"
  if command -v systemctl >/dev/null 2>&1; then
    systemctl --user daemon-reload 2>/dev/null || true
  fi
  echo "Selesai. Konfigurasi (~/.config/wattku) dan riwayat DB (~/.local/share/wattku) tetap dipertahankan."
  exit 0
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "Error: python3 tidak ditemukan. Pasang Python 3.10+ terlebih dahulu." >&2
  exit 1
fi

if ! python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)'; then
  echo "Error: WattKu membutuhkan Python 3.10 atau lebih baru (terdeteksi: $(python3 --version))." >&2
  exit 1
fi

mkdir -p "$BIN_DIR" "$APP_DIR" "$ICON_DIR"

cat > "$BIN_PATH" <<EOF
#!/usr/bin/env bash
exec python3 "$SCRIPT_DIR/cli.py" "\$@"
EOF
chmod +x "$BIN_PATH"
echo "[OK] CLI wrapper dipasang: $BIN_PATH"

if [[ -f "$SCRIPT_DIR/wattku.svg" ]]; then
  cp "$SCRIPT_DIR/wattku.svg" "$ICON_PATH"
  echo "[OK] Ikon dipasang: $ICON_PATH"
fi

cat > "$DESKTOP_PATH" <<EOF
[Desktop Entry]
Type=Application
Name=WattKu
Comment=Monitor & Kalkulator Penggunaan Listrik Linux
Exec=$BIN_PATH gui
Icon=wattku
Terminal=false
Categories=Utility;System;Monitor;
EOF
echo "[OK] Shortcut aplikasi dipasang: $DESKTOP_PATH"

if [[ "$NO_SERVICE" -eq 0 ]] && command -v systemctl >/dev/null 2>&1; then
  mkdir -p "$SYSTEMD_DIR"
  cat > "$SERVICE_PATH" <<EOF
[Unit]
Description=WattKu Web Dashboard & Power Logger (127.0.0.1:$PORT)

[Service]
Type=simple
WorkingDirectory=$SCRIPT_DIR
ExecStart=/usr/bin/env python3 "$SCRIPT_DIR/cli.py" web --no-open --port $PORT
Environment=PYTHONUNBUFFERED=1
Restart=on-failure
RestartSec=5s

[Install]
WantedBy=default.target
EOF
  if systemctl --user daemon-reload >/dev/null 2>&1 && systemctl --user enable --now wattku-web.service >/dev/null 2>&1; then
    echo "[OK] Service systemd --user aktif: http://127.0.0.1:$PORT/"
  else
    echo "[INFO] Unit systemd dibuat di $SERVICE_PATH, namun sesi systemd --user tidak aktif saat ini."
    echo "       Jalankan manual: wattku web --no-open --port $PORT"
  fi
fi

if [[ "$ENABLE_RAPL" -eq 1 ]]; then
  RULE_PATH="/etc/udev/rules.d/90-wattku-rapl.rules"
  echo "Memasang aturan udev untuk akses baca RAPL ($RULE_PATH)..."
  sudo tee "$RULE_PATH" >/dev/null <<'EOF'
SUBSYSTEM=="powercap", ACTION=="add|change", RUN+="/bin/chmod -R a+r /sys/devices/virtual/powercap"
EOF
  sudo udevadm control --reload-rules
  sudo udevadm trigger --subsystem-match=powercap || true
  sudo chmod -R a+r /sys/devices/virtual/powercap 2>/dev/null || true
  echo "[OK] Aturan udev RAPL terpasang."
fi

if ! python3 -c "import gi; gi.require_version('Gtk', '3.0')" 2>/dev/null; then
  echo "[INFO] PyGObject/GTK3 belum terpasang. CLI & Web Dashboard tetap berjalan normal."
  echo "       Untuk GUI desktop ('wattku gui'), pasang python3-gobject/gtk3 (Fedora) atau python3-gi gir1.2-gtk-3.0 (Ubuntu/Debian)."
fi

case ":$PATH:" in
  *":$BIN_DIR:"*) ;;
  *)
    echo "[INFO] Tambahkan $BIN_DIR ke PATH Anda (mis. di ~/.bashrc): export PATH=\"\$HOME/.local/bin:\$PATH\""
    ;;
esac

echo "Instalasi WattKu selesai. Coba jalankan: $BIN_PATH status"
