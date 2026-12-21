#!/usr/bin/env python3
"""Rebuild ``bot/src/claude_assistant/mdi/icons.json.gz`` from a Material Design Icons release on npm.

    python3 scripts/update-mdi-icons.py 7.4.47

Reads ``@mdi/js`` (each icon's SVG path, 24x24 viewBox) and ``@mdi/svg``'s ``meta.json`` (names and aliases),
drops deprecated icons, and writes ``[[name, path, [aliases…]], …]`` with the version in ``VERSION`` and the
icons' licence beside it. Only the standard library: run it with any Python 3.
"""
from __future__ import annotations

import gzip
import io
import json
import re
import sys
import tarfile
import urllib.request
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "bot" / "src" / "claude_assistant" / "mdi"


def package(name: str, version: str) -> tarfile.TarFile:
    url = f"https://registry.npmjs.org/@mdi/{name}/-/{name}-{version}.tgz"
    with urllib.request.urlopen(url, timeout=60) as response:
        return tarfile.open(fileobj=io.BytesIO(response.read()), mode="r:gz")


def read(tar: tarfile.TarFile, member: str) -> str:
    handle = tar.extractfile(member)
    assert handle is not None, member
    return handle.read().decode()


def camel(name: str) -> str:
    return "mdi" + "".join(part[:1].upper() + part[1:] for part in name.split("-"))


def main(version: str) -> None:
    js, svg = package("js", version), package("svg", version)
    paths = dict(re.findall(r'export var (mdi\w+) = "([^"]+)"', read(js, "package/mdi.js")))
    meta = json.loads(read(svg, "package/meta.json"))
    rows = [[m["name"], paths[camel(m["name"])], sorted(m["aliases"])]
            for m in meta if not m["deprecated"] and camel(m["name"]) in paths]
    rows.sort(key=lambda row: row[0])
    OUT.mkdir(exist_ok=True)
    # mtime=0: the same release gives the same bytes.
    (OUT / "icons.json.gz").write_bytes(gzip.compress(json.dumps(rows, separators=(",", ":")).encode(), 9, mtime=0))
    (OUT / "VERSION").write_text(version + "\n")
    (OUT / "LICENSE").write_text(read(svg, "package/LICENSE"))
    print(f"{len(rows)} icons from Material Design Icons {version}")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    main(sys.argv[1])
