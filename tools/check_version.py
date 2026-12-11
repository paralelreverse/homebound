#!/usr/bin/env python3
"""Checks that every file names the same version, and that it matches a release tag if one is given.

    python tools/check_version.py [v1.2.3]
"""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLACES = {
    "linux/homebound/__init__.py": r'^VERSION = "([^"]+)"',
    "linux/pyproject.toml": r'^version = "([^"]+)"',
    "linux/data/io.github.homebound.Homebound.metainfo.xml": r'<release version="([^"]+)"',  # newest first
    "android/app/build.gradle.kts": r'versionName = "([^"]+)"',
    "truenas/docker-compose.yml": r"image: homebound:(\S+)",
}

found = {}
for name, pattern in PLACES.items():
    m = re.search(pattern, (ROOT / name).read_text(encoding="utf-8"), re.M)
    found[name] = m.group(1) if m else "missing"
if len(sys.argv) > 1:
    found["tag " + sys.argv[1]] = sys.argv[1].removeprefix("v")
if len(set(found.values())) != 1:
    sys.exit("Versions differ:\n" + "\n".join(f"  {v:10} {k}" for k, v in found.items()))
print(next(iter(found.values())))
