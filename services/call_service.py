import asyncio
import re
import time
import uuid

from fastapi import WebSocket

import chat_pb2
from core.config import GRPC_TIMEOUT, log, mongo_db
from core.state import (
    active_calls,
    active_user_connections,
    active_user_notes,
    broadcast_ws_event,
    pending_call_offers,
    send_ws_to_user,
)
from services.push_service import notify_new_message, send_push_notification


async def record_call_history_message(room_id: str, sender_id: str, content: str, stub):
    """Ghi lại lịch sử cuộc gọi qua Java gRPC để đồng bộ cả lịch sử phòng chat và WebSocket."""
    now_ms = int(time.time() * 1000)
    call_msg_id = str(uuid.uuid4())

    grpc_request = chat_pb2.ChatMessage(
        message_id=call_msg_id,
        room_id=room_id,
        sender_id=sender_id,
        content=content,
        timestamp=now_ms,
        type=chat_pb2.MESSAGE_TYPE_TEXT,
    )

    try:
        if stub is not None:
            await stub.SendMessage(grpc_request, timeout=GRPC_TIMEOUT)
    except Exception as e:
        log.warning("Could not record call message via gRPC, falling back to Mongo: %s", e)
        if mongo_db is not None:
            try:
                mongo_db["messages"].insert_one({
                    "_id": call_msg_id,
                    "room_id": room_id,
                    "sender_id": sender_id,
                    "content": content,
                    "timestamp": now_ms,
                    "type": "TEXT",
                })
                mongo_db["rooms"].update_one(
                    {"_id": room_id},
                    {"$set": {
                        "last_message": {
                            "content": content,
                            "sender_id": sender_id,
                            "timestamp": now_ms,
                        },
                        "last_message_at": now_ms,
                    }},
                )
            except Exception as ex:
                log.warning("Fallback Mongo insert for call message failed: %s", ex)

    await notify_new_message(room_id, sender_id, content, "TEXT", stub)

    ws_event = {
        "type": "NEW_MESSAGE",
        "message": {
            "message_id": call_msg_id,
            "room_id": room_id,
            "sender_id": sender_id,
            "content": content,
            "timestamp": now_ms,
            "type": "TEXT",
        },
        "timestamp": now_ms,
    }
    try:
        if mongo_db is not None:
            r_doc = mongo_db["rooms"].find_one({"_id": room_id}, {"member_ids": 1})
            if r_doc and "member_ids" in r_doc:
                for uid in r_doc["member_ids"]:
                    asyncio.create_task(send_ws_to_user(uid, ws_event))
    except Exception as ex:
        log.warning("Could not broadcast call history ws event: %s", ex)


_CALL_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
RING_TIMEOUT_SECONDS = 45


async def _get_room(stub, user_id: str, room_id: str):
    """Trả về Room nếu user_id thuộc phòng room_id, ngược lại None (nguồn sự thật là Java backend)."""
    if stub is None or not room_id:
        return None
    try:
        resp = await stub.ListRooms(chat_pb2.ListRoomsRequest(user_id=user_id), timeout=GRPC_TIMEOUT)
    except Exception as e:
        log.warning("Call: cannot verify room membership: %s", e)
        return None
    return next((r for r in resp.rooms if r.room_id == room_id), None)


def build_call_offer_payload(call_id: str, call: dict, receiver_id: str) -> dict:
    """Payload CALL_OFFER gửi cho người nhận (dùng chung cho lúc gọi và lúc user kết nối WS muộn)."""
    return {
        "type": "CALL_OFFER",
        "call_id": call_id,
        "caller_id": call["caller_id"],
        "caller_name": call["caller_name"],
        "caller_avatar": call["caller_avatar"],
        "receiver_id": receiver_id,
        "room_id": call["room_id"],
        "call_type": call["call_type"],
        "is_group": call["is_group"],
        "group_name": call["group_name"],
        "timestamp": int(call["created_at"] * 1000),
    }


def _history_text(call: dict, outcome: str, duration: int = 0) -> str:
    is_audio = call.get("call_type", "audio") == "audio"
    if outcome == "completed":
        mins, secs = divmod(max(duration, 0), 60)
        return f"{'📞 Cuộc gọi thoại' if is_audio else '📹 Cuộc gọi video'} ({mins:02d}:{secs:02d})"
    if outcome == "declined":
        return f"🚫 {'Cuộc gọi thoại bị từ chối' if is_audio else 'Cuộc gọi video bị từ chối'}"
    return f"❌ {'📞 Cuộc gọi thoại nhỡ' if is_audio else '📹 Cuộc gọi video nhỡ'}"


def _clear_pending(call_id: str, call: dict) -> None:
    for uid in call["invitees"]:
        if pending_call_offers.get(uid) == call_id:
            pending_call_offers.pop(uid, None)


def _still_ringing(call: dict) -> set:
    return call["invitees"] - call["joined"] - call["declined"]


