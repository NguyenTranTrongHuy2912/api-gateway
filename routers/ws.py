import asyncio
import json
import time

import grpc
from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect, status

import chat_pb2
from auth import decode_token
from core.config import MESSAGE_TYPE_TO_API, log, mongo_db
from core.state import (
    active_calls,
    active_user_connections,
    active_user_notes,
    broadcast_ws_event,
    pending_call_offers,
    translate_action_event,
    user_last_seen,
)
from services.call_service import handle_call_signal

router = APIRouter(tags=["websocket"])


@router.websocket("/api/v1/ws")
async def chat_websocket(websocket: WebSocket, token: str = Query(default="")):
    user_id = decode_token(token)
    if not user_id:
        log.warning("WebSocket rejected: missing or invalid token")
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    await websocket.accept()
    log.info("WebSocket client connected: user_id=%s", user_id)

    is_first = (user_id not in active_user_connections) or (len(active_user_connections[user_id]) == 0)
    if user_id not in active_user_connections:
        active_user_connections[user_id] = set()
    active_user_connections[user_id].add(websocket)

    # Gửi danh sách bạn bè đang online
    friend_ids = set()
    try:
        f_resp = await websocket.app.state.stub.ListFriends(
            chat_pb2.ListFriendsReq(user_id=user_id), timeout=3.0
        )
        friend_ids = {f.user_id for f in f_resp.friends}
    except Exception:
        pass
    online_friends = [uid for uid in active_user_connections.keys() if uid in friend_ids]
    try:
        await websocket.send_json({
            "type": "INITIAL_PRESENCE",
            "online_user_ids": online_friends,
        })
    except Exception:
        pass

    # Gửi danh sách ghi chú suy nghĩ (Thought Notes) còn hiệu lực
    now_ms = int(time.time() * 1000)
    for uid in list(active_user_notes.keys()):
        if active_user_notes[uid].get("expires_at", 0) <= now_ms:
            del active_user_notes[uid]
    try:
        await websocket.send_json({
            "type": "INITIAL_NOTES",
            "notes": list(active_user_notes.values()),
        })
    except Exception:
        pass

    # Chuyển tiếp ngay cuộc gọi đang chờ nếu có người đang gọi lúc user offline
    if user_id in pending_call_offers:
        p_call_id = pending_call_offers.pop(user_id, None)
        p_call = active_calls.get(p_call_id)
        if p_call and p_call.get("status") == "ringing" and (time.time() - p_call.get("created_at", 0) < 45):
            try:
                await websocket.send_json({
                    "type": "CALL_OFFER",
                    "call_id": p_call_id,
                    "caller_id": p_call["caller_id"],
                    "caller_name": p_call["caller_name"],
                    "caller_avatar": p_call["caller_avatar"],
                    "receiver_id": user_id,
                    "room_id": p_call["room_id"],
                    "call_type": p_call["call_type"],
                    "sdp": p_call.get("sdp"),
                    "timestamp": int(p_call["created_at"] * 1000),
                })
            except Exception:
                pass

    if is_first:
        asyncio.create_task(broadcast_ws_event({
            "type": "USER_PRESENCE",
            "user_id": user_id,
            "is_online": True,
            "timestamp": int(time.time() * 1000),
        }))

    grpc_req = chat_pb2.StreamEventsRequest(user_id=user_id)
    stub = websocket.app.state.stub
    stream = stub.SubscribeEvents(grpc_req)

    async def forward_grpc_to_ws():
        ended_by_cancel = False
        try:
            async for event in stream:
                action_payload = translate_action_event(event)
                if action_payload is not None:
                    await websocket.send_json(action_payload)
                    continue
                event_type_name = "UNKNOWN"
                if event.event_type == chat_pb2.EVENT_NEW_MESSAGE:
                    event_type_name = "NEW_MESSAGE"
                elif event.event_type == chat_pb2.EVENT_ROOM_UPDATED:
                    event_type_name = "ROOM_UPDATED"
                elif event.event_type == chat_pb2.EVENT_READ_RECEIPT:
                    event_type_name = "READ_RECEIPT"
                elif event.event_type == chat_pb2.EVENT_FRIEND_REQUEST:
                    event_type_name = "FRIEND_REQUEST"
                elif event.event_type == chat_pb2.EVENT_FRIEND_ACCEPTED:
                    event_type_name = "FRIEND_ACCEPTED"

                payload = {
                    "type": event_type_name,
                    "timestamp": event.timestamp,
                }
                if event.event_type == chat_pb2.EVENT_NEW_MESSAGE:
                    msg_obj = {
                        "message_id": event.message.message_id,
                        "room_id": event.message.room_id,
                        "sender_id": event.message.sender_id,
                        "content": event.message.content,
                        "timestamp": event.message.timestamp,
                        "type": MESSAGE_TYPE_TO_API.get(event.message.type, "TEXT"),
                        "media_url": event.message.media_url,
                        "media_width": event.message.media_width,
                        "media_height": event.message.media_height,
                        "media_duration_ms": event.message.media_duration_ms,
                    }
                    if getattr(event.message, "reply_to", None):
                        msg_obj["reply_to"] = event.message.reply_to
                    if getattr(event.message, "file_name", None):
                        msg_obj["file_name"] = event.message.file_name
                        msg_obj["file_size"] = getattr(event.message, "file_size", 0)
                    if getattr(event.message, "poll_id", None):
                        msg_obj["poll_id"] = event.message.poll_id
                    if getattr(event.message, "is_forwarded", False):
                        msg_obj["is_forwarded"] = True
                    if getattr(event.message, "is_edited", False):
                        msg_obj["is_edited"] = True
                        msg_obj["edited_at"] = getattr(event.message, "edited_at", 0)

                    if not msg_obj.get("reply_to") and not msg_obj.get("file_name") and mongo_db is not None:
                        try:
                            extra_doc = mongo_db["messages"].find_one(
                                {"_id": event.message.message_id},
                                {"reply_to": 1, "file_name": 1, "file_size": 1, "poll_id": 1, "is_forwarded": 1},
                            )
                            if extra_doc:
                                if extra_doc.get("reply_to"):
                                    msg_obj["reply_to"] = extra_doc["reply_to"]
                                if extra_doc.get("file_name"):
                                    msg_obj["file_name"] = extra_doc["file_name"]
                                    msg_obj["file_size"] = extra_doc.get("file_size", 0)
                                if extra_doc.get("poll_id"):
                                    msg_obj["poll_id"] = extra_doc["poll_id"]
                                if extra_doc.get("is_forwarded"):
                                    msg_obj["is_forwarded"] = True
                        except Exception:
                            pass
                    payload["message"] = msg_obj
                elif event.event_type == chat_pb2.EVENT_FRIEND_REQUEST:
                    payload["friend_request"] = {
                        "request_id": event.friend_request.request_id,
                        "sender_id": event.friend_request.sender_id,
                        "sender_name": event.friend_request.sender_name,
                        "sender_email": event.friend_request.sender_email,
                        "created_at": event.friend_request.created_at,
                    }
                elif event.event_type == chat_pb2.EVENT_FRIEND_ACCEPTED:
                    payload["user_id"] = event.user_id
                elif event.event_type == chat_pb2.EVENT_ROOM_UPDATED:
                    payload["room_id"] = event.room.room_id
                elif event.event_type == chat_pb2.EVENT_READ_RECEIPT:
                    payload["user_id"] = event.user_id
                    payload["room_id"] = event.room.room_id
                await websocket.send_json(payload)
        except asyncio.CancelledError:
            ended_by_cancel = True
        except grpc.RpcError as e:
            if e.code() != grpc.StatusCode.CANCELLED:
                log.warning("gRPC stream error for user %s: %s", user_id, e)
        except Exception as e:
            log.warning("Stream exception for user %s: %s", user_id, e)
        finally:
            if not ended_by_cancel:
                log.info("Event stream ended for user %s, closing WebSocket", user_id)
                try:
                    await websocket.close(code=1011)
                except Exception:
                    pass

    forward_task = asyncio.create_task(forward_grpc_to_ws())

    try:
        while True:
            text = await websocket.receive_text()
            if text == "ping":
                await websocket.send_text("pong")
                continue
            try:
                msg_data = json.loads(text)
                if isinstance(msg_data, dict) and (
                    msg_data.get("type", "").startswith("CALL_")
                    or msg_data.get("type") in ("ICE_CANDIDATE", "USER_NOTE_BROADCAST")
                ):
                    await handle_call_signal(websocket, user_id, msg_data, stub)
            except Exception as e:
                log.debug("WS incoming parse error: %s", e)
    except WebSocketDisconnect:
        log.info("WebSocket disconnected: user_id=%s", user_id)
    except Exception as e:
        log.debug("WebSocket exception for user %s: %s", user_id, e)
    finally:
        forward_task.cancel()
        stream.cancel()
        if user_id in active_user_connections:
            active_user_connections[user_id].discard(websocket)
            if len(active_user_connections[user_id]) == 0:
                del active_user_connections[user_id]
                now_ms = int(time.time() * 1000)
                user_last_seen[user_id] = now_ms
                asyncio.create_task(broadcast_ws_event({
                    "type": "USER_PRESENCE",
                    "user_id": user_id,
                    "is_online": False,
                    "last_seen": now_ms,
                    "timestamp": now_ms,
                }))
