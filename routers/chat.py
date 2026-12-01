import asyncio
import hashlib
import re
import time
import uuid
from typing import Literal, Optional

import grpc
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator

import chat_pb2
from ai_service import generate_ai_reply, summarize_conversation
from auth import get_current_user
from core.config import (
    CLOUDINARY_API_KEY,
    CLOUDINARY_API_SECRET,
    CLOUDINARY_CLOUD_NAME,
    CLOUDINARY_FOLDER,
    GRPC_TIMEOUT,
    IMAGE_INCOMING_TRANSFORMATION,
    MESSAGE_TYPE_TO_API,
    is_own_image_url,
    limiter,
    log,
    mongo_db,
    normalize_vn,
    to_http_error,
)
from core.state import format_poll_response, poll_proto_to_dict, reactions_to_dict
from services.push_service import notify_new_message
from vector_db import vector_db

router = APIRouter(prefix="/api/v1", tags=["chat"])

AI_BOT_ID = "hq_ai_bot"


class ReplyToDto(BaseModel):
    message_id: str = Field(min_length=1, max_length=100)
    sender_name: str = Field(min_length=1, max_length=100)
    content: str = Field(default="", max_length=1000)


class SendMessageRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    room_id: str = Field(min_length=1, max_length=100)
    type: Literal["TEXT", "IMAGE", "VIDEO", "FILE"] = "TEXT"
    content: str = Field(default="", max_length=4000)
    message_id: Optional[str] = Field(default=None, min_length=1, max_length=100)
    media_url: Optional[str] = Field(default=None, max_length=500)
    media_width: int = Field(default=0, ge=0, le=20000)
    media_height: int = Field(default=0, ge=0, le=20000)
    media_duration_ms: int = Field(default=0, ge=0)
    reply_to: Optional[ReplyToDto] = None
    file_name: Optional[str] = Field(default=None, max_length=255)
    file_size: Optional[int] = Field(default=0, ge=0)
    is_forwarded: bool = False

    @model_validator(mode="after")
    def check_by_type(self):
        if self.type == "TEXT":
            if not self.content:
                raise ValueError("content must not be empty")
        elif not is_own_image_url(self.media_url or ""):
            raise ValueError("media_url is not a valid uploaded media")
        return self


class MessageReactionBody(BaseModel):
    emoji: str = Field(min_length=1, max_length=10)


class EditMessageBody(BaseModel):
    content: str = Field(min_length=1, max_length=5000)


class VotePollBody(BaseModel):
    option_id: str = Field(min_length=1, max_length=50)


async def handle_in_room_ai_mention(room_id: str, prompt: str, user_id: str, stub):
    """Bot trả lời qua Java SendMessage; Java lưu, cập nhật last_message và phát realtime."""
    try:
        await asyncio.sleep(0.3)
        clean_q = re.sub(r"(?i)@(hq\s*ai|hqai|ai|hq)[\s:,]?", "", prompt).strip()
        if not clean_q:
            clean_q = "Chào HQ AI"

        q_norm = normalize_vn(clean_q)
        if any(k in q_norm for k in ["tom tat", "tong hop"]):
            try:
                from routers.ai import _get_room_context

                room_name, member_names = await _get_room_context(stub, room_id, user_id)
                hist = await stub.GetMessageHistory(
                    chat_pb2.HistoryRequest(
                        room_id=room_id, limit=30, before_timestamp=0, user_id=user_id
                    ),
                    timeout=GRPC_TIMEOUT,
                )
                msgs = [
                    {
                        "sender_id": m.sender_id,
                        "sender_name": member_names.get(m.sender_id)
                        or ("Bạn" if m.sender_id == user_id else ("HQ AI" if m.sender_id == AI_BOT_ID else "Thành viên")),
                        "content": m.content,
                        "timestamp": m.timestamp,
                    }
                    for m in reversed(hist.messages)
                    if m.content and not m.content.startswith("🤖 [HQ AI]") and m.content != "Tin nhắn đã được thu hồi"
                ]
            except grpc.RpcError:
                room_name = "Phòng chat"
                msgs = []
            reply_text = await asyncio.to_thread(summarize_conversation, room_name, msgs)
        else:
            reply_text = await asyncio.to_thread(generate_ai_reply, clean_q)

        full_content = f"🤖 [HQ AI]: {reply_text}"
        await stub.SendMessage(
            chat_pb2.ChatMessage(
                message_id=str(uuid.uuid4()),
                room_id=room_id,
                sender_id=AI_BOT_ID,
                content=full_content,
                timestamp=int(time.time() * 1000),
                type=chat_pb2.MESSAGE_TYPE_TEXT,
            ),
            timeout=GRPC_TIMEOUT,
        )
        await notify_new_message(room_id, AI_BOT_ID, full_content, "TEXT", stub, lookup_user_id=user_id)
    except grpc.RpcError as e:
        log.warning("AI bot SendMessage failed: %s - %s", e.code(), e.details())
    except Exception as e:
        log.warning("handle_in_room_ai_mention failed: %s", e)


