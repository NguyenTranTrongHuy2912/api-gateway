import asyncio
import time
from typing import Literal, Optional

import grpc
from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

import chat_pb2
from ai_service import (
    generate_ai_reply,
    rewrite_message_text,
    summarize_conversation,
    translate_message_text,
)
from auth import get_current_user
from core.config import GRPC_TIMEOUT, log, normalize_vn, to_http_error
from vector_db import vector_db

router = APIRouter(prefix="/api/v1/ai", tags=["ai"])


class AiChatHistoryItem(BaseModel):
    role: str = "user"
    content: str = Field(min_length=1, max_length=16000)


class AiChatBody(BaseModel):
    prompt: str = Field(min_length=1, max_length=4000)
    history: Optional[list[AiChatHistoryItem]] = None


class AiSummarizeBody(BaseModel):
    room_id: str
    limit: int = 30


class AiRewriteBody(BaseModel):
    text: str = Field(min_length=1, max_length=2000)
    tone: Literal["formal", "friendly", "short", "english"] = "formal"


class AiTranslateBody(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    target_lang: str = Field(default="vi", max_length=10)


class SemanticSearchBody(BaseModel):
    query: str = Field(min_length=1, max_length=500)
    room_id: str
    top_k: int = 5


class RagChatBody(BaseModel):
    question: str = Field(min_length=1, max_length=1000)
    room_id: str


@router.post("/chat")
async def ai_chat(
    payload: AiChatBody,
    request: Request,
    user_id: str = Depends(get_current_user),
):
    p_norm = normalize_vn(payload.prompt)

    is_asking_about_db = (
        ("tin nhan" in p_norm and any(k in p_norm for k in ["moi nhat", "gan day", "vua nhan", "tim", "tra cuu"]))
        or ("cuoc tro chuyen" in p_norm and any(k in p_norm for k in ["moi nhat", "gan day", "vua nhan"]))
        or ("vector database" in p_norm or "tim kiem tin nhan" in p_norm)
    )

    if is_asking_about_db:
        try:
            rooms_resp = await request.app.state.stub.ListRooms(
                chat_pb2.ListRoomsRequest(user_id=user_id),
                timeout=GRPC_TIMEOUT,
            )
            rooms = list(rooms_resp.rooms)

            if not rooms:
                reply = "Bạn hiện chưa có cuộc trò chuyện nào trong cơ sở dữ liệu."
            else:
                rooms.sort(key=lambda r: getattr(r, "last_message_timestamp", 0), reverse=True)
                latest_room = rooms[0]

                if any(k in p_norm for k in ["moi nhat", "gan day", "vua nhan"]):
                    last_msg_text = getattr(latest_room, "last_message_content", "") or "Chưa có nội dung văn bản"
                    last_ts = getattr(latest_room, "last_message_timestamp", 0)
                    last_time_str = (
                        time.strftime("%H:%M - %d/%m/%Y", time.localtime(last_ts / 1000))
                        if last_ts
                        else "Gần đây"
                    )

                    other_rooms_preview = []
                    for r in rooms[1:4]:
                        msg_p = getattr(r, "last_message_content", "") or "Chưa có tin nhắn"
                        other_rooms_preview.append(f"• **{r.name or 'Trò chuyện'}**: '{msg_p}'")

                    other_str = (
                        ("\n\nCác cuộc trò chuyện khác của bạn:\n" + "\n".join(other_rooms_preview))
                        if other_rooms_preview
                        else ""
                    )

                    reply = (
                        f"📊 **Dữ liệu cuộc trò chuyện từ Database của bạn:**\n\n"
                        f"Cuộc trò chuyện mới nhất của bạn là với **{latest_room.name or 'Trò chuyện'}**:\n"
                        f"💬 Tin nhắn cuối: *'{last_msg_text}'*\n"
                        f"⏰ Thời gian: {last_time_str}{other_str}\n\n"
                        f"💡 Bạn có thể vào phòng chat bấm biểu tượng kính lúp để tìm kiếm ngữ nghĩa chuyên sâu bằng Vector Database!"
                    )
                else:
                    for r in rooms[:5]:
                        try:
                            h = await request.app.state.stub.GetMessageHistory(
                                chat_pb2.HistoryRequest(
                                    room_id=r.room_id, limit=20, before_timestamp=0, user_id=user_id
                                ),
                                timeout=GRPC_TIMEOUT,
                            )
                            vector_db.index_messages([
                                {
                                    "id": m.message_id,
                                    "content": m.content,
                                    "room_id": m.room_id,
                                    "sender_id": m.sender_id,
                                    "sender_name": r.name or "Phòng chat",
                                    "timestamp": m.timestamp,
                                }
                                for m in h.messages
                                if m.content
                            ])
                        except Exception:
                            pass

                    hits = vector_db.search(payload.prompt, top_k=3, min_score=0.08)
                    if hits:
                        hit_lines = [
                            f"• Trong phòng **{h['sender_name']}**: '{h['content']}' (Khớp {h['match_percent']}%)"
                            for h in hits
                        ]
                        reply = (
                            "🔍 **Kết quả tìm kiếm từ Vector Database (Cosine Similarity):**\n\n"
                            + "\n".join(hit_lines)
                            + "\n\n💡 Bạn có thể hỏi chi tiết hơn hoặc mở phòng chat tương ứng để xem đầy đủ!"
                        )
                    else:
                        reply = (
                            f"Tôi đã tra cứu cơ sở dữ liệu chat của bạn nhưng chưa tìm thấy tin nhắn khớp với '{payload.prompt}'. "
                            f"Bạn hiện có {len(rooms)} cuộc trò chuyện: {', '.join([r.name or 'Trò chuyện' for r in rooms[:3]])}."
                        )
            return {
                "ok": True,
                "reply": reply,
                "model": "HQ AI + Vector DB",
            }
        except Exception as db_err:
            log.warning("DB query for AI assistant failed: %s", db_err)

    history_dicts = [item.model_dump() for item in payload.history] if payload.history else None
    reply = await asyncio.to_thread(generate_ai_reply, payload.prompt, history_dicts)
    return {
        "ok": True,
        "reply": reply,
        "model": "HQ AI",
    }


@router.post("/translate")
async def ai_translate_text(
    payload: AiTranslateBody,
    user_id: str = Depends(get_current_user),
):
    """Dịch tức thì tin nhắn trong phòng chat bằng AI (Gemini)."""
    res = await asyncio.to_thread(translate_message_text, payload.text, payload.target_lang)
    return {
        "ok": True,
        "original_text": res.get("original_text", payload.text),
        "translated_text": res.get("translated_text", ""),
        "target_lang": res.get("target_lang", payload.target_lang),
    }


@router.post("/rewrite")
async def ai_rewrite_text(
    payload: AiRewriteBody,
    user_id: str = Depends(get_current_user),
):
    """Viết lại tin nhắn nháp (Formal, Friendly, Short, English)."""
    rewritten = await asyncio.to_thread(rewrite_message_text, payload.text, payload.tone)
    return {
        "ok": True,
        "original": payload.text,
        "rewritten": rewritten,
        "tone": payload.tone,
    }


async def _get_room_context(stub, room_id: str, user_id: str) -> tuple[str, dict[str, str]]:
    """Lấy tên phòng và map user_id -> display_name để AI tóm tắt/tra cứu chính xác theo tên từng thành viên."""
    room_name = "Cuộc trò chuyện"
    member_names: dict[str, str] = {}
    try:
        rooms_resp = await stub.ListRooms(
            chat_pb2.ListRoomsRequest(user_id=user_id),
            timeout=GRPC_TIMEOUT,
        )
        for r in rooms_resp.rooms:
            if r.room_id == room_id:
                for mem in r.members:
                    if mem.user_id and mem.display_name:
                        member_names[mem.user_id] = mem.display_name
                if r.name:
                    room_name = r.name
                elif r.type == chat_pb2.ROOM_TYPE_DIRECT:
                    other = next((m.display_name for m in r.members if m.user_id != user_id and m.display_name), "")
                    if other:
                        room_name = other
                break
    except Exception as e:
        log.warning("Could not load room context: %s", e)
    return room_name, member_names


@router.post("/summarize")
async def ai_summarize_chat(
    payload: AiSummarizeBody,
    request: Request,
    user_id: str = Depends(get_current_user),
):
    try:
        hist_resp = await request.app.state.stub.GetMessageHistory(
            chat_pb2.HistoryRequest(
                room_id=payload.room_id,
                limit=payload.limit,
                before_timestamp=0,
                user_id=user_id,
            ),
            timeout=GRPC_TIMEOUT,
        )
    except grpc.RpcError as e:
        raise to_http_error(e, expose_details=True)

    room_name, member_names = await _get_room_context(request.app.state.stub, payload.room_id, user_id)

    msgs = []
    for m in reversed(hist_resp.messages):
        content = (m.content or "").strip()
        if not content or content == "Tin nhắn đã được thu hồi":
            continue
        sender_name = member_names.get(m.sender_id) or ("Bạn" if m.sender_id == user_id else "Thành viên")
        if m.sender_id == user_id and sender_name:
            sender_name = f"{sender_name} (Bạn)"
        msgs.append({
            "sender_id": m.sender_id,
            "sender_name": sender_name,
            "content": content,
            "timestamp": m.timestamp,
        })

    summary_text = await asyncio.to_thread(summarize_conversation, room_name, msgs)
    return {
        "ok": True,
        "room_name": room_name,
        "summary": summary_text,
        "total_messages": len(msgs),
    }


@router.post("/semantic-search")
async def semantic_search(
    payload: SemanticSearchBody,
    request: Request,
    user_id: str = Depends(get_current_user),
):
    try:
        hist_resp = await request.app.state.stub.GetMessageHistory(
            chat_pb2.HistoryRequest(
                room_id=payload.room_id,
                limit=50,
                before_timestamp=0,
                user_id=user_id,
            ),
            timeout=GRPC_TIMEOUT,
        )
    except grpc.RpcError as e:
        raise to_http_error(e, expose_details=True)

    _, member_names = await _get_room_context(request.app.state.stub, payload.room_id, user_id)
    msgs = [
        {
            "id": m.message_id,
            "content": m.content,
            "room_id": m.room_id,
            "sender_id": m.sender_id,
            "sender_name": member_names.get(m.sender_id) or ("Bạn" if m.sender_id == user_id else "Thành viên"),
            "timestamp": m.timestamp,
        }
        for m in hist_resp.messages
        if m.content and m.content != "Tin nhắn đã được thu hồi"
    ]
    vector_db.index_messages(msgs)

    results = vector_db.search(payload.query, top_k=payload.top_k, room_id=payload.room_id)
    return {
        "ok": True,
        "query": payload.query,
        "results": results,
        "total": len(results),
        "algorithm": "Cosine Similarity + L2-Normalized Dense Vectors",
    }


@router.post("/rag-chat")
async def rag_chat(
    payload: RagChatBody,
    request: Request,
    user_id: str = Depends(get_current_user),
):
    try:
        hist_resp = await request.app.state.stub.GetMessageHistory(
            chat_pb2.HistoryRequest(
                room_id=payload.room_id,
                limit=50,
                before_timestamp=0,
                user_id=user_id,
            ),
            timeout=GRPC_TIMEOUT,
        )
    except grpc.RpcError as e:
        raise to_http_error(e, expose_details=True)

    room_name, member_names = await _get_room_context(request.app.state.stub, payload.room_id, user_id)

    msgs = [
        {
            "id": m.message_id,
            "content": m.content,
            "room_id": m.room_id,
            "sender_id": m.sender_id,
            "sender_name": member_names.get(m.sender_id) or ("Bạn" if m.sender_id == user_id else "Thành viên"),
            "timestamp": m.timestamp,
        }
        for m in hist_resp.messages
        if m.content and m.content != "Tin nhắn đã được thu hồi"
    ]

    rag_result = await asyncio.to_thread(
        vector_db.rag_chat,
        payload.question,
        payload.room_id,
        room_name,
        msgs,
    )
    return {
        "ok": True,
        "room_name": room_name,
        "question": payload.question,
        "answer": rag_result["answer"],
        "matched_messages": rag_result["matched_messages"],
        "total_matches": rag_result["total_matches"],
        "algorithm": rag_result["algorithm"],
    }
