#!/usr/bin/env bash
# Wrap dist/AstroFiler into dist/AstroFiler-<version>-linux-<arch>.AppImage (x86_64 or aarch64 / Raspberry Pi 5).
# Usage: packaging/linux/build_appimage.sh <version>   (run from the repo root, after packaging/build.py)
set -euo pipefail
VERSION="${1:?version required}"
ARCH="$(uname -m)"
case "$ARCH" in
    x86_64) ;;
    aarch64|arm64) ARCH=aarch64 ;;
    *) echo "Unsupported architecture: $ARCH" >&2; exit 1 ;;
esac

APPDIR="build/AstroFiler.AppDir"
rm -rf "$APPDIR"
mkdir -p "$APPDIR/usr/lib" "$APPDIR/usr/share/applications"
cp -R dist/AstroFiler "$APPDIR/usr/lib/astrofiler"
# The GLib stack must come from the host: the build machine's (older) copy clashes with the host's
# gio/gvfs/dconf modules ("undefined symbol: g_task_set_static_name") and corrupts Qt's use of them.
find "$APPDIR/usr/lib/astrofiler" \( -name 'libglib-2.0.so*' -o -name 'libgio-2.0.so*' -o -name 'libgobject-2.0.so*' \
    -o -name 'libgmodule-2.0.so*' -o -name 'libgthread-2.0.so*' \) -delete
cp astrofiler.png "$APPDIR/astrofiler.png"
cp "$APPDIR/astrofiler.png" "$APPDIR/.DirIcon"
# hicolor copy too, so launchers that integrate the AppImage find the icon by name
mkdir -p "$APPDIR/usr/share/icons/hicolor/256x256/apps"
cp "$APPDIR/astrofiler.png" "$APPDIR/usr/share/icons/hicolor/256x256/apps/astrofiler.png"

cat > "$APPDIR/astrofiler.desktop" <<'DESKTOP'
[Desktop Entry]
Type=Application
Name=AstroFiler
Comment=Astronomical image management
Exec=AstroFiler
Icon=astrofiler
Categories=Science;Astronomy;Graphics;
Terminal=false
DESKTOP
cp "$APPDIR/astrofiler.desktop" "$APPDIR/usr/share/applications/"

cat > "$APPDIR/AppRun" <<'APPRUN'
#!/bin/sh
HERE="$(dirname "$(readlink -f "$0")")"
exec "$HERE/usr/lib/astrofiler/AstroFiler" "$@"
APPRUN
chmod +x "$APPDIR/AppRun"

TOOL="build/appimagetool-$ARCH.AppImage"
if [ ! -x "$TOOL" ]; then
    wget -q -O "$TOOL" "https://github.com/AppImage/appimagetool/releases/download/continuous/appimagetool-$ARCH.AppImage"
    chmod +x "$TOOL"
fi

OUT="dist/AstroFiler-${VERSION}-linux-${ARCH}.AppImage"
APPIMAGE_EXTRACT_AND_RUN=1 ARCH="$ARCH" "$TOOL" "$APPDIR" "$OUT"
echo "Built $OUT"
