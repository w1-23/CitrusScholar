"""Chat API: the only question-answering surface of the product.

Flow for one question: authenticate -> quota/rate check -> persist the user
message -> stream from the Pi runtime -> persist the answer + citations ->
record usage. There is no file, library or artifact endpoint here.
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
from collections.abc import AsyncIterator
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from ..deps import current_user, state_of
from ..errors import ApiError
from ..security import new_id
from ..services.conversations import Conversation, Message, public_process
from ..services.provider_chat import stream_text, validate as validate_provider
from ..services.research_diagnostics import record_tool_completion, research_setup
from ..services.response_preferences import append_guidance, preference_guidance, read_preferences, resolve_thinking_level
from ..services.retention import remove_conversation_files
from ..services.users import User
from ..state import AppState
from .internal import resolve_official_model

router = APIRouter(prefix="/api/chat", tags=["chat"])


def _configured_research_tools(state: AppState) -> list[str]:
    tools = []
    if state.retrieval.configured:
        tools.extend(("knowledge_search", "source_read"))
    if state.settings.academic_enabled:
        tools.append("academic_search")
    if state.settings.public_web_token and 1 <= state.settings.public_web_port <= 65535:
        tools.extend(("web_search", "web_browse"))
    return tools


class AskBody(BaseModel):
    text: str = Field(default="", max_length=4000)
    conversation_id: str = ""
    image_id: str = ""
    provider: str = Field(default="", max_length=48)
    provider_model: str = Field(default="", max_length=200)
    thinking_level: str | None = Field(default=None, max_length=16)
    model_tier: str | None = Field(default=None, max_length=80, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
    web_enabled: bool = Field(default=True, strict=True)
    clarification_enabled: bool = Field(default=False, strict=True)
    resume: bool = False
    attach_only: bool = Field(default=False, strict=True)
    use_response_preferences: bool = Field(default=False, strict=True)
    submission_id: str = Field(default="", max_length=128, pattern=r"^[A-Za-z0-9_-]*$")


def _sse(event: str, payload: dict) -> bytes:
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n".encode()


@router.post("/ask")
async def ask(body: AskBody, request: Request, user: User = Depends(current_user),
              x_provider_key: str = Header(default="")) -> StreamingResponse:
    state = state_of(request)
    settings = state.settings
    text = body.text.strip()
    if body.attach_only and not body.resume:
        raise ApiError("invalid_resume", "仅能重连原提交", 400)
    if body.resume and (not body.submission_id or body.provider or body.provider_model or text or body.image_id
                        or body.thinking_level is not None or body.model_tier is not None
                        or body.use_response_preferences or "web_enabled" in body.model_fields_set):
        raise ApiError("invalid_resume", "续答只接受原提交编号", 400)
    if body.provider and (body.thinking_level is not None or body.model_tier is not None):
        raise ApiError("invalid_provider_options", "自带模型不接受官方模型参数", 400)
    if not body.resume and not text and not body.image_id:
        raise ApiError("empty_question", "请输入问题或上传图片", 400)
    if len(text) > settings.max_question_chars:
        raise ApiError("question_too_long", f"问题不能超过 {settings.max_question_chars} 字", 400)

    provider_url = validate_provider(body.provider, body.provider_model, x_provider_key) if body.provider else None
    if provider_url and body.image_id:
        raise ApiError("provider_images_unsupported", "自带模型暂仅支持文本，请移除图片", 400)
    original = state.conversations.submission_conversation(user, body.submission_id) if not provider_url and body.submission_id else None
    if body.resume and (not original or (body.conversation_id and body.conversation_id != original.id)):
        raise ApiError("submission_not_found", "未找到可续答的提交", 404)
    if body.resume and body.submission_id:
        active_job = state.turns.get(user.id, body.submission_id)
        if active_job is not None:
            # The official turn is detached from the browser. Replay buffered
            # frames and follow live output without starting a second model call.
            return StreamingResponse(
                state.turns.follow(active_job),
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache, no-transform",
                    "X-Accel-Buffering": "no",
                    "Connection": "keep-alive",
                },
            )
    if original and body.attach_only:
        messages = await asyncio.to_thread(state.conversations.messages, original.id, 1)
        finished = bool(messages and messages[-1].role == "assistant")
        frames = [_sse("meta", {"conversation_id": original.id, "title": original.title})]
        if not finished:
            frames.append(_sse("error", {"code": "turn_not_running", "message": "本次回答已停止，可手动续答"}))
        frames.append(_sse("done", {"conversation_id": original.id, "recovered": True,
                                     "failed": not finished, "quota": state.quota.summary(user)}))
        return StreamingResponse(iter(frames), media_type="text/event-stream", headers={"Cache-Control": "no-store"})
    if original and not body.resume:
        return StreamingResponse(iter((
            _sse("meta", {"conversation_id": original.id, "title": original.title}),
            _sse("done", {"conversation_id": original.id, "recovered": True, "quota": state.quota.summary(user)}),
        )), media_type="text/event-stream", headers={"Cache-Control": "no-store"})
    preferences = read_preferences(state.db, user.id) if body.use_response_preferences else None
    if body.use_response_preferences and preferences is None:
        raise ApiError("response_preferences_required", "请先保存回答偏好", 409)
    current_input = append_guidance(text, preference_guidance(preferences)) if preferences else text
    selected_model = None
    thinking_level = None
    if not provider_url and not body.resume:
        selected_model = await resolve_official_model(request, body.model_tier)
        thinking_level = resolve_thinking_level(selected_model, body.thinking_level, preferences)
        if body.image_id and "vision" not in selected_model.get("capabilities", []):
            raise ApiError("model_images_unsupported", "当前官方模型不支持图片，请选择支持图片的模型", 400)
    state.limiter.ask(user.id)

    conversation = original or (state.conversations.get(user, body.conversation_id) if body.conversation_id else None)
    if conversation is not None and conversation.archive_group_id is not None:
        raise ApiError("conversation_archived", "请先恢复归档对话", 409)
    last_age = _idle_seconds(state, conversation.id) if conversation is not None and not provider_url else 0
    if body.image_id and conversation is not None:
        _guard_session_size(state, conversation.id)

    provider_messages = []
    image_bytes = None
    image_mime = ""
    submission_id = body.submission_id or new_id("submission_")
    if provider_url:
        conversation = conversation or state.conversations.create(user, title=text[:40])
        provider_messages = [
            {"role": msg.role, "content": msg.content}
            for msg in state.conversations.messages(conversation.id, limit=24)
            if msg.role in {"user", "assistant"}
        ]
        provider_messages.append({"role": "user", "content": current_input})
        state.conversations.add_message(conversation, role="user", content=text)
    elif not body.resume:
        read_image = None
        if body.image_id:
            def read_image(connection):
                return state.uploads.take(connection, user.id, body.image_id)
        conversation, image = state.conversations.accept_official(
            user, conversation, text, submission_id, read_image,
        )
        if image is not None:
            image_bytes, image_mime = image
    state.audit.record(
        "chat.resume" if body.resume else "chat.ask",
        user_id=user.id,
        target=conversation.id,
        detail={"chars": len(text), "image": bool(image_bytes)},
    )

    images: list[dict] = []
    if image_bytes:
        images.append({"mime": image_mime, "data": base64.b64encode(image_bytes).decode("ascii")})

    async def stream() -> AsyncIterator[bytes]:
        model_id = body.provider_model if provider_url else (selected_model or {}).get("model_id", settings.model_tier)
        yield _sse(
            "meta",
            {
                "conversation_id": conversation.id,
                "title": conversation.title,
                "model": model_id,
                "retention_days": settings.conversation_retention_days,
            },
        )
        answer_parts: list[str] = []
        provisional = False
        citations: dict[int, dict] = {}
        usage: dict = {}
        research: dict = {}
        research_calls: dict = {}
        process: dict | None = None
        deepseek_text = ""
        failed = False
        pending_model_error = False
        runtime_finished = False
        started = time.time()

        snapshot = state.queue.snapshot()
        if snapshot["active"] >= snapshot["limit"] or snapshot["waiting"] > 0:
            yield _sse(
                "queue",
                {
                    "position": state.queue.position(),
                    "limit": snapshot["limit"],
                    "capacity": snapshot["capacity"],
                },
            )
        try:
            await state.queue.acquire()
        except ApiError as exc:
            state.audit.record(
                "chat.busy", user_id=user.id, target=conversation.id, detail={"code": exc.code}
            )
            yield _sse("error", {"code": exc.code, "message": exc.message})
            yield _sse(
                "done",
                {"conversation_id": conversation.id, "failed": True, "busy": True, "quota": state.quota.summary(user)},
            )
            return
        try:
            yield _sse("queue", {"state": "running"})
            try:
                events = stream_text(provider_url, body.provider_model, x_provider_key, provider_messages) if provider_url else state.runtime.ask(
                    conversation.id,
                    user_id=user.id,
                    text="" if body.resume else current_input,
                    submission_id=submission_id,
                    resume=body.resume,
                    thinking_level=thinking_level,
                    web_enabled=body.web_enabled,
                    model_tier=selected_model["model_id"] if selected_model else None,
                    research_tools=_configured_research_tools(state),
                    clarification_enabled=body.clarification_enabled,
                    images=images,
                    context_idle=last_age > settings.context_idle_minutes * 60,
                )
                async for event, payload in events:
                    if event == "citations":
                        for item in payload.get("citations") or []:
                            number = item.get("n")
                            if isinstance(number, int) and number > 0:
                                citations[number] = item
                        yield _sse("citations", {"citations": list(citations.values())})
                    elif event == "process":
                        snapshot = public_process(payload)
                        if snapshot is not None:
                            encoded = _sse("process", snapshot)
                            if len(encoded) <= 2 * 1024 * 1024:
                                process = snapshot
                                yield encoded
                    elif event == "deepseek_reasoning" and provider_url and body.provider == "deepseek":
                        deepseek_text = (deepseek_text + str(payload.get("text") or ""))[:120_000]
                        process = {"blocks": [{"kind": "process", "id": "deepseek-connected", "items": [
                            {"kind": "provider_reasoning", "id": "deepseek-connected-text", "text": deepseek_text}
                        ]}], "sources": []}
                        yield _sse("process", process)
                    elif event == "heartbeat":
                        yield b": keep-alive\n\n"
                    elif event == "delta":
                        chunk = str(payload.get("text") or "")
                        if chunk:
                            if pending_model_error:
                                pending_model_error = False
                                answer_parts.clear()
                                yield _sse("reset", {"reason": "retry"})
                            provisional |= not provider_url and payload.get("draft") is True
                            answer_parts.append(chunk)
                            yield _sse("delta", {"text": chunk})
                    elif event in {"answer_replace", "answer_final"} and not provider_url:
                        text = payload.get("text")
                        if isinstance(text, str) and len(text) <= 80_000:
                            provisional = event != "answer_final"
                            if not provisional:
                                pending_model_error = False
                            if text != "".join(answer_parts):
                                answer_parts[:] = [text] if text else []
                                yield _sse("answer_replace", {"text": text})
                    elif event == "reset":
                        provisional = False
                        answer_parts.clear()
                        process = None
                        yield _sse("reset", payload)
                    elif event == "done":
                        runtime_finished = True
                        # Commit the reply and publish one terminal event from the API.
                        if payload.get("aborted") and not failed and not pending_model_error:
                            failed = True
                            yield _sse("error", {"code": "answer_interrupted", "message": "回答中断"})
                    elif event == "diagnostics" and not provider_url:
                        research = research_setup(payload)
                    elif event in {"tool", "usage", "error", "meta", "clarification", "clarification_end"}:
                        if event in {"clarification", "clarification_end"} and not body.clarification_enabled:
                            continue
                        if event == "tool" and not provider_url:
                            record_tool_completion(research_calls, payload)
                        if event == "meta" and isinstance(payload.get("model"), str):
                            model_id = payload["model"]
                        if event == "usage":
                            usage = payload
                        if event == "error":
                            if not provider_url and payload.get("code") == "model_error":
                                # Pi may retry this assistant step before settling the turn.
                                pending_model_error = True
                                continue
                            failed = True
                        yield _sse(event, payload)
                    else:
                        continue
            except ApiError as exc:
                failed = True
                yield _sse("error", {"code": exc.code, "message": exc.message})
            except Exception:  # noqa: BLE001 - never leak internals to the browser
                failed = True
                yield _sse("error", {"code": "internal_error", "message": "回答中断，请重试"})

            if pending_model_error and not failed:
                failed = True
                yield _sse("error", {"code": "model_error", "message": "模型调用失败"})
            if not provider_url and not runtime_finished and not failed:
                failed = True
                yield _sse("error", {"code": "answer_interrupted", "message": "回答中断"})
            if provisional and answer_parts and not failed:
                failed = True
                yield _sse("error", {"code": "answer_interrupted", "message": "回答中断，请重试"})
            if failed and not provider_url and answer_parts:
                answer_parts.clear()
                yield _sse("answer_replace", {"text": ""})
            answer = "".join(answer_parts).strip()
            tokens_in = int(usage.get("input") or 0)
            tokens_out = int(usage.get("output") or 0)
            assistant = None
            if answer and (not failed or provider_url):
                assistant = await asyncio.to_thread(
                    state.conversations.add_message,
                    conversation,
                    role="assistant",
                    content=answer,
                    citations=list(citations.values()),
                    process=process,
                    tokens_in=tokens_in,
                    tokens_out=tokens_out,
                )
            if tokens_in or tokens_out:
                await asyncio.to_thread(
                    state.quota.record_usage,
                    user,
                    tokens_in=tokens_in,
                    tokens_out=tokens_out,
                    model=model_id,
                    conversation_id=conversation.id,
                )
            await asyncio.to_thread(
                state.audit.record,
                "chat.answer",
                user_id=user.id,
                target=conversation.id,
                detail={
                    "failed": failed,
                    "citations": len(citations),
                    **({"research": {**research, "calls": research_calls}} if research or research_calls else {}),
                    "chars": len(answer),
                    "elapsed_ms": int((time.time() - started) * 1000),
                },
            )
            yield _sse(
                "done",
                {
                    "conversation_id": conversation.id,
                    "failed": failed,
                    "elapsed_ms": int((time.time() - started) * 1000),
                    **({"message_id": assistant.id} if assistant is not None else {}),
                    "quota": state.quota.summary(user),
                },
            )
        finally:
            state.queue.release()

    job = state.turns.start(
        owner_id=user.id,
        submission_id=submission_id,
        conversation_id=conversation.id,
        factory=stream,
    )
    return StreamingResponse(
        state.turns.follow(job),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


class ClarificationBody(BaseModel):
    conversation_id: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_-]+$")
    id: str = Field(min_length=36, max_length=36, pattern=r"^[0-9a-f-]+$")
    answer: str = Field(max_length=500)


@router.post("/clarify")
async def clarify(body: ClarificationBody, request: Request, user: User = Depends(current_user)) -> dict:
    state = state_of(request)
    state.conversations.get(user, body.conversation_id)
    await state.runtime.clarify(body.conversation_id, user.id, body.id, body.answer.strip())
    return {"ok": True}


@router.post("/stop")
async def stop(request: Request, user: User = Depends(current_user)) -> dict:
    body = await request.json()
    conversation_id = str((body or {}).get("conversation_id") or "")
    if not conversation_id:
        raise ApiError("missing_conversation", "缺少会话 id", 400)
    state = state_of(request)
    state.conversations.get(user, conversation_id)
    await state.runtime.abort(conversation_id)
    return {"ok": True}


@router.get("/conversations")
def list_conversations(request: Request, user: User = Depends(current_user)) -> dict:
    state = state_of(request)
    rows = state.conversations.list(user)
    return {"conversations": [row.public() for row in rows], "retention_days": state.settings.conversation_retention_days}


@router.get("/conversations/{conversation_id}")
def conversation_detail(conversation_id: str, request: Request, user: User = Depends(current_user)) -> dict:
    state = state_of(request)
    conversation = state.conversations.get(user, conversation_id)
    messages = state.conversations.messages(conversation.id)
    return {
        "conversation": conversation.public(),
        "messages": [_message_public(message) for message in messages],
    }


ConversationId = Annotated[str, Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_-]+$")]


class RenameConversationBody(BaseModel):
    title: str = Field(min_length=1, max_length=60)


class ConversationSelectionBody(BaseModel):
    conversation_ids: list[ConversationId] = Field(min_length=1, max_length=100)


class ArchiveConversationBody(ConversationSelectionBody):
    name: str | None = Field(default=None, min_length=1, max_length=60)
    group_id: str | None = Field(default=None, min_length=1, max_length=80)


class FeedbackBody(BaseModel):
    vote: Literal["up", "down"] | None
    categories: list[str] = Field(default_factory=list, max_length=7)
    detail: str = Field(default="", max_length=1000)


_FEEDBACK_CATEGORIES = {
    "up": frozenset({"accurate", "clear", "useful_citations", "other"}),
    "down": frozenset({"incorrect", "incomplete", "instructions", "irrelevant_citations", "pdf_incomplete", "slow", "other"}),
}


def _require_idle(state: AppState, user: User, ids: list[str] | None = None) -> None:
    active = state.turns.active_conversations(user.id)
    if active and (ids is None or active.intersection(ids)):
        raise ApiError("conversation_busy", "请等待所选对话生成结束", 409)


@router.patch("/conversations/{conversation_id}")
async def rename_conversation(conversation_id: str, body: RenameConversationBody, request: Request,
                              user: User = Depends(current_user)) -> dict:
    row = state_of(request).conversations.rename(user, conversation_id, body.title)
    return {"conversation": row.public()}


@router.post("/conversations/archive")
async def archive_conversations(body: ArchiveConversationBody, request: Request,
                                user: User = Depends(current_user)) -> dict:
    state = state_of(request)
    _require_idle(state, user, body.conversation_ids)
    return {"group": state.conversations.archive(user, body.name, body.conversation_ids, body.group_id)}


@router.post("/conversations/restore")
async def restore_conversations(body: ConversationSelectionBody, request: Request,
                                user: User = Depends(current_user)) -> dict:
    state = state_of(request)
    _require_idle(state, user, body.conversation_ids)
    return {"ok": True, "conversation_ids": state.conversations.restore(user, body.conversation_ids)}


@router.put("/conversations/{conversation_id}/messages/{message_id}/feedback")
def message_feedback(conversation_id: str, message_id: str, body: FeedbackBody, request: Request,
                     user: User = Depends(current_user)) -> dict:
    allowed = _FEEDBACK_CATEGORIES.get(body.vote, frozenset())
    if not set(body.categories) <= allowed or (body.vote is None and body.detail.strip()):
        raise ApiError("invalid_feedback", "反馈类型或说明与评价不符", 400)
    categories = list(dict.fromkeys(body.categories))
    detail = body.detail.strip()
    vote = state_of(request).conversations.set_feedback(user, conversation_id, message_id, body.vote, categories, detail)
    return {"feedback": vote, "feedback_categories": categories, "feedback_detail": detail}


@router.delete("/conversations/{conversation_id}")
async def delete_conversation(conversation_id: str, request: Request, user: User = Depends(current_user)) -> dict:
    state = state_of(request)
    _require_idle(state, user, [conversation_id])
    state.conversations.delete(user, conversation_id)
    await state.runtime.delete(conversation_id)
    remove_conversation_files(state.settings, conversation_id)
    state.audit.record("chat.delete", user_id=user.id, target=conversation_id)
    return {"ok": True}


@router.delete("/conversations")
async def delete_all_conversations(request: Request, user: User = Depends(current_user)) -> dict:
    state = state_of(request)
    _require_idle(state, user)
    ids = state.conversations.delete_all_ids(user)
    count = len(ids)
    for conversation_id in ids:
        await state.runtime.delete(conversation_id)
        remove_conversation_files(state.settings, conversation_id)
    state.audit.record("chat.delete_all", user_id=user.id, detail={"count": count})
    return {"ok": True, "deleted": count}


def _message_public(message: Message) -> dict:
    return message.public()


def _idle_seconds(state: AppState, conversation_id: str) -> int:
    row = state.db.fetch_one(
        "SELECT created_at FROM messages WHERE conversation_id = ? ORDER BY created_at DESC LIMIT 1",
        (conversation_id,),
    )
    return int(time.time()) - int(row["created_at"]) if row else 0


def _guard_session_size(state: AppState, conversation_id: str) -> None:
    root = state.settings.runtime_dir / "sessions" / conversation_id
    if not root.exists():
        return
    total = 0
    for path in root.rglob("*"):
        if path.is_file():
            try:
                total += path.stat().st_size
            except OSError:
                continue
    if total > state.settings.session_max_mb * 1024 * 1024:
        raise ApiError(
            "session_full",
            "本对话包含的图片较多，请新建对话后继续提问",
            413,
            {"limit_mb": state.settings.session_max_mb},
        )
