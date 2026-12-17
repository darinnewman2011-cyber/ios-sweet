#!/bin/bash
# Builds Sweet Connect for iOS 26 arm64 on a Mac (CI: .github/workflows/apps.yml): out/BerylliumConnect.app, ad-hoc signed,
# plus out/BerylliumConnect.tar for copying into the root image's /Applications.
set -euo pipefail
cd "$(dirname "$0")"
SDK=$(xcrun --sdk iphoneos --show-sdk-path)
rm -rf out && mkdir -p out/BerylliumConnect.app
xcrun --sdk iphoneos clang -arch arm64 -miphoneos-version-min=26.0 -isysroot "$SDK" -fobjc-arc -O2 -Wall -Wextra -Wno-unused-parameter \
	-framework UIKit -framework Foundation -framework CoreGraphics -framework QuartzCore -framework SystemConfiguration -framework CallKit -o out/BerylliumConnect.app/BerylliumConnect main.m
cp Info.plist out/BerylliumConnect.app/Info.plist
plutil -convert binary1 out/BerylliumConnect.app/Info.plist
codesign -s - --force --entitlements entitlements.plist out/BerylliumConnect.app
codesign -dv out/BerylliumConnect.app 2>&1 | head -5
tar -C out -cf out/BerylliumConnect.tar BerylliumConnect.app
ls -l out