@router.post("/uploads/sign")
@limiter.limit("20/minute")
async def sign_upload(
    request: Request,
    resource_type: str = "image",
    user_id: str = Depends(get_current_user),
):
    """Cấp chữ ký ngắn hạn để app upload ảnh/video thẳng lên Cloudinary."""
    if not (CLOUDINARY_CLOUD_NAME and CLOUDINARY_API_KEY and CLOUDINARY_API_SECRET):
        raise HTTPException(status_code=503, detail="Upload is not configured")

    if resource_type in ("video", "audio"):
        res_type = "video"
        transformation = ""
    elif resource_type in ("raw", "document", "file"):
        res_type = "raw"
        transformation = ""
    else:
        res_type = "image"
        transformation = IMAGE_INCOMING_TRANSFORMATION
    timestamp = int(time.time())
    public_id = f"{CLOUDINARY_FOLDER}/{uuid.uuid4().hex}"

    if res_type in ("video", "raw"):
        to_sign = f"public_id={public_id}&timestamp={timestamp}"
    else:
        to_sign = (
            f"public_id={public_id}&timestamp={timestamp}"
            f"&transformation={IMAGE_INCOMING_TRANSFORMATION}"
        )

    signature = hashlib.sha1((to_sign + CLOUDINARY_API_SECRET).encode("utf-8")).hexdigest()
    return {
        "upload_url": f"https://api.cloudinary.com/v1_1/{CLOUDINARY_CLOUD_NAME}/{res_type}/upload",
        "api_key": CLOUDINARY_API_KEY,
        "timestamp": timestamp,
        "public_id": public_id,
        "transformation": transformation,
        "signature": signature,
        "resource_type": res_type,
    }


@router.post("/rooms/{room_id}/messages/{message_id}/revoke")
async def revoke_message(
    room_id: str,
    message_id: str,
    request: Request,
    user_id: str = Depends(get_current_user),
):
    try:
        resp = await request.app.state.stub.RevokeMessage(
            chat_pb2.RevokeMessageRequest(user_id=user_id, room_id=room_id, message_id=message_id),
            timeout=GRPC_TIMEOUT,
        )
    except grpc.RpcError as e:
        raise to_http_error(e, expose_details=True)

    if resp.already_revoked:
        return {"ok": True, "message_id": message_id, "message": "Tin nhắn đã được thu hồi trước đó."}
    return {"ok": True, "message_id": message_id, "content": resp.content}


@router.post("/rooms/{room_id}/messages/{message_id}/react")
async def react_message(
    room_id: str,
    message_id: str,
    body: MessageReactionBody,
    request: Request,
    user_id: str = Depends(get_current_user),
):
    try:
        resp = await request.app.state.stub.ReactMessage(
            chat_pb2.ReactMessageRequest(
                user_id=user_id, room_id=room_id, message_id=message_id, emoji=body.emoji.strip()
            ),
            timeout=GRPC_TIMEOUT,
        )
    except grpc.RpcError as e:
        raise to_http_error(e, expose_details=True)

    return {"ok": True, "message_id": message_id, "reactions": reactions_to_dict(resp.reactions)}


@router.put("/rooms/{room_id}/messages/{message_id}")
async def edit_message(
    room_id: str,
    message_id: str,
    body: EditMessageBody,
    request: Request,
    user_id: str = Depends(get_current_user),
):
    try:
        resp = await request.app.state.stub.EditMessage(
            chat_pb2.EditMessageRequest(
                user_id=user_id, room_id=room_id, message_id=message_id, content=body.content
            ),
            timeout=GRPC_TIMEOUT,
        )
    except grpc.RpcError as e:
        raise to_http_error(e, expose_details=True)

    return {
        "ok": True,
        "message_id": message_id,
        "content": resp.content,
        "is_edited": True,
        "edited_at": resp.edited_at,
    }


