"""7-day retention: database rows, Pi sessions and temporary uploads.

Every conversation carries its own deadline (``purge_after``). This module is
the single place that enforces it, so the API and the timer can never disagree.
"""

from __future__ import annotations

import shutil
from pathlib import Path

from ..config import Settings
from ..db import Database, now
from ..services.uploads import UploadService


def _remove_tree(path: Path) -> None:
    try:
        if path.is_symlink() or path.is_file():
            path.unlink(missing_ok=True)
        elif path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
    except OSError:
        pass


def purge_expired(database: Database, settings: Settings, uploads: UploadService | None = None) -> dict:
    """Delete everything past its deadline. Safe to call as often as you like."""
    stamp = now()
    sessions_root = settings.runtime_dir / "sessions"
    with database.connect() as connection:
        rows = connection.execute("SELECT id FROM conversations WHERE purge_after <= ?", (stamp,)).fetchall()
        conversation_ids = [row["id"] for row in rows]
        if conversation_ids:
            placeholders = ",".join("?" for _ in conversation_ids)
            connection.execute(
                f"DELETE FROM conversations WHERE id IN ({placeholders})", tuple(conversation_ids)
            )
        upload_rows = connection.execute(
            "SELECT id, path FROM uploads WHERE expires_at <= ? OR consumed_at IS NOT NULL", (stamp,)
        ).fetchall()
        upload_paths = [row["path"] for row in upload_rows]
        connection.execute("DELETE FROM uploads WHERE expires_at <= ? OR consumed_at IS NOT NULL", (stamp,))
        codes = connection.execute("DELETE FROM email_codes WHERE expires_at <= ?", (stamp,)).rowcount
        audit = connection.execute(
            "DELETE FROM audit_log WHERE created_at <= ?", (stamp - settings.audit_retention_days * 86400,)
        ).rowcount
        usage = connection.execute(
            "DELETE FROM usage_events WHERE created_at <= ?",
            (stamp - max(settings.conversation_retention_days, 30) * 86400,),
        ).rowcount
    for conversation_id in conversation_ids:
        _remove_tree(sessions_root / conversation_id)
    for path in upload_paths:
        _remove_tree(Path(path))
    return {
        "conversations": len(conversation_ids),
        "uploads": len(upload_paths),
        "codes": codes,
        "audit": audit,
        "usage": usage,
    }


def remove_conversation_files(settings: Settings, conversation_id: str) -> None:
    _remove_tree(settings.runtime_dir / "sessions" / conversation_id)
