#!/usr/bin/env python3
"""Make the emoji font of the miuix app from Fluent UI Emoji (Microsoft, MIT).

The canvas of Compose has no emoji of the device, and MiSans has none. This program takes the Flat
SVG of each emoji of a pinned commit of https://github.com/microsoft/fluentui-emoji (the Default skin
tone), names it by its code points, and compiles a COLRv1 font with nanoemoji. The font and the
license of Fluent UI Emoji go into the bundle; neither is committed.

    python make_font.py <work folder> <output .ttf>

It needs nanoemoji (pip) and the network. The first run downloads about 140 MB and takes a while.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

COMMIT = "1ffb34c752ecf5d402f04cfb4b392c77f57c54bc"
URL = f"https://codeload.github.com/microsoft/fluentui-emoji/zip/{COMMIT}"


def code_name(unicode: str) -> str:
    """`1f468 200d 1f469` -> `emoji_u1f468_200d_1f469` (no FE0F, as the Noto names)."""
    parts = [part.lower() for part in unicode.replace("-", " ").split() if part.lower() != "fe0f"]
    return "emoji_u" + "_".join(parts)


def main() -> int:
    work, output = Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve()
    work.mkdir(parents=True, exist_ok=True)
    archive = work / f"fluentui-emoji-{COMMIT[:7]}.zip"
    if not archive.exists():
        with urllib.request.urlopen(URL, timeout=600) as answer, open(archive, "wb") as out:
            shutil.copyfileobj(answer, out)
    svg = work / "svg"
    if svg.exists():
        shutil.rmtree(svg)
    svg.mkdir()
    taken = 0
    with zipfile.ZipFile(archive) as z:
        names = set(z.namelist())
        root = next(iter(names)).split("/")[0]
        for name in sorted(names):
            if not name.endswith("/metadata.json") or name.count("/") != 3:
                continue
            folder = name.rsplit("/", 1)[0]
            meta = json.loads(z.read(name))
            unicode = str(meta.get("unicode") or "")
            if not unicode:
                continue
            flat = [n for n in names if n.startswith(folder + "/Flat/") and n.endswith(".svg")]
            flat = flat or [n for n in names if n.startswith(folder + "/Default/Flat/") and n.endswith(".svg")]
            if not flat:
                continue
            (svg / f"{code_name(unicode)}.svg").write_bytes(z.read(flat[0]))
            taken += 1
        licence = f"{root}/LICENSE"
        if licence in names:
            (output.parent / "FluentUI-Emoji-LICENSE.txt").write_bytes(z.read(licence))
    print(f"svg files: {taken}")
    build = work / "build"
    # A config file with a glob, not 1595 paths: Windows allows 32767 characters on a command line (WinError 206).
    config = work / "nami_emoji.toml"
    config.write_text(
        f'family = "Nami Emoji"\noutput_file = "{output.name}"\ncolor_format = "glyf_colr_1"\n\n'
        '[axis.wght]\nname = "Weight"\ndefault = 400\n\n'
        '[master.regular]\nstyle_name = "Regular"\nsrcs = ["svg/*.svg"]\n\n'
        '[master.regular.position]\nwght = 400\n',
        encoding="utf-8",
    )
    command = [sys.executable, "-m", "nanoemoji.nanoemoji", "--build_dir", str(build), str(config)]
    subprocess.run(command, check=True, cwd=work)
    shutil.copy(build / output.name, output)
    print(f"font: {output} {output.stat().st_size} bytes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