@router.post("/chat/polls/{poll_id}/vote")
async def vote_poll(
    poll_id: str,
    body: VotePollBody,
    request: Request,
    user_id: str = Depends(get_current_user),
):
    try:
        resp = await request.app.state.stub.VotePoll(
            chat_pb2.VotePollRequest(user_id=user_id, poll_id=poll_id, option_id=body.option_id),
            timeout=GRPC_TIMEOUT,
        )
    except grpc.RpcError as e:
        raise to_http_error(e, expose_details=True)

    return {"ok": True, "poll": format_poll_response(poll_proto_to_dict(resp.poll))}


@router.get("/chat/polls/{poll_id}")
async def get_poll(
    poll_id: str,
    request: Request,
    user_id: str = Depends(get_current_user),
):
    if mongo_db is None:
        raise HTTPException(status_code=503, detail="Database chưa sẵn sàng")

    poll = mongo_db["polls"].find_one({"_id": poll_id})
    if not poll:
        raise HTTPException(status_code=404, detail="Không tìm thấy cuộc bình chọn.")

    return {"ok": True, "poll": format_poll_response(poll)}


@router.post("/chat/send")
async def send_message(
    payload: SendMessageRequest,
    request: Request,
    user_id: str = Depends(get_current_user),
):
    grpc_msg_type = (
        chat_pb2.MESSAGE_TYPE_IMAGE
        if payload.type == "IMAGE"
        else chat_pb2.MESSAGE_TYPE_VIDEO
        if payload.type == "VIDEO"
        else chat_pb2.MESSAGE_TYPE_TEXT
    )
    msg_content = payload.content
    if payload.type == "FILE" and not msg_content:
        msg_content = f"[Tài liệu] {payload.file_name or 'Tập tin'}"

    grpc_request = chat_pb2.ChatMessage(
        message_id=payload.message_id or str(uuid.uuid4()),
        room_id=payload.room_id,
        sender_id=user_id,
        content=msg_content,
        timestamp=int(time.time() * 1000),
        type=grpc_msg_type,
        media_url=payload.media_url or "",
        media_width=payload.media_width,
        media_height=payload.media_height,
        media_duration_ms=payload.media_duration_ms,
    )
    try:
        resp = await request.app.state.stub.SendMessage(grpc_request, timeout=GRPC_TIMEOUT)
    except grpc.RpcError as e:
        raise to_http_error(e, expose_details=True)

    if mongo_db is not None:
        try:
            up_fields = {}
            if payload.reply_to:
                up_fields["reply_to"] = payload.reply_to.model_dump()
            if payload.is_forwarded:
                up_fields["is_forwarded"] = True
            if payload.type == "FILE":
                up_fields["type"] = "FILE"
                up_fields["file_name"] = payload.file_name
                up_fields["file_size"] = payload.file_size
                up_fields["media_url"] = payload.media_url
            if up_fields:
                mongo_db["messages"].update_one(
                    {"_id": resp.message_id or grpc_request.message_id},
                    {"$set": up_fields},
                )
        except Exception as ex:
            log.warning("Could not persist extra fields to Mongo: %s", ex)

    asyncio.create_task(notify_new_message(
        room_id=payload.room_id,
        sender_id=user_id,
        content=msg_content,
        msg_type=payload.type,
        stub=request.app.state.stub,
    ))

    content_lower = (payload.content or "").lower()
    if any(m in content_lower for m in ["@hq ai", "@hqai", "@ai", "@hq"]):
        asyncio.create_task(handle_in_room_ai_mention(
            room_id=payload.room_id,
            prompt=payload.content,
            user_id=user_id,
            stub=request.app.state.stub,
        ))
    if payload.content:
        try:
            vector_db.upsert(
                doc_id=resp.message_id or payload.message_id,
                text=payload.content,
                metadata={
                    "room_id": payload.room_id,
                    "sender_id": user_id,
                    "timestamp": resp.timestamp,
                },
            )
        except Exception as e:
            log.warning("Could not index message to vector_db: %s", e)

    return {
        "message_id": resp.message_id,
        "is_success": resp.is_success,
        "status_message": resp.status_message,
        "timestamp": resp.timestamp,
    }


@router.post("/chat/messages/{message_id}/star")
async def toggle_star_message(
    message_id: str,
    request: Request,
    user_id: str = Depends(get_current_user),
):
    try:
        resp = await request.app.state.stub.ToggleStarMessage(
            chat_pb2.ToggleStarMessageRequest(user_id=user_id, message_id=message_id),
            timeout=GRPC_TIMEOUT,
        )
    except grpc.RpcError as e:
        raise to_http_error(e, expose_details=True)

    return {"ok": True, "message_id": message_id, "starred": resp.starred}


