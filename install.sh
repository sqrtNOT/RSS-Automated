#!/usr/bin/env bash
# Install RSS-automated for the current user (no root needed).
#   ./install.sh            install or upgrade
#   ./install.sh --uninstall
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PREFIX="${PREFIX:-$HOME/.local}"
BINDIR="$PREFIX/bin"
VENV="${XDG_DATA_HOME:-$HOME/.local/share}/rss-automated/venv"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
DBUS_DIR="$PREFIX/share/dbus-1/services"
APP_DIR="$PREFIX/share/applications"
ICON_DIR="$PREFIX/share/icons/hicolor/scalable/apps"
DOC_DIR="$PREFIX/share/doc/rss-automated"

if [[ "${1:-}" == "--uninstall" ]]; then
    systemctl --user disable --now rss-automated.service 2>/dev/null || true
    rm -f "$BINDIR/rssa" "$BINDIR/rssa-daemon" "$BINDIR/rss-automated" \
          "$UNIT_DIR/rss-automated.service" "$DBUS_DIR/io.github.rss_automated.Daemon.service" \
          "$APP_DIR/io.github.rss_automated.desktop" "$ICON_DIR/io.github.rss_automated.svg"
    rm -rf "$VENV" "$DOC_DIR"
    systemctl --user daemon-reload 2>/dev/null || true
    echo "Uninstalled. Your feeds and settings are still in ~/.local/share/rss-automated and ~/.config/rss-automated."
    exit 0
fi

missing=()
python3 -c 'import gi' 2>/dev/null || missing+=(python3-gi)
python3 -c 'import gi; gi.require_version("Gtk","4.0")' 2>/dev/null || missing+=(gir1.2-gtk-4.0)
python3 -c 'import gi; gi.require_version("Adw","1")' 2>/dev/null || missing+=(gir1.2-adw-1)
command -v yt-dlp >/dev/null || echo "warning: yt-dlp is not on PATH; set its location in Preferences → yt-dlp"
command -v ffmpeg >/dev/null || missing+=(ffmpeg)
if (( ${#missing[@]} )); then
    echo "Missing system packages: ${missing[*]}"
    echo "On Debian/Ubuntu:  sudo apt install ${missing[*]}"
    [[ " ${missing[*]} " == *" gir1.2-gtk-4.0 "* || " ${missing[*]} " == *" gir1.2-adw-1 "* ]] && \
        echo "(The background service and the rssa CLI work without GTK; the window needs it.)"
fi

echo "Creating environment in $VENV"
python3 -m venv --system-site-packages "$VENV"
"$VENV/bin/python" -m pip install --quiet --upgrade pip
"$VENV/bin/python" -m pip install --quiet "$SRC"

mkdir -p "$BINDIR" "$UNIT_DIR" "$DBUS_DIR" "$APP_DIR" "$ICON_DIR" "$DOC_DIR"
for b in rssa rssa-daemon rss-automated; do ln -sf "$VENV/bin/$b" "$BINDIR/$b"; done
sed -e "s|@BINDIR@|$BINDIR|g" -e "s|@PREFIX@|$PREFIX|g" "$SRC/data/rss-automated.service" > "$UNIT_DIR/rss-automated.service"
sed -e "s|@BINDIR@|$BINDIR|g" "$SRC/data/io.github.rss_automated.Daemon.service" > "$DBUS_DIR/io.github.rss_automated.Daemon.service"
install -m644 "$SRC/data/io.github.rss_automated.desktop" "$APP_DIR/"
install -m644 "$SRC/data/icons/hicolor/scalable/apps/io.github.rss_automated.svg" "$ICON_DIR/"
install -m644 "$SRC/README.md" "$SRC/SPEC.md" "$DOC_DIR/"
update-desktop-database "$APP_DIR" 2>/dev/null || true
gtk-update-icon-cache -q -t "$PREFIX/share/icons/hicolor" 2>/dev/null || true

systemctl --user daemon-reload
# Stop a daemon started outside systemd (e.g. from a dev checkout) so the service can own the bus name.
gdbus call --session --dest io.github.rss_automated.Daemon --object-path /io/github/rss_automated/Daemon \
    --method io.github.rss_automated.Daemon.Quit >/dev/null 2>&1 && sleep 1 || true
systemctl --user enable rss-automated.service
systemctl --user restart rss-automated.service

echo
echo "Installed. The background service is running and starts at login."
echo "  Open the app:   rss-automated   (or find RSS-automated in your app menu)"
echo "  Command line:   rssa status"
echo "  Service logs:   journalctl --user -u rss-automated -f"
case ":$PATH:" in *":$BINDIR:"*) ;; *) echo "Note: add $BINDIR to your PATH." ;; esac
