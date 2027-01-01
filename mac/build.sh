#!/bin/bash
# Build a test image by default. A distribution build requires both Apple identities.
set -euo pipefail
cd "$(dirname "$0")"
[[ $(uname -s) == Darwin ]] || { echo 'Requires macOS and Xcode tools.' >&2; exit 1; }
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
app="$work/image/Mailrag.app"
mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources"
cp Info.plist "$app/Contents/"
plutil -lint Info.plist
cp ../LICENSE ../THIRD_PARTY.md "$app/Contents/Resources/"
ln -s /Applications "$work/image/Applications"
flags=(-swift-version 5 -enable-bare-slash-regex -parse-as-library)
xcrun swiftc "${flags[@]}" Server.swift ConnectionForm.swift Tests.swift -o "$work/tests"
"$work/tests"
for arch in arm64 x86_64; do
    xcrun swiftc "${flags[@]}" -O -target "$arch-apple-macosx14.0" -framework Carbon \
        Server.swift ConnectionForm.swift Mailrag.swift -o "$work/$arch"
done
xcrun lipo -create "$work/arm64" "$work/x86_64" -output "$app/Contents/MacOS/Mailrag"
identity=-
name=Mailrag-test.dmg
if [[ -n ${MAILRAG_SIGN_IDENTITY:-}${MAILRAG_NOTARY_PROFILE:-} ]]; then
    identity=${MAILRAG_SIGN_IDENTITY:?Developer ID Application identity required}
    : "${MAILRAG_NOTARY_PROFILE:?Keychain notary profile required}"
    [[ $identity != - ]] || exit 1
    name=Mailrag.dmg
fi
codesign --force --options runtime --sign "$identity" "$app"
codesign --verify --strict --deep "$app"
hdiutil create -volname Mailrag -srcfolder "$work/image" -format UDZO "$work/$name"
if [[ $identity != - ]]; then
    codesign --timestamp --sign "$identity" "$work/$name"
    xcrun notarytool submit "$work/$name" --keychain-profile "$MAILRAG_NOTARY_PROFILE" --wait
    xcrun stapler staple "$work/$name"
    xcrun stapler validate "$work/$name"
fi
hdiutil verify "$work/$name"
mkdir -p ../dist
mv "$work/$name" ../dist/
shasum -a 256 "../dist/$name"