@router.get("/chat/starred")
async def get_starred_messages(
    request: Request,
    room_id: Optional[str] = Query(default=None),
    user_id: str = Depends(get_current_user),
):
    if mongo_db is None:
        return {"messages": []}

    query = {"user_id": user_id}
    if room_id:
        query["room_id"] = room_id

    docs = list(mongo_db["starred_messages"].find(query).sort("starred_at", -1).limit(100))
    return {
        "messages": [
            {
                "message_id": d["message_id"],
                "room_id": d.get("room_id", ""),
                "sender_id": d.get("sender_id", ""),
                "sender_name": d.get("sender_name", "Thành viên"),
                "content": d.get("content", ""),
                "type": d.get("type", "TEXT"),
                "media_url": d.get("media_url"),
                "file_name": d.get("file_name"),
                "file_size": d.get("file_size"),
                "timestamp": d.get("timestamp", 0),
                "starred_at": d.get("starred_at", 0),
            }
            for d in docs
        ]
    }


@router.get("/chat/history/{room_id}")
async def get_history(
    room_id: str,
    request: Request,
    limit: int = Query(50, ge=1, le=100),
    before_timestamp: int = Query(0, ge=0),
    user_id: str = Depends(get_current_user),
):
    grpc_request = chat_pb2.HistoryRequest(
        room_id=room_id,
        limit=limit,
        before_timestamp=before_timestamp,
        user_id=user_id,
    )
    try:
        resp = await request.app.state.stub.GetMessageHistory(grpc_request, timeout=GRPC_TIMEOUT)
    except grpc.RpcError as e:
        raise to_http_error(e, expose_details=True)

    msg_ids = [m.message_id for m in resp.messages]
    extra_map = {}
    starred_set = set()
    if mongo_db is not None and msg_ids:
        try:
            docs = mongo_db["messages"].find(
                {"_id": {"$in": msg_ids}},
                {
                    "content": 1,
                    "is_revoked": 1,
                    "is_edited": 1,
                    "edited_at": 1,
                    "reactions": 1,
                    "reply_to": 1,
                    "type": 1,
                    "file_name": 1,
                    "file_size": 1,
                    "media_url": 1,
                    "is_forwarded": 1,
                    "poll_id": 1,
                },
            )
            for d in docs:
                extra_map[d["_id"]] = {
                    "content": d.get("content"),
                    "is_revoked": bool(d.get("is_revoked", False)),
                    "is_edited": bool(d.get("is_edited", False)),
                    "edited_at": d.get("edited_at"),
                    "reactions": d.get("reactions") or {},
                    "reply_to": d.get("reply_to"),
                    "type": d.get("type"),
                    "file_name": d.get("file_name"),
                    "file_size": d.get("file_size"),
                    "media_url": d.get("media_url"),
                    "is_forwarded": bool(d.get("is_forwarded", False)),
                    "poll_id": d.get("poll_id"),
                }
            starred_docs = mongo_db["starred_messages"].find(
                {"user_id": user_id, "message_id": {"$in": msg_ids}},
                {"message_id": 1},
            )
            starred_set = {s["message_id"] for s in starred_docs}
        except Exception:
            pass

    return {
        "messages": [
            {
                "message_id": m.message_id,
                "room_id": m.room_id,
                "sender_id": m.sender_id,
                "content": "Tin nhắn đã được thu hồi"
                if extra_map.get(m.message_id, {}).get("is_revoked")
                else (extra_map.get(m.message_id, {}).get("content") or m.content),
                "timestamp": m.timestamp,
                "type": extra_map.get(m.message_id, {}).get("type")
                or MESSAGE_TYPE_TO_API.get(m.type, "TEXT"),
                "media_url": extra_map.get(m.message_id, {}).get("media_url") or m.media_url,
                "media_width": m.media_width,
                "media_height": m.media_height,
                "media_duration_ms": m.media_duration_ms,
                "is_revoked": extra_map.get(m.message_id, {}).get("is_revoked", False),
                "is_edited": extra_map.get(m.message_id, {}).get("is_edited", False),
                "edited_at": extra_map.get(m.message_id, {}).get("edited_at"),
                "reactions": extra_map.get(m.message_id, {}).get("reactions", {}),
                "reply_to": extra_map.get(m.message_id, {}).get("reply_to"),
                "file_name": extra_map.get(m.message_id, {}).get("file_name"),
                "file_size": extra_map.get(m.message_id, {}).get("file_size"),
                "is_forwarded": extra_map.get(m.message_id, {}).get("is_forwarded", False),
                "is_starred": m.message_id in starred_set,
                "poll_id": extra_map.get(m.message_id, {}).get("poll_id"),
            }
            for m in resp.messages
        ],
        "has_more": resp.has_more,
    }
