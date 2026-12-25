"""Desktop release channel."""
from __future__ import annotations

import json
from pathlib import Path

from fastapi import APIRouter, Request

from ..deps import state_of

router = APIRouter(prefix="/release/v1", tags=["release"])


@router.get("/latest")
def latest(request: Request, platform: str = "linux", channel: str = "stable") -> dict:
    state = state_of(request)
    manifest = Path(state.settings.release_dir) / f"{platform}-{channel}.json"
    if manifest.is_file():
        data = json.loads(manifest.read_text(encoding="utf-8"))
        return {"available": True, **data}
    rows = state.db.query(
        "SELECT * FROM releases WHERE platform=? AND channel=? ORDER BY published_at DESC LIMIT 1",
        (platform, channel),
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
