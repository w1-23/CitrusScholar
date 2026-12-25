"""Conversations and messages with hard 7-day retention.

"Temporary" has two meanings in this product and both are implemented here:

* the transcript lives in the database for ``retention_days`` days (7 by
  default) after the last message, then it is deleted permanently;
* the *model context* only ever contains messages from the last
  ``context_idle_minutes`` (2 hours by default), so an idle conversation
  starts a fresh context while the visible transcript stays available.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone

from ..config import Settings
from ..db import Database, now
from ..errors import ApiError, not_found
from ..security import new_id
from .daily_allowance import claim_submission
from .users import User


@dataclass(frozen=True, slots=True)
class Conversation:
    id: str
    user_id: str
    title: str
    created_at: int
    updated_at: int
    purge_after: int
    message_count: int
    archive_group_id: str | None = None
    archive_group_name: str | None = None

    def public(self) -> dict:
        return {
            "id": self.id,
            "title": self.title,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "purge_after": self.purge_after,
            "message_count": self.message_count,
            "archive_group_id": self.archive_group_id,
            "archive_group_name": self.archive_group_name,
        }


@dataclass(slots=True)
class Citation:
    n: int
    source_id: str
    chunk_id: str
    title: str
    section: str
    doi: str
    year: int | None
    score: float
    text: str

    def public(self) -> dict:
        return {
            "n": self.n,
            "source_id": self.source_id,
            "chunk_id": self.chunk_id,
            "title": self.title,
            "section": self.section,
            "doi": self.doi,
            "year": self.year,
            "score": round(self.score, 4),
            "text": self.text,
        }


def public_process(snapshot: dict | None) -> dict | None:
    if not isinstance(snapshot, dict):
        return None
    blocks, sources = snapshot.get("blocks"), snapshot.get("sources")
    if not isinstance(blocks, list) or not isinstance(sources, list):
        return None
    projected = []
    for block in blocks:
        if not isinstance(block, dict) or block.get("kind") not in {"answer", "process"}:
            continue
        allowed = ("kind", "id", "at", "seq", "text") if block["kind"] == "answer" else ("kind", "id", "at", "seq", "items")
        public_block = {key: block[key] for key in allowed if key in block}
        if block["kind"] == "process":
            items = block.get("items")
            public_block["items"] = [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []
        projected.append(public_block)
    return {"blocks": projected, "sources": sources}


@dataclass(slots=True)
class Message:
    id: str
    conversation_id: str
    role: str
    content: str
    citations: list[dict] = field(default_factory=list)
    has_image: bool = False
    created_at: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    process: dict | None = None
    feedback: str | None = None
    feedback_categories: list[str] = field(default_factory=list)
    feedback_detail: str = ""

    def public(self) -> dict:
        return {
            "id": self.id,
            "role": self.role,
            "content": self.content,
            "citations": self.citations,
            **({"process": public_process(self.process)} if self.process is not None else {}),
            "has_image": self.has_image,
            "feedback": self.feedback,
            "feedback_categories": self.feedback_categories,
            "feedback_detail": self.feedback_detail,
            "created_at": self.created_at,
        }


_WITH_ARCHIVE = (
    "SELECT c.*, g.id AS archive_group_id, g.name AS archive_group_name FROM conversations c"
    " LEFT JOIN conversation_archive_members m ON m.conversation_id = c.id"
    " LEFT JOIN conversation_archive_groups g ON g.id = m.group_id AND g.user_id = c.user_id"
)


class ConversationService:
    def __init__(self, database: Database, settings: Settings):
        self.db = database
        self.settings = settings

    # ------------------------------------------------------------------ read
    def get(self, user: User, conversation_id: str) -> Conversation:
        row = self.db.fetch_one(
            _WITH_ARCHIVE + " WHERE c.id = ? AND c.user_id = ? AND c.purge_after > ?", (conversation_id, user.id, now())
        )
        if row is None:
            raise not_found("对话不存在或已过期")
        return self._conversation(row)

    @staticmethod
    def _conversation(row) -> Conversation:
        return Conversation(
            id=row["id"],
            user_id=row["user_id"],
            title=row["title"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            purge_after=row["purge_after"],
            message_count=row["message_count"],
            archive_group_id=row["archive_group_id"] if "archive_group_id" in row.keys() else None,
            archive_group_name=row["archive_group_name"] if "archive_group_name" in row.keys() else None,
        )

    def list(self, user: User, limit: int = 40) -> list[Conversation]:
        owned = _WITH_ARCHIVE + " WHERE c.user_id = ? AND c.purge_after > ?"
        stamp = now()
        with self.db.connect() as db:
            db.execute("BEGIN")
            recent = db.execute(owned + " AND g.id IS NULL ORDER BY c.updated_at DESC, c.rowid DESC LIMIT ?",
                                (user.id, stamp, limit)).fetchall()
            archived = db.execute(owned + " AND g.id IS NOT NULL ORDER BY c.updated_at DESC, c.rowid DESC",
                                  (user.id, stamp)).fetchall()
        return [self._conversation(row) for row in (*recent, *archived)]

    def messages(self, conversation_id: str, limit: int = 200) -> list[Message]:
        rows = self.db.fetch_all(
            "SELECT m.*, f.vote AS feedback, f.categories_json, f.detail FROM messages m"
            " JOIN conversations c ON c.id = m.conversation_id"
            " LEFT JOIN assistant_message_feedback f ON f.message_id = m.id AND f.user_id = c.user_id AND f.conversation_id = c.id"
            " WHERE m.conversation_id = ? ORDER BY m.created_at ASC, m.rowid ASC LIMIT ?",
            (conversation_id, limit),
        )
        return [
            Message(
                id=row["id"],
                conversation_id=row["conversation_id"],
                role=row["role"],
                content=row["content"],
                citations=json.loads(row["citations_json"] or "[]"),
                process=json.loads(row["process_json"]) if row["process_json"] else None,
                has_image=bool(row["has_image"]),
                created_at=row["created_at"],
                tokens_in=row["tokens_in"],
                tokens_out=row["tokens_out"],
                feedback=row["feedback"],
                feedback_categories=json.loads(row["categories_json"] or "[]"),
                feedback_detail=row["detail"] or "",
            )
            for row in rows
        ]

    def context(self, conversation_id: str, limit_turns: int = 6) -> list[dict]:
        """Model context: recent turns inside the idle window only."""
        cutoff = now() - self.settings.context_idle_minutes * 60
        rows = self.db.fetch_all(
            "SELECT role, content, created_at FROM messages"
            " WHERE conversation_id = ? AND created_at >= ? AND role IN ('user','assistant')"
            " ORDER BY created_at DESC LIMIT ?",
            (conversation_id, cutoff, limit_turns * 2),
        )
        rows = list(reversed(rows))
        return [{"role": row["role"], "content": row["content"][:4000]} for row in rows]

    # ----------------------------------------------------------------- write
    def create(self, user: User, title: str = "") -> Conversation:
        with self.db.connect() as connection:
            return self._create(connection, user, title, now())

    def _create(self, connection, user: User, title: str, stamp: int) -> Conversation:
        conversation = Conversation(new_id("conv_"), user.id, title.strip()[:60] or "新的对话", stamp, stamp,
                                    stamp + self.settings.conversation_retention_days * 86400, 0)
        connection.execute(
            "INSERT INTO conversations (id, user_id, title, created_at, updated_at, purge_after) VALUES (?, ?, ?, ?, ?, ?)",
            (conversation.id, user.id, conversation.title, stamp, stamp, conversation.purge_after),
        )
        return conversation

    def submission_conversation(self, user: User, submission_id: str) -> Conversation | None:
        row = self.db.fetch_one(
            _WITH_ARCHIVE + " JOIN official_submission_conversations s"
            " ON c.id=s.conversation_id AND c.user_id=s.account_id"
            " WHERE s.account_id=? AND s.submission_id=? AND c.purge_after>?",
            (user.id, submission_id, now()),
        )
        return self._conversation(row) if row else None

    def add_message(
        self,
        conversation: Conversation,
        *,
        role: str,
        content: str,
        citations: list[dict] | None = None,
        has_image: bool = False,
        tokens_in: int = 0,
        tokens_out: int = 0,
        official_submission_id: str | None = None,
        process: dict | None = None,
    ) -> Message:
        stamp = now()
        with self.db.connect() as connection:
            if official_submission_id is not None:
                connection.execute("BEGIN IMMEDIATE")
                self._reserve(connection, conversation.user_id, official_submission_id, stamp)
                self._bind_submission(connection, conversation, official_submission_id)
            return self._insert_message(
                connection, conversation, stamp, role, content, citations, has_image, tokens_in, tokens_out,
                process=process,
            )

    @staticmethod
    def _reserve(connection, user_id, submission_id, stamp):
        result = claim_submission(connection, user_id, submission_id, datetime.fromtimestamp(stamp, timezone.utc))
        if result.state == "duplicate":
            raise ApiError("duplicate_submission", "这条消息已提交，请查看会话中的回复", 409)
        if result.state == "exhausted":
            raise ApiError("quota_exceeded", "今日免费输入已用完", 429)

    @staticmethod
    def _bind_submission(connection, conversation, submission_id):
        connection.execute("INSERT INTO official_submission_conversations VALUES (?, ?, ?)",
                           (conversation.user_id, submission_id, conversation.id))

    def accept_official(self, user, conversation, text, submission_id, read_image=None):
        stamp = now()
        with self.db.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._reserve(connection, user.id, submission_id, stamp)
            if conversation is None:
                conversation = self._create(connection, user, text[:40] or "图片提问", stamp)
            image = read_image(connection) if read_image else None
            self._bind_submission(connection, conversation, submission_id)
            self._insert_message(connection, conversation, stamp, "user", text or "（图片提问）", None, image is not None, 0, 0)
        return conversation, image

    def _insert_message(self, connection, conversation, stamp, role, content, citations,
                        has_image, tokens_in, tokens_out, *, process=None):
        if role == "user" and connection.execute(
            "SELECT 1 FROM conversation_archive_members WHERE conversation_id = ?", (conversation.id,)
        ).fetchone():
            raise ApiError("conversation_archived", "请先恢复归档对话", 409)
        message_id = new_id("msg_")
        connection.execute(
            "INSERT INTO messages (id, conversation_id, role, content, citations_json, has_image,"
            " tokens_in, tokens_out, created_at, process_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                message_id,
                conversation.id,
                role,
                content,
                json.dumps(citations or [], ensure_ascii=False),
                1 if has_image else 0,
                tokens_in,
                tokens_out,
                stamp,
                json.dumps(process, ensure_ascii=False) if process is not None else None,
            ),
        )
        connection.execute(
            "UPDATE conversations SET updated_at = ?, purge_after = ?, message_count = message_count + 1"
            " WHERE id = ?",
            (
                stamp,
                stamp + self.settings.conversation_retention_days * 86400,
                conversation.id,
            ),
        )
        if role == "user" and not conversation.title.strip():
            connection.execute(
                "UPDATE conversations SET title = ? WHERE id = ?",
                (content.strip()[:40] or "新的对话", conversation.id),
            )
        return Message(
            id=message_id,
            conversation_id=conversation.id,
            role=role,
            content=content,
            citations=citations or [],
            process=process,
            has_image=has_image,
            created_at=stamp,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
        )

    def rename(self, user: User, conversation_id: str, title: str) -> Conversation:
        title = title.strip()
        if not title or len(title) > 60:
            raise ApiError("invalid_conversation_title", "名称须为 1 至 60 个字符", 400)
        with self.db.connect() as db:
            change = db.execute(
                "UPDATE conversations SET title = ? WHERE id = ? AND user_id = ? AND purge_after > ?",
                (title, conversation_id, user.id, now()),
            )
            if change.rowcount != 1:
                raise not_found("对话不存在或已过期")
        return self.get(user, conversation_id)

    @staticmethod
    def _owned_conversations(connection, user: User, ids: list[str]) -> list[str]:
        ids = list(dict.fromkeys(ids))
        slots = ",".join("?" for _ in ids)
        rows = connection.execute(
            f"SELECT id FROM conversations WHERE user_id = ? AND purge_after > ? AND id IN ({slots})",
            (user.id, now(), *ids),
        ).fetchall()
        if len(rows) != len(ids):
            raise not_found("对话不存在或已过期")
        return ids

    def archive(self, user: User, name: str | None, conversation_ids: list[str], group_id: str | None = None) -> dict:
        if (name is None) == (group_id is None):
            raise ApiError("invalid_archive_target", "请选择现有归档组或输入新组名", 400)
        if name is not None:
            name = name.strip()
            if not name or len(name) > 60:
                raise ApiError("invalid_archive_name", "名称须为 1 至 60 个字符", 400)
        with self.db.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            ids = self._owned_conversations(db, user, conversation_ids)
            if group_id is not None:
                found = db.execute("SELECT name FROM conversation_archive_groups WHERE id = ? AND user_id = ?",
                                   (group_id, user.id)).fetchone()
                if found is None:
                    raise not_found("归档组不存在")
                name = found["name"]
            else:
                slots = ",".join("?" for _ in ids)
                existing = db.execute(
                    "SELECT g.id, COUNT(*) AS matches FROM conversation_archive_groups g"
                    " JOIN conversation_archive_members m ON m.group_id = g.id"
                    f" WHERE g.user_id = ? AND g.name = ? AND m.conversation_id IN ({slots}) GROUP BY g.id",
                    (user.id, name, *ids),
                ).fetchone()
                if existing is not None and existing["matches"] == len(ids):
                    group_id = existing["id"]
                else:
                    group_id = new_id("archive_")
                    db.execute("INSERT INTO conversation_archive_groups VALUES (?, ?, ?, ?)", (group_id, user.id, name, now()))
            db.executemany(
                "INSERT INTO conversation_archive_members VALUES (?, ?) ON CONFLICT (conversation_id) DO UPDATE"
                " SET group_id = excluded.group_id WHERE group_id != excluded.group_id",
                ((id_, group_id) for id_ in ids),
            )
        return {"id": group_id, "name": name, "conversation_ids": ids}

    def restore(self, user: User, conversation_ids: list[str]) -> list[str]:
        with self.db.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            ids = self._owned_conversations(db, user, conversation_ids)
            db.executemany("DELETE FROM conversation_archive_members WHERE conversation_id = ?", ((id_,) for id_ in ids))
        return ids

    def set_feedback(self, user: User, conversation_id: str, message_id: str, vote: str | None,
                     categories: list[str] | None = None, detail: str | None = None) -> str | None:
        categories_json = json.dumps(categories) if categories is not None else None
        with self.db.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT 1 FROM messages m JOIN conversations c ON c.id = m.conversation_id"
                " WHERE c.user_id = ? AND c.id = ? AND c.purge_after > ? AND m.id = ? AND m.role = 'assistant'",
                (user.id, conversation_id, now(), message_id),
            ).fetchone()
            if row is None:
                raise not_found("回答不存在或已过期")
            if vote is None:
                db.execute("DELETE FROM assistant_message_feedback WHERE user_id = ? AND message_id = ?", (user.id, message_id))
            else:
                db.execute(
                    "INSERT INTO assistant_message_feedback"
                    " (user_id, message_id, conversation_id, vote, updated_at, categories_json, detail)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (message_id, user_id) DO UPDATE"
                    " SET vote = excluded.vote, updated_at = excluded.updated_at,"
                    " categories_json = excluded.categories_json, detail = excluded.detail"
                    " WHERE vote != excluded.vote OR categories_json != excluded.categories_json OR detail != excluded.detail",
                    (user.id, message_id, conversation_id, vote, now(), categories_json or "[]", detail or ""),
                )
        return vote

    def delete(self, user: User, conversation_id: str) -> None:
        self.get(user, conversation_id)
        self.db.execute("DELETE FROM conversations WHERE id = ? AND user_id = ?", (conversation_id, user.id))

    def delete_all(self, user: User) -> int:
        return len(self.delete_all_ids(user))

    def delete_all_ids(self, user: User) -> list[str]:
        with self.db.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            ids = [row["id"] for row in db.execute("SELECT id FROM conversations WHERE user_id = ?", (user.id,))]
            db.execute("DELETE FROM conversations WHERE user_id = ?", (user.id,))
        return ids


__all__ = ["Citation", "Conversation", "ConversationService", "Message"]
