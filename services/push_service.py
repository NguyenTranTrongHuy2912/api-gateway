import asyncio
import json
import re
import urllib.request

import chat_pb2
from core.config import GRPC_TIMEOUT, log, mongo_db
from core.state import user_push_tokens


async def send_expo_push(target_user_ids: list[str], title: str, body: str, data: dict = None):
    """Gửi push notification qua Expo Push API (đọc token từ RAM và fallback từ MongoDB)."""
    if not target_user_ids:
        return

    token_set = set()
    missing_uids = []

    for uid in target_user_ids:
        if not uid:
            continue
        t = user_push_tokens.get(uid)
        if t and t.startswith("ExponentPushToken"):
            token_set.add(t)
        else:
            missing_uids.append(uid)

    if missing_uids and mongo_db is not None:
        try:
            docs = mongo_db["users"].find(
                {"_id": {"$in": missing_uids}, "push_token": {"$exists": True, "$ne": ""}},
                {"_id": 1, "push_token": 1},
            )
            for d in docs:
                t = d.get("push_token", "")
                if t.startswith("ExponentPushToken"):
                    user_push_tokens[d["_id"]] = t
                    token_set.add(t)
        except Exception as e:
            log.warning("Could not load push tokens from Mongo: %s", e)

    if not token_set:
        return

    messages = [
        {
            "to": token,
            "sound": "default",
            "title": title,
            "body": body,
            "data": data or {},
            "priority": "high",
            "channelId": "chat-messages",
        }
        for token in token_set
    ]

    try:
        req = urllib.request.Request(
            "https://exp.host/--/api/v2/push/send",
            data=json.dumps(messages).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Accept-Encoding": "gzip, deflate",
            },
            method="POST",
        )
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, lambda: urllib.request.urlopen(req, timeout=5).read())
    except Exception as e:
        log.warning("Failed to send Expo push notification: %s", e)


send_push_notification = send_expo_push


async def notify_new_message(room_id, sender_id, content, msg_type, stub, lookup_user_id=None):
    if stub is None:
        return
    try:
        rooms_resp = await stub.ListRooms(
            chat_pb2.ListRoomsRequest(user_id=lookup_user_id or sender_id),
            timeout=GRPC_TIMEOUT,
        )
        room = next((r for r in rooms_resp.rooms if r.room_id == room_id), None)
        if not room:
            return

        if sender_id == "hq_ai_bot":
            sender_name = "HQ AI 🤖"
        else:
            sender_member = next((m for m in room.members if m.user_id == sender_id), None)
            sender_name = (
                sender_member.display_name
                if sender_member and sender_member.display_name
                else ""
            )

        if room.type == chat_pb2.ROOM_TYPE_GROUP and room.name:
            title = f"{room.name} · {sender_name}" if sender_name else room.name
        else:
            title = sender_name or "Tin nhắn mới"

        body_text = re.sub(r"^🤖\s*\[HQ AI\]:\s*", "", content or "")
        if msg_type == "IMAGE":
            body_text = "Đã gửi một hình ảnh 📷"
        elif msg_type == "VIDEO":
            body_text = "Đã gửi một video 🎬"
        elif msg_type == "FILE":
            body_text = "Đã gửi một tài liệu 📎"

        target_ids = [uid for uid in room.member_ids if uid != sender_id and uid != "hq_ai_bot"]
        await send_expo_push(target_ids, title=title, body=body_text, data={"roomId": room_id, "type": "chat"})
    except Exception as e:
        log.warning("Error pushing new message notification: %s", e)
