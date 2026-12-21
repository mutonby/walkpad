#!/bin/zsh
# Crea WalkPad.app en esta carpeta: un lanzador sin ventana que mantiene vivo server.py
# (lo relanza si se cae) y que macOS deja usar el Bluetooth.
set -e
DIR="${0:A:h}"
UV="$(command -v uv || true)"
[[ -z "$UV" ]] && { echo "Falta uv: https://docs.astral.sh/uv/  (brew install uv)"; exit 1; }

APP="$DIR/WalkPad.app"
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS"

cat > "$APP/Contents/MacOS/WalkPad" <<SH
#!/bin/zsh
# Mantiene vivo el servidor de WalkPad (se relanza si se cae).
cd "$DIR" || exit 1
while true; do
  "$UV" run --quiet server.py >> walkpad.log 2>&1
  sleep 5
done
SH
chmod +x "$APP/Contents/MacOS/WalkPad"

cat > "$APP/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleName</key><string>WalkPad</string>
  <key>CFBundleIdentifier</key><string>com.walkpad.server</string>
  <key>CFBundleExecutable</key><string>WalkPad</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleVersion</key><string>1.0</string>
  <key>LSUIElement</key><true/>
  <key>NSBluetoothAlwaysUsageDescription</key><string>WalkPad lee los pasos y la velocidad de tu cinta de andar.</string>
</dict></plist>
PLIST

codesign --force --sign - "$APP"   # firma ad hoc: macOS recuerda el permiso de Bluetooth
echo "Listo: $APP"
echo "Ábrela una vez (open \"$APP\") y acepta el permiso de Bluetooth."