def _is_busy(user_id: str) -> bool:
    for c in active_calls.values():
        if user_id in c["joined"]:
            return True
    return False


async def _finish_call(call_id: str, call: dict, sender_id: str, reason: str, outcome: str, duration: int, stub):
    """Kết thúc cuộc gọi cho tất cả mọi người (trừ người vừa gửi), xoá khỏi bộ nhớ và ghi lịch sử."""
    active_calls.pop(call_id, None)
    _clear_pending(call_id, call)
    notify = (call["joined"] | _still_ringing(call) | {call["caller_id"]}) - {sender_id}
    for uid in notify:
        await send_ws_to_user(uid, {
            "type": "CALL_HANGUP",
            "call_id": call_id,
            "reason": reason,
            "duration_seconds": duration,
            "message": "Cuộc gọi đã kết thúc.",
        })
    if call.get("room_id"):
        await record_call_history_message(
            call["room_id"], call["caller_id"], _history_text(call, outcome, duration), stub
        )


async def _call_timeout_checker(call_id: str, stub):
    await asyncio.sleep(RING_TIMEOUT_SECONDS)
    call = active_calls.get(call_id)
    if not call:
        return
    waiting = _still_ringing(call)
    if call["status"] == "ringing":
        # Không ai nhận máy
        await _finish_call(call_id, call, "", "timeout", "missed", 0, stub)
        return
    # Gọi nhóm đã có người vào: những người chưa trả lời thì ngừng đổ chuông
    for uid in waiting:
        if pending_call_offers.get(uid) == call_id:
            pending_call_offers.pop(uid, None)
        call["declined"].add(uid)
        await send_ws_to_user(uid, {"type": "CALL_HANGUP", "call_id": call_id, "reason": "timeout"})


async def _handle_decline(call_id: str, call: dict, sender_id: str, stub, busy: bool = False):
    call["declined"].add(sender_id)
    if pending_call_offers.get(sender_id) == call_id:
        pending_call_offers.pop(sender_id, None)
    caller_id = call["caller_id"]
    if not call["joined"] - {caller_id} and not _still_ringing(call):
        # Mọi người đều từ chối / bận -> kết thúc
        active_calls.pop(call_id, None)
        _clear_pending(call_id, call)
        if busy:
            await send_ws_to_user(caller_id, {
                "type": "CALL_BUSY", "call_id": call_id, "message": "Người dùng đang có cuộc gọi khác.",
            })
        else:
            await send_ws_to_user(caller_id, {
                "type": "CALL_HANGUP", "call_id": call_id, "reason": "declined",
                "message": "Người nhận đã từ chối cuộc gọi.",
            })
        if call.get("room_id"):
            await record_call_history_message(
                call["room_id"], caller_id, _history_text(call, "declined"), stub
            )


