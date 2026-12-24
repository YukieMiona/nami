#!/usr/bin/env bash
# Build the miuix app on Linux (the miuix stage of the Dockerfile, or by hand). It does what build.ps1 does:
#   bash build.sh [cache folder] [fonts]   (the default cache folder is ../.miuix-cache)
# With the word `fonts`, it only gets Gradle and makes the two fonts in the cache folder (a Docker layer of its own).
# It needs Java 17 or newer, python3 with venv, curl and unzip. It downloads Gradle 9.9.3, the font MiSans and
# Fluent UI Emoji into the cache folder, and writes the bundle to build/dist/wasmJs/productionExecutable.
# The emoji font takes about 11 minutes the first time; the cache folder keeps it.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
mkdir -p "${1:-$here/../.miuix-cache}"
cache="$(cd "${1:-$here/../.miuix-cache}" && pwd)"
step="${2:-all}"
version="9.9.3"
gradle="$cache/gradle-$version/bin/gradle"
if [ ! -x "$gradle" ]; then
    curl -fsSL -o "$cache/gradle.zip" "https://services.gradle.org/distributions/gradle-$version-bin.zip"
    # The checksum of gradle-9.9.3-bin.zip from https://services.gradle.org/distributions/gradle-9.9.3-bin.zip.sha256.
    echo "4f2135b741f272acc88c168a52202a0a63fceee0cd61ee753da79694cd2b1e4b  $cache/gradle.zip" | sha256sum -c --quiet
    unzip -q -o "$cache/gradle.zip" -d "$cache"
    rm -f "$cache/gradle.zip"
fi

# The font MiSans (Xiaomi; free for commercial use, embedded with a note in the app; not modified, not committed).
if [ ! -f "$cache/MiSans.zip" ]; then
    curl -fsSL -o "$cache/MiSans.zip" "https://hyperos.mi.com/font-download/MiSans.zip"
fi
if [ ! -f "$cache/MiSans-License.pdf" ]; then
    curl -fsSL -o "$cache/MiSans-License.pdf" \
        "https://hyperos.mi.com/font-download/MiSans%E5%AD%97%E4%BD%93%E7%9F%A5%E8%AF%86%E4%BA%A7%E6%9D%83%E8%AE%B8%E5%8F%AF%E5%8D%8F%E8%AE%AE.pdf"
fi
echo "b6aa1fc827035922612df8edf36e5609bca1c5441e25cd57572204569b7b81d9  $cache/MiSans.zip" | sha256sum -c --quiet
echo "4a93a27cd2bd81b3b5ecfd0a853144a876fa26938a93a68443c67d74172fcb86  $cache/MiSans-License.pdf" | sha256sum -c --quiet
unzip -q -o -j "$cache/MiSans.zip" "MiSans/otf/MiSans-Regular.otf" -d "$cache"

# The emoji font: Fluent UI Emoji (Microsoft, MIT) as a COLRv1 font, made by emoji/make_font.py with nanoemoji.
if [ ! -f "$cache/emoji/NamiEmoji.ttf" ]; then
    mkdir -p "$cache/emoji"
    [ -x "$cache/emoji/venv/bin/python" ] || python3 -m venv "$cache/emoji/venv"
    "$cache/emoji/venv/bin/python" -m pip install --quiet "nanoemoji==0.16.0"
    PATH="$cache/emoji/venv/bin:$PATH" "$cache/emoji/venv/bin/python" "$here/emoji/make_font.py" \
        "$cache/emoji/work" "$cache/emoji/NamiEmoji.ttf"
fi
[ "$step" = "fonts" ] && exit 0

font_dir="$here/src/commonMain/composeResources/font"
mkdir -p "$font_dir"
cp "$cache/MiSans-Regular.otf" "$font_dir/misans_regular.otf"
cp "$cache/MiSans-License.pdf" "$here/src/wasmJsMain/resources/MiSans-License.pdf"
cp "$cache/emoji/NamiEmoji.ttf" "$font_dir/nami_emoji.ttf"
cp "$cache/emoji/FluentUI-Emoji-LICENSE.txt" "$here/src/wasmJsMain/resources/FluentUI-Emoji-LICENSE.txt"
# The files from the miuix example have the Apache-2.0 license, so its text goes into the bundle.
cp "$here/LICENSE-Apache-2.0.txt" "$here/src/wasmJsMain/resources/LICENSE-Apache-2.0.txt"

cd "$here"
GRADLE_USER_HOME="${GRADLE_USER_HOME:-$cache/gradle-home}" "$gradle" wasmJsBrowserDistribution --no-daemon --console=plain
