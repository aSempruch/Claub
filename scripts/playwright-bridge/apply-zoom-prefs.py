#!/usr/bin/env python3
"""Set Chromium's native page zoom in each agent profile's Default/Preferences.

Reads the bridge config's profiles_root and merges the zoom keys into the
Preferences of every profile under it, `<profiles_root>/<instance>/<agent>`
(preserving everything else). Name `instance/agent` pairs to do only those,
creating the profile if the bridge has not yet: run it for a new agent
before its first browser call. Idempotent.

Why native zoom (Preferences) instead of CSS zoom (init.js)?
  CSS `zoom` on documentElement breaks hCaptcha rendering — cross-origin
  iframes don't inherit it, so the captcha content lays out smaller than its
  parent-side iframe element, click-misaligned. Native zoom (Cmd+- equivalent)
  works in the compositor and propagates to iframes correctly.

Chromium zoom level math: zoom_level = log(factor) / log(1.2)
  80%: log(0.8)/log(1.2) ≈ -1.2238

Do NOT run while Chromium has the profile open — Chromium will overwrite
your changes on shutdown.
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

ZOOM_LEVEL = -1.2238  # 80%
DEFAULT_BRIDGE_CONFIG = Path.home() / "Library/Application Support/claub-playwright-bridge/config.json"


def apply(profile_dir: Path) -> None:
    prefs_path = profile_dir / "Default" / "Preferences"
    if prefs_path.exists():
        data = json.loads(prefs_path.read_text())
    else:
        prefs_path.parent.mkdir(parents=True, exist_ok=True)
        data = {}

    data.setdefault("profile", {})["default_zoom_level"] = ZOOM_LEVEL
    data.setdefault("partition", {})["default_zoom_level"] = {"x": ZOOM_LEVEL}

    prefs_path.write_text(json.dumps(data, separators=(",", ":")))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_BRIDGE_CONFIG,
        help=f"bridge config JSON (default: {DEFAULT_BRIDGE_CONFIG})",
    )
    ap.add_argument("profiles", nargs="*", metavar="instance/agent",
                    help="only these profiles (default: every existing one)")
    args = ap.parse_args()

    root = Path(json.loads(args.config.read_text())["profiles_root"])
    if args.profiles:
        names = []
        for name in args.profiles:
            parts = name.split("/")
            if len(parts) != 2 or not all(re.fullmatch(r"[A-Za-z0-9_-]+", p) for p in parts):
                ap.error(f"expected instance/agent, got {name!r}")
            names.append(name)
    else:
        names = sorted(f"{i.name}/{a.name}" for i in root.iterdir() if i.is_dir()
                       for a in i.iterdir() if a.is_dir())
    for name in names:
        profile_dir = root / name
        apply(profile_dir)
        print(f"OK: {name} ({profile_dir})")


if __name__ == "__main__":
    main()
