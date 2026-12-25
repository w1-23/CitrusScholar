"""Desktop release channel."""
from __future__ import annotations

import json
from pathlib import Path
import re

from fastapi import APIRouter, Request

from ..deps import state_of

router = APIRouter(prefix="/release/v1", tags=["release"])
PLATFORMS = {
    "win32": ("win32", "windows"), "windows": ("windows", "win32"),
    "darwin": ("darwin", "macos"), "macos": ("macos", "darwin"),
    "linux": ("linux",),
}


def read_manifest(root: Path, label: str, channel: str) -> dict | None:
    manifest = root / f"{label}-{channel}.json"
    try:
        if manifest.stat().st_size > 64 * 1024:
            return None
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or not all(isinstance(data.get(key), str) and data[key] for key in ("version", "url", "sha256")):
        return None
    if not re.fullmatch(r"[a-fA-F0-9]{64}", data["sha256"]):
        return None
    return data


@router.get("/latest")
def latest(request: Request, platform: str = "linux", channel: str = "stable") -> dict:
    state = state_of(request)
    labels = PLATFORMS.get(platform)
    if labels is None or channel not in {"stable", "beta"}:
        return {"available": False, "reason": "unsupported_release_channel"}
    for label in labels:
        data = read_manifest(Path(state.settings.release_dir), label, channel)
        if data is not None:
            return {**data, "available": True}
    other = labels[-1]
    rows = state.db.query(
        "SELECT * FROM releases WHERE platform IN (?, ?) AND channel=? ORDER BY published_at DESC LIMIT 1",
        (platform, other, channel),
    )
    if not rows:
        return {"available": False, "reason": "no_release"}
    row = rows[0]
    return {
        "available": True,
        "version": row["version"],
        "platform": row["platform"],
        "url": row["url"],
        "sha256": row["sha256"],
        "notes": row["notes"],
        "published_at": row["published_at"],
    }
