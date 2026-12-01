import asyncio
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


async def handle_call_signal(ws: WebSocket, sender_user_id: str, data: dict, stub):
    """Xử lý điều phối tín hiệu WebRTC (Signaling), Thought Notes và ghi nhận trạng thái cuộc gọi."""
    msg_type = data.get("type")
    call_id = data.get("call_id") or str(uuid.uuid4())
    receiver_id = data.get("receiver_id") or data.get("target_id")
    room_id = data.get("room_id")
    call_type = data.get("call_type", "audio")

    if msg_type == "CALL_OFFER":
        is_online = receiver_id in active_user_connections and len(active_user_connections[receiver_id]) > 0
        caller_name = data.get("caller_name", "Người dùng")

        active_calls[call_id] = {
            "caller_id": sender_user_id,
            "receiver_id": receiver_id,
            "room_id": room_id,
            "call_type": call_type,
            "caller_name": caller_name,
            "caller_avatar": data.get("caller_avatar", ""),
            "status": "ringing",
            "created_at": time.time(),
            "start_time": None,
            "sdp": data.get("sdp"),
        }

        if receiver_id:
            pending_call_offers[receiver_id] = call_id

        try:
            call_title = "📞 Cuộc gọi thoại đến" if call_type == "audio" else "📹 Cuộc gọi video đến"
            call_body = f"{caller_name} đang gọi điện cho bạn..."
            asyncio.create_task(send_push_notification(
                [receiver_id] if receiver_id else [],
                title=call_title,
                body=call_body,
                data={
                    "type": "CALL_OFFER",
                    "call_id": call_id,
                    "caller_id": sender_user_id,
                    "caller_name": caller_name,
                    "caller_avatar": data.get("caller_avatar", ""),
                    "room_id": room_id,
                    "call_type": call_type,
                },
            ))
        except Exception as push_err:
            log.warning("Push notification trigger error: %s", push_err)

        if receiver_id:
            await send_ws_to_user(receiver_id, {
                "type": "CALL_OFFER",
                "call_id": call_id,
                "caller_id": sender_user_id,
                "caller_name": caller_name,
                "caller_avatar": data.get("caller_avatar", ""),
                "receiver_id": receiver_id,
                "room_id": room_id,
                "call_type": call_type,
                "sdp": data.get("sdp"),
                "timestamp": int(time.time() * 1000),
            })
            if not is_online:
                log.info("Receiver %s is offline. Call %s queued and push notification sent.", receiver_id, call_id)

        async def call_timeout_checker(cid: str, s_uid: str, rec_uid: str, r_id: str, c_type: str):
            await asyncio.sleep(45)
            c_info = active_calls.get(cid)
            if c_info and c_info.get("status") == "ringing":
                active_calls.pop(cid, None)
                if rec_uid and pending_call_offers.get(rec_uid) == cid:
                    pending_call_offers.pop(rec_uid, None)
                await send_ws_to_user(s_uid, {
                    "type": "CALL_HANGUP",
                    "call_id": cid,
                    "reason": "timeout",
                    "message": "Người nhận không trả lời.",
                })
                if r_id:
                    call_label = "📞 Cuộc gọi thoại nhỡ" if c_type == "audio" else "📹 Cuộc gọi video nhỡ"
                    await record_call_history_message(r_id, s_uid, f"❌ {call_label}", stub)

        asyncio.create_task(call_timeout_checker(call_id, sender_user_id, receiver_id, room_id, call_type))

    elif msg_type == "CALL_ANSWER":
        caller_id = data.get("caller_id")
        accepted = data.get("accepted", False)
        call_info = active_calls.get(call_id)
        if receiver_id and pending_call_offers.get(receiver_id) == call_id:
            pending_call_offers.pop(receiver_id, None)
        if sender_user_id and pending_call_offers.get(sender_user_id) == call_id:
            pending_call_offers.pop(sender_user_id, None)

        if accepted:
            if call_info:
                call_info["status"] = "connected"
                call_info["start_time"] = time.time()
            await send_ws_to_user(caller_id, {
                "type": "CALL_ANSWER",
                "call_id": call_id,
                "accepted": True,
                "responder_id": sender_user_id,
                "sdp": data.get("sdp"),
                "timestamp": int(time.time() * 1000),
            })
        else:
            if call_info and call_info.get("room_id"):
                r_id = call_info["room_id"]
                c_type = call_info.get("call_type", "audio")
                call_label = "Cuộc gọi thoại bị từ chối" if c_type == "audio" else "Cuộc gọi video bị từ chối"
                await record_call_history_message(r_id, caller_id, f"🚫 {call_label}", stub)
            active_calls.pop(call_id, None)

            await send_ws_to_user(caller_id, {
                "type": "CALL_HANGUP",
                "call_id": call_id,
                "reason": "declined",
                "message": "Người nhận đã từ chối cuộc gọi.",
            })

    elif msg_type == "ICE_CANDIDATE":
        target_id = data.get("target_id") or receiver_id
        if target_id:
            await send_ws_to_user(target_id, {
                "type": "ICE_CANDIDATE",
                "call_id": call_id,
                "sender_id": sender_user_id,
                "candidate": data.get("candidate"),
            })

    elif msg_type == "CALL_HANGUP":
        call_info = active_calls.pop(call_id, None)
        other_user_id = data.get("target_id") or data.get("receiver_id")
        reason = data.get("reason", "ended")
        duration = data.get("duration_seconds", 0)

        if not other_user_id and call_info:
            other_user_id = call_info["receiver_id"] if sender_user_id == call_info["caller_id"] else call_info["caller_id"]

        if other_user_id:
            if pending_call_offers.get(other_user_id) == call_id:
                pending_call_offers.pop(other_user_id, None)
            await send_ws_to_user(other_user_id, {
                "type": "CALL_HANGUP",
                "call_id": call_id,
                "reason": reason,
                "duration_seconds": duration,
                "message": "Cuộc gọi đã kết thúc.",
            })

        curr_room_id = room_id or (call_info.get("room_id") if call_info else None)
        c_type = call_type or (call_info.get("call_type") if call_info else "audio")
        caller_id = (call_info.get("caller_id") if call_info else None) or sender_user_id

        if curr_room_id:
            if duration > 0:
                mins = duration // 60
                secs = duration % 60
                time_str = f"{mins:02d}:{secs:02d}"
                call_icon = "📞 Cuộc gọi thoại" if c_type == "audio" else "📹 Cuộc gọi video"
                content = f"{call_icon} ({time_str})"
                await record_call_history_message(curr_room_id, caller_id, content, stub)
            elif reason in ("declined", "rejected"):
                call_icon = "Cuộc gọi thoại bị từ chối" if c_type == "audio" else "Cuộc gọi video bị từ chối"
                content = f"🚫 {call_icon}"
                await record_call_history_message(curr_room_id, caller_id, content, stub)
            else:
                call_icon = "📞 Cuộc gọi thoại nhỡ" if c_type == "audio" else "📹 Cuộc gọi video nhỡ"
                content = f"❌ {call_icon}"
                await record_call_history_message(curr_room_id, caller_id, content, stub)

    elif msg_type == "CALL_BUSY":
        target_id = data.get("target_id")
        if target_id:
            await send_ws_to_user(target_id, {
                "type": "CALL_BUSY",
                "call_id": call_id,
                "message": "Người dùng đang có cuộc gọi khác.",
            })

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
