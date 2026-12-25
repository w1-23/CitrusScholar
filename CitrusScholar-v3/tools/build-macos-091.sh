#!/usr/bin/env bash
# Run on a native Mac with the verified desktop build-input archive and Node 22.
set -euo pipefail

[[ "$(uname -s)" == Darwin ]] || { echo 'Requires a native macOS host.' >&2; exit 2; }
[[ $# -eq 2 ]] || { echo 'Usage: bash build-macos-091.sh desktop-0.91-final-input.tar.gz output-directory' >&2; exit 2; }
command -v npm >/dev/null
command -v hdiutil >/dev/null
expected='df49198bd26931f25a8d6b893bd817f384b8b98c974c0850bb4ee4f76ed51a5c'
archive="$(cd "$(dirname "$1")" && pwd)/$(basename "$1")"
actual=$(shasum -a 256 "$archive" | awk '{print $1}')
[[ "$actual" == "$expected" ]] || { echo 'Unexpected source archive checksum.' >&2; exit 1; }
mkdir -p "$2"
output=$(cd "$2" && pwd)
work=$(mktemp -d "${TMPDIR:-/tmp}/citrus-091.XXXXXXXX")
tar -xzf "$archive" -C "$work"
cd "$work"
node -p 'process.version'
npm ci --no-audit --no-fund
npm run build
# Leave signing discovery in the runner's control. The default is test packages without signing.
export CSC_IDENTITY_AUTO_DISCOVERY=${CSC_IDENTITY_AUTO_DISCOVERY:-false}
./node_modules/.bin/electron-builder --mac dmg --arm64 --x64 --config electron-builder.yml --publish never
validate_image() (
  local arch=$1 cpu=$2 image=$3 mount app
  hdiutil verify "$image"
  mount=$(mktemp -d "$work/mount.XXXXXXXX")
  hdiutil attach -readonly -nobrowse -mountpoint "$mount" "$image" >/dev/null
  trap 'hdiutil detach "$mount" >/dev/null' EXIT
  app="$mount/CitrusScholar.app/Contents"
  test "$(lipo -archs "$app/MacOS/CitrusScholar")" = "$cpu"
  test "$(/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' "$app/Info.plist")" = '0.91.0'
  local bundle_icon
  bundle_icon=$(/usr/libexec/PlistBuddy -c 'Print :CFBundleIconFile' "$app/Info.plist")
  [[ "$bundle_icon" == *.icns ]] || bundle_icon+=.icns
  test -s "$app/Resources/$bundle_icon"
  cmp -s build/icon.png "$app/Resources/icon.png"
)
for arch in arm64 x64; do
  name="CitrusScholar-0.91-$arch.dmg"
  cpu=$arch
  [[ "$arch" != x64 ]] || cpu=x86_64
  test -s "release/$name"
  validate_image "$arch" "$cpu" "release/$name"
  if [[ -e "$output/$name" ]] && ! cmp -s "release/$name" "$output/$name"; then
    echo "Refusing to replace an existing different $name" >&2; exit 1
  fi
done
for arch in arm64 x64; do
  name="CitrusScholar-0.91-$arch.dmg"
  [[ -e "$output/$name" ]] || cp "release/$name" "$output/$name"
  cmp -s "release/$name" "$output/$name"
done
(cd "$output" && shasum -a 256 CitrusScholar-0.91-arm64.dmg CitrusScholar-0.91-x64.dmg > SHA256SUMS-macOS.txt)
printf 'Verified disk images in %s\nBuild retained in %s\n' "$output" "$work"
