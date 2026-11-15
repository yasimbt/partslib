#!/bin/sh
# Builds partslib.app (spec D8) with the Xcode command line tools; no Xcode project needed.
#   macos/build.sh            build into macos/dist/
#   macos/build.sh --install  also copy it to ~/Applications
set -eu
here=$(cd "$(dirname "$0")" && pwd)
root=$(dirname "$here")
dist="$here/dist"
app="$dist/partslib.app"
work="$dist/work"
# Apple's toolchain, even inside nix develop, which can put its own compilers first.
swiftc="/usr/bin/xcrun swiftc"
target="$(uname -m)-apple-macos15.0"

rm -rf "$app" "$work"
mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources" "$work"

$swiftc -O -swift-version 5 -parse-as-library -target "$target" \
  -o "$app/Contents/MacOS/partslib" "$here"/Sources/*.swift

$swiftc -O -target "$target" -o "$work/icon" "$here/Icon.swift"
"$work/icon" "$work/AppIcon.iconset"
/usr/bin/iconutil -c icns -o "$app/Contents/Resources/AppIcon.icns" "$work/AppIcon.iconset"

/usr/bin/sed "s|@ROOT@|$root|" "$here/Info.plist" > "$app/Contents/Info.plist"
/usr/bin/plutil -lint -s "$app/Contents/Info.plist"
/usr/bin/codesign --force --sign - "$app"
rm -rf "$work"
echo "built $app"

if [ "${1:-}" = "--install" ]; then
  mkdir -p "$HOME/Applications"
  rm -rf "$HOME/Applications/partslib.app"
  cp -R "$app" "$HOME/Applications/"
  echo "installed $HOME/Applications/partslib.app"
fi
