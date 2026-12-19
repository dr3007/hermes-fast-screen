#!/bin/sh
# Build the sandbox test browser (one WKWebView window that only loads http://127.0.0.1) as an ad-hoc signed app.
set -eu
cd "$(dirname "$0")"
APP="Iris Test Browser.app"
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS"
swiftc -O main.swift -o "$APP/Contents/MacOS/IrisTestBrowser" -framework Cocoa -framework WebKit
cat > "$APP/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleExecutable</key><string>IrisTestBrowser</string>
  <key>CFBundleIdentifier</key><string>ai.iris.fastlane.testbrowser</string>
  <key>CFBundleName</key><string>Iris Test Browser</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>1.0</string>
  <key>NSHighResolutionCapable</key><true/>
  <key>NSAppTransportSecurity</key><dict><key>NSAllowsLocalNetworking</key><true/></dict>
</dict></plist>
PLIST
codesign --force --sign - "$APP"
echo "built $APP"
