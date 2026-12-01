import asyncio
from typing import Optional

from fastapi import WebSocket, status

import chat_pb2
from auth import revoke_user_tokens
from core.config import (
    FRIEND_REQUEST_COLLECTION,
    FRIENDSHIP_COLLECTION,
    ROOM_TYPE_TO_API,
    log,
    mongo_db,
)

# ------------------------------------------------------------------ Shared Realtime State
# Bản đồ quản lý kết nối WebSocket theo user_id (hỗ trợ đa thiết bị)
active_user_connections: dict[str, set[WebSocket]] = {}
user_last_seen: dict[str, int] = {}
user_push_tokens: dict[str, str] = {}
active_calls: dict[str, dict] = {}
pending_call_offers: dict[str, str] = {}
active_user_notes: dict[str, dict] = {}

_USER_AVATARS_CACHE: dict[str, str] = {}


async def send_ws_to_user(target_user_id: str, payload: dict) -> bool:
    """Gửi trực tiếp sự kiện WebSocket tới tất cả các kết nối của một người dùng."""
    connections = active_user_connections.get(target_user_id, set())
    if not connections:
        return False
    delivered = False
    for ws in list(connections):
        try:
            await ws.send_json(payload)
            delivered = True
        except Exception:
            pass
    return delivered


async def broadcast_ws_event(payload: dict):
    """Gửi sự kiện realtime tới tất cả các WebSocket client đang kết nối."""
    all_sockets = []
    for sockets in list(active_user_connections.values()):
        all_sockets.extend(list(sockets))
    for ws in all_sockets:
        try:
            await ws.send_json(payload)
        except Exception:
            pass


def end_user_sessions(target_user_id: str) -> None:
    """Thu hồi token và đóng mọi WebSocket đang mở của user."""
    revoke_user_tokens(target_user_id)
    for ws in list(active_user_connections.get(target_user_id, ())):
        try:
            asyncio.create_task(ws.close(code=status.WS_1008_POLICY_VIOLATION))
        except Exception:
            pass


# ------------------------------------------------------------------ Shared DB / Proto Helpers


def find_related_ids(user_id: str) -> set[str]:
    """user_id đã là bạn bè hoặc đang có lời mời chờ (gửi đi lẫn nhận về) với user_id."""
    if mongo_db is None:
        return set()
    related: set[str] = set()
    try:
        for d in mongo_db[FRIENDSHIP_COLLECTION].find({"user_id": user_id}, {"friend_id": 1}):
            related.add(str(d.get("friend_id", "")))

        for d in mongo_db[FRIEND_REQUEST_COLLECTION].find(
            {
                "status": "PENDING",
                "$or": [{"sender_id": user_id}, {"receiver_id": user_id}],
            },
            {"sender_id": 1, "receiver_id": 1},
        ):
            related.add(str(d.get("sender_id", "")))
            related.add(str(d.get("receiver_id", "")))
    except Exception as e:
        log.warning("find_related_ids failed: %s", e)
    related.discard(user_id)
    related.discard("")
    return related


def find_hidden_ids(user_ids, hide_admins: bool) -> set[str]:
    """user_id cần ẩn khỏi người dùng: tài khoản bị khóa, và (nếu hide_admins) cả ADMIN."""
    ids = list(user_ids)
    if not ids or mongo_db is None:
        return set()
    conds = [{"is_active": False}]
    if hide_admins:
        conds.append({"role": "ADMIN"})
    try:
        return {
            str(d["_id"])
            for d in mongo_db["users"].find({"_id": {"$in": ids}, "$or": conds}, {"_id": 1})
        }
    except Exception as e:
        log.warning("find_hidden_ids failed: %s", e)
        return set()


def get_user_avatar_cached(uid: str) -> str:
    if not uid:
        return ""
    if uid in _USER_AVATARS_CACHE:
        return _USER_AVATARS_CACHE[uid]
    if mongo_db is not None:
        try:
            doc = mongo_db["users"].find_one({"_id": uid}, {"avatar_url": 1})
            if doc and doc.get("avatar_url"):
                url = doc["avatar_url"]
                _USER_AVATARS_CACHE[uid] = url
                return url
        except Exception:
            pass
    return ""


def set_user_avatar_cached(uid: str, avatar_url: str) -> None:
    if uid:
        _USER_AVATARS_CACHE[uid] = avatar_url


def room_to_dict(room: chat_pb2.Room) -> dict:
    members = []
    direct_avatar = ""
    for u in room.members:
        av = getattr(u, "avatar_url", "") or get_user_avatar_cached(u.user_id)
        members.append({
            "user_id": u.user_id,
            "display_name": u.display_name,
            "avatar_url": av,
        })
        if av:
            direct_avatar = av

    d = {
        "room_id": room.room_id,
        "type": ROOM_TYPE_TO_API.get(room.type, "UNKNOWN"),
        "name": room.name,
        "avatar_url": direct_avatar,
        "member_ids": list(room.member_ids),
        "members": members,
        "last_message": (
            {
                "content": room.last_message_content,
                "sender_id": room.last_message_sender_id,
                "timestamp": room.last_message_timestamp,
            }
            if room.last_message_timestamp > 0
            else None
        ),
        "unread_count": room.unread_count,
        "pinned_message": None,
    }
    if mongo_db is not None:
        try:
            r_doc = mongo_db["rooms"].find_one({"_id": room.room_id}, {"pinned_message": 1})
            if r_doc and r_doc.get("pinned_message"):
                d["pinned_message"] = r_doc["pinned_message"]
        except Exception:
            pass
    return d


