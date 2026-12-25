"""Publish a desktop build to the release channel the app checks."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))

from app.config import load_settings  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("artifact", help="AppImage / installer path")
    parser.add_argument("--version", required=True)
    parser.add_argument("--platform", default="linux")
    parser.add_argument("--channel", default="stable")
    parser.add_argument("--url-base", default="")
    parser.add_argument("--notes", default="")
    args = parser.parse_args()

    settings = load_settings()
    artifact = Path(args.artifact).resolve(strict=True)
    target_dir = settings.release_dir / args.channel / args.platform
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / artifact.name
    if artifact != target:
        shutil.copy2(artifact, target)
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    manifest = {
        "version": args.version,
        "platform": args.platform,
        "channel": args.channel,
        "file": target.name,
        "url": (args.url_base.rstrip("/") + "/" + target.name) if args.url_base else target.as_uri(),
        "sha256": digest,
        "bytes": target.stat().st_size,
        "notes": args.notes,
        "published_at": int(time.time()),
    }
    out = settings.release_dir / f"{args.platform}-{args.channel}.json"
    out.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(out, 0o644)
    print(json.dumps(manifest, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
