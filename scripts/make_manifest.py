"""Write latest.json for a built installer.

    python scripts/make_manifest.py dist-installer/FirmwareUploader-Setup-1.2.0.exe \
        --version 1.2.0 --notes "Faster flashing" --out latest.json

The installer URL is stored relative to latest.json, so both files just need to
sit in the same folder (locally, or in the same S3 prefix behind CloudFront).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import date
from pathlib import Path

PLATFORM = "windows-x64"
NAME_RE = re.compile(r"^FirmwareUploader-Setup-[0-9][0-9A-Za-z.\-]*\.exe$")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("installer", type=Path)
    parser.add_argument("--version", required=True)
    parser.add_argument("--notes", default="")
    parser.add_argument("--mandatory", action="store_true")
    parser.add_argument("--out", type=Path, default=Path("latest.json"))
    args = parser.parse_args()

    if not args.installer.is_file():
        sys.exit(f"Installer not found: {args.installer}")
    if not NAME_RE.match(args.installer.name):
        sys.exit(f"Installer must be named FirmwareUploader-Setup-<version>.exe, got {args.installer.name}")
    if not re.fullmatch(r"\d+(\.\d+)*", args.version):
        sys.exit("--version must be dot-separated numbers, e.g. 1.2.0")

    digest = hashlib.sha256()
    with open(args.installer, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)

    manifest = {
        "version": args.version,
        "released": date.today().isoformat(),
        "notes": args.notes,
        "mandatory": args.mandatory,
        "platforms": {PLATFORM: {
            "url": args.installer.name,
            "sha256": digest.hexdigest(),
            "size": args.installer.stat().st_size,
        }},
    }
    args.out.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {args.out} for {args.installer.name} ({manifest['platforms'][PLATFORM]['size']} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