async def handle_call_signal(ws: WebSocket, sender_user_id: str, data: dict, stub):
    """Điều phối tín hiệu cuộc gọi (đổ chuông / nhận / từ chối / cúp) và Thought Notes.

    Media (hình, tiếng) đi qua LiveKit; gateway KHÔNG còn chuyển SDP/ICE. Mọi tín hiệu đều được
    kiểm tra: người gửi phải là thành viên phòng chat, và chỉ người tham gia cuộc gọi mới được tác động tới nó.
    """
    msg_type = data.get("type")
    call_id = data.get("call_id")

    if msg_type == "CALL_OFFER":
        room_id = data.get("room_id")
        if not isinstance(call_id, str) or not _CALL_ID_RE.match(call_id):
            await send_ws_to_user(sender_user_id, {"type": "CALL_HANGUP", "call_id": str(call_id), "reason": "invalid"})
            return
        if call_id in active_calls:
            log.warning("Call %s already exists, ignoring duplicate offer", call_id)
            return

        room = await _get_room(stub, sender_user_id, room_id)
        if room is None:
            await send_ws_to_user(sender_user_id, {
                "type": "CALL_HANGUP", "call_id": call_id, "reason": "forbidden",
                "message": "Bạn không thuộc phòng chat này.",
            })
            return

        invitees = {uid for uid in room.member_ids if uid != sender_user_id and uid != "hq_ai_bot"}
        is_group = room.type == chat_pb2.ROOM_TYPE_GROUP
        if not invitees:
            await send_ws_to_user(sender_user_id, {
                "type": "CALL_HANGUP", "call_id": call_id, "reason": "no_receiver",
                "message": "Phòng chưa có ai khác để gọi.",
            })
            return

        call_type = "video" if data.get("call_type") == "video" else "audio"
        caller_name = data.get("caller_name") or "Người dùng"
        call = {
            "caller_id": sender_user_id,
            "room_id": room_id,
            "call_type": call_type,
            "caller_name": caller_name,
            "caller_avatar": data.get("caller_avatar", ""),
            "is_group": is_group,
            "group_name": room.name if is_group else "",
            "invitees": invitees,
            "joined": {sender_user_id},
            "declined": set(),
            "names": {m.user_id: m.display_name for m in room.members},
            "status": "ringing",
            "created_at": time.time(),
            "start_time": None,
        }

        # Gọi 1-1 mà người nhận đang bận -> báo bận ngay
        if not is_group and any(_is_busy(uid) for uid in invitees):
            await send_ws_to_user(sender_user_id, {
                "type": "CALL_BUSY", "call_id": call_id, "message": "Người dùng đang có cuộc gọi khác.",
            })
            return

        active_calls[call_id] = call
        for uid in invitees:
            pending_call_offers[uid] = call_id

        call_title = "📞 Cuộc gọi thoại đến" if call_type == "audio" else "📹 Cuộc gọi video đến"
        who = call["group_name"] or caller_name
        try:
            asyncio.create_task(send_push_notification(
                list(invitees),
                title=call_title,
                body=f"{who} đang gọi điện cho bạn...",
                data={
                    "type": "CALL_OFFER", "call_id": call_id, "caller_id": sender_user_id,
                    "caller_name": caller_name, "caller_avatar": call["caller_avatar"],
                    "room_id": room_id, "call_type": call_type,
                    "is_group": is_group, "group_name": call["group_name"],
                },
            ))
        except Exception as push_err:
            log.warning("Push notification trigger error: %s", push_err)

        for uid in invitees:
            await send_ws_to_user(uid, build_call_offer_payload(call_id, call, uid))

        asyncio.create_task(_call_timeout_checker(call_id, stub))

    elif msg_type == "CALL_ANSWER":
        call = active_calls.get(call_id) if isinstance(call_id, str) else None
        if not call or sender_user_id not in call["invitees"] or sender_user_id in call["declined"]:
            return
        if pending_call_offers.get(sender_user_id) == call_id:
            pending_call_offers.pop(sender_user_id, None)

        if data.get("accepted", False):
            call["joined"].add(sender_user_id)
            if call["status"] == "ringing":
                call["status"] = "connected"
                call["start_time"] = time.time()
            await send_ws_to_user(call["caller_id"], {
                "type": "CALL_ANSWER",
                "call_id": call_id,
                "accepted": True,
                "responder_id": sender_user_id,
                "timestamp": int(time.time() * 1000),
            })
        else:
            await _handle_decline(call_id, call, sender_user_id, stub)

    elif msg_type == "CALL_HANGUP":
        call = active_calls.get(call_id) if isinstance(call_id, str) else None
        if not call:
            return
        if sender_user_id != call["caller_id"] and sender_user_id not in call["invitees"]:
            return  # không phải người trong cuộc gọi

        # Người được mời cúp khi chưa vào -> coi như từ chối
        if sender_user_id in call["invitees"] and sender_user_id not in call["joined"]:
            if sender_user_id not in call["declined"]:
                await _handle_decline(call_id, call, sender_user_id, stub)
            return

        reason = data.get("reason", "ended")
        call["joined"].discard(sender_user_id)
        duration = int(time.time() - call["start_time"]) if call.get("start_time") else 0

        if call["status"] == "ringing":
            # Người gọi huỷ khi chưa ai nhận
            await _finish_call(call_id, call, sender_user_id, reason, "missed", 0, stub)
        elif len(call["joined"]) <= 1:
            # Chỉ còn một người trong cuộc gọi -> kết thúc cho tất cả
            await _finish_call(call_id, call, sender_user_id, reason, "completed", duration, stub)
        # Gọi nhóm còn từ 2 người trở lên: cuộc gọi tiếp tục, LiveKit tự cập nhật danh sách thành viên.

    elif msg_type == "CALL_BUSY":
        call = active_calls.get(call_id) if isinstance(call_id, str) else None
        if call and sender_user_id in call["invitees"] and sender_user_id not in call["joined"]:
            await _handle_decline(call_id, call, sender_user_id, stub, busy=True)

    elif msg_type == "ICE_CANDIDATE":
        return  # Giữ cho app bản cũ không lỗi; media đi qua LiveKit nên không còn ICE qua gateway.

    elif msg_type == "USER_NOTE_BROADCAST":
        note_text = (data.get("note") or "").strip()
        expires_at = data.get("expires_at") or int((time.time() + 60) * 1000)

        if note_text:
            note_payload = {
                "user_id": sender_user_id,
                "display_name": data.get("display_name", ""),
                "note": note_text,
                "created_at": data.get("created_at") or int(time.time() * 1000),
                "expires_at": expires_at,
            }
            active_user_notes[sender_user_id] = note_payload
        else:
            active_user_notes.pop(sender_user_id, None)
            note_payload = {
                "user_id": sender_user_id,
                "note": "",
                "expires_at": 0,
            }

        asyncio.create_task(broadcast_ws_event({
            "type": "USER_NOTE_BROADCAST",
            **note_payload,
        }))
