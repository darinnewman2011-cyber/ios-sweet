#!/bin/bash
# Builds Beryllium (this app) for Xcode's iOS Simulator (iOS 26+, the Mac's own CPU): out-sim/BerylliumConnect.app.
# On the simulator the A8-only parts (kern.sweet_power, the Wi-Fi/Bluetooth sysctls) report that they are missing.
#   bash build-sim.sh            build only
#   bash build-sim.sh run        build, boot an iOS 26 simulator, install and launch
set -euo pipefail
cd "$(dirname "$0")"
SDK=$(xcrun --sdk iphonesimulator --show-sdk-path)
ARCH=$(uname -m)
rm -rf out-sim && mkdir -p out-sim/BerylliumConnect.app
xcrun --sdk iphonesimulator clang -arch "$ARCH" -mios-simulator-version-min=26.0 -isysroot "$SDK" -fobjc-arc -O2 -Wall -Wextra \
	-Wno-unused-parameter -framework UIKit -framework Foundation -framework CoreGraphics -framework QuartzCore \
	-framework SystemConfiguration -framework CallKit -o out-sim/BerylliumConnect.app/BerylliumConnect main.m
cp Info.plist out-sim/BerylliumConnect.app/Info.plist
plutil -replace CFBundleSupportedPlatforms -json '["iPhoneSimulator"]' out-sim/BerylliumConnect.app/Info.plist
plutil -convert binary1 out-sim/BerylliumConnect.app/Info.plist
codesign -s - --force out-sim/BerylliumConnect.app
echo "built out-sim/BerylliumConnect.app ($ARCH)"
if [ "${1:-}" = run ]; then
	UDID=$(xcrun simctl list devices available -j | python3 -c 'import json,sys
d=json.load(sys.stdin)["devices"]
for rt,devs in sorted(d.items(),reverse=True):
    if "iOS-26" in rt:
        for x in devs:
            if x["name"].startswith("iPhone"): print(x["udid"]); sys.exit()')
	xcrun simctl boot "$UDID" 2>/dev/null || true
	open -a Simulator --args -CurrentDeviceUDID "$UDID"
	xcrun simctl install "$UDID" out-sim/BerylliumConnect.app
	xcrun simctl launch "$UDID" com.beryllium.connect
fi
