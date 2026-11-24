#!/usr/bin/env bash
# Removes the app. Your VPS servers, tokens and ~/.config/vipiny are kept:
# delete servers from inside the app first if you don't need them anymore.
set -euo pipefail
APP_ID=io.github.yandyrohman.Vipiny
PREFIX="${PREFIX:-$HOME/.local}"
rm -rf "$PREFIX/share/vipiny" "$PREFIX/bin/vipiny" \
  "$PREFIX/share/applications/$APP_ID.desktop" \
  "$PREFIX/share/icons/hicolor/scalable/apps/$APP_ID.svg" \
  "$PREFIX/share/icons/hicolor/symbolic/apps/$APP_ID-symbolic.svg"
gtk-update-icon-cache -q -t "$PREFIX/share/icons/hicolor" 2>/dev/null || true
update-desktop-database -q "$PREFIX/share/applications" 2>/dev/null || true
echo "Vipiny dihapus. Data di ~/.config/vipiny tidak disentuh."
