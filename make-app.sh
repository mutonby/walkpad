#!/bin/zsh
# Builds WalkPad.app in this folder: a windowless launcher that keeps server.py alive
# (relaunching it if it crashes) and that macOS allows to use Bluetooth.
set -e
DIR="${0:A:h}"
UV="$(command -v uv || true)"
[[ -z "$UV" ]] && { echo "uv is missing: https://docs.astral.sh/uv/  (brew install uv)"; exit 1; }

APP="$DIR/WalkPad.app"
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS"

cat > "$APP/Contents/MacOS/WalkPad" <<SH
#!/bin/zsh
# Keeps the WalkPad server alive (relaunches it if it crashes).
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
  <key>NSBluetoothAlwaysUsageDescription</key><string>WalkPad reads steps and speed from your treadmill.</string>
</dict></plist>
PLIST

codesign --force --sign - "$APP"   # ad-hoc signature: macOS remembers the Bluetooth permission
echo "Done: $APP"
echo "Open it once (open \"$APP\") and allow Bluetooth access."