def format_poll_response(poll: dict) -> dict:
    options = poll.get("options", [])
    total_votes = sum(len(opt.get("voter_ids", [])) for opt in options)
    unique_voters = set()
    for opt in options:
        unique_voters.update(opt.get("voter_ids", []))

    return {
        "id": poll["_id"],
        "room_id": poll.get("room_id", ""),
        "message_id": poll.get("message_id", ""),
        "creator_id": poll.get("creator_id", ""),
        "creator_name": poll.get("creator_name", "Thành viên"),
        "question": poll.get("question", ""),
        "options": [
            {
                "id": opt["id"],
                "text": opt["text"],
                "voter_ids": opt.get("voter_ids", []),
                "vote_count": len(opt.get("voter_ids", [])),
                "percentage": round((len(opt.get("voter_ids", [])) / total_votes * 100), 1)
                if total_votes > 0
                else 0.0,
            }
            for opt in options
        ],
        "is_multiple_choice": bool(poll.get("is_multiple_choice", False)),
        "is_anonymous": bool(poll.get("is_anonymous", False)),
        "is_closed": bool(poll.get("is_closed", False)),
        "created_at": poll.get("created_at", 0),
        "total_votes": total_votes,
        "total_voters": len(unique_voters),
    }


def poll_proto_to_dict(p) -> dict:
    """Poll (proto) -> dict cùng dạng document Mongo để dùng lại format_poll_response."""
    return {
        "_id": p.poll_id,
        "room_id": p.room_id,
        "message_id": p.message_id,
        "creator_id": p.creator_id,
        "creator_name": p.creator_name or "Thành viên",
        "question": p.question,
        "options": [
            {"id": o.option_id, "text": o.text, "voter_ids": list(o.voter_ids)}
            for o in p.options
        ],
        "is_multiple_choice": p.is_multiple_choice,
        "is_anonymous": p.is_anonymous,
        "is_closed": p.is_closed,
        "created_at": p.created_at,
    }


def pinned_proto_to_dict(p) -> dict:
    return {
        "id": p.message_id,
        "content": p.content,
        "sender_id": p.sender_id,
        "sender_name": p.sender_name or "Thành viên",
        "timestamp": p.timestamp,
        "pinned_by": p.pinned_by,
        "pinned_at": p.pinned_at,
    }


def reactions_to_dict(entries) -> dict:
    return {e.emoji: list(e.user_ids) for e in entries}


def translate_action_event(event) -> Optional[dict]:
    """Event hành động tin nhắn từ Java -> JSON WebSocket (giữ nguyên định dạng app đang dùng).
    Trả None nếu không phải loại event này."""
    et = event.event_type
    if et == chat_pb2.EVENT_MESSAGE_REVOKED:
        u = event.message_update
        return {
            "type": "MESSAGE_REVOKED",
            "room_id": u.room_id,
            "message_id": u.message_id,
            "content": u.content,
            "sender_id": u.sender_id,
            "timestamp": u.timestamp,
        }
    if et == chat_pb2.EVENT_MESSAGE_EDITED:
        u = event.message_update
        return {
            "type": "MESSAGE_EDITED",
            "room_id": u.room_id,
            "message_id": u.message_id,
            "content": u.content,
            "is_edited": True,
            "edited_at": u.edited_at,
        }
    if et == chat_pb2.EVENT_MESSAGE_REACTION:
        u = event.message_update
        return {
            "type": "MESSAGE_REACTION",
            "room_id": u.room_id,
            "message_id": u.message_id,
            "reactions": reactions_to_dict(u.reactions),
            "user_id": u.user_id,
            "emoji": u.emoji,
        }
    if et in (chat_pb2.EVENT_POLL_CREATED, chat_pb2.EVENT_POLL_UPDATED):
        p = event.poll
        payload = {
            "type": "POLL_CREATED" if et == chat_pb2.EVENT_POLL_CREATED else "POLL_UPDATED",
            "room_id": p.room_id,
            "poll_id": p.poll_id,
            "poll": format_poll_response(poll_proto_to_dict(p)),
        }
        if et == chat_pb2.EVENT_POLL_CREATED:
            payload["message_id"] = p.message_id
        return payload
    if et == chat_pb2.EVENT_ROOM_PINNED:
        pu = event.pin_update
        return {
            "type": "ROOM_PINNED_MESSAGE",
            "room_id": pu.room_id,
            "pinned_message": pinned_proto_to_dict(pu.pinned_message) if pu.HasField("pinned_message") else None,
        }
    return None
