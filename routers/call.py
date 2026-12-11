import time

import jwt
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from auth import get_current_user
from core.config import (
    LIVEKIT_API_KEY,
    LIVEKIT_API_SECRET,
    LIVEKIT_TOKEN_TTL_SECONDS,
    LIVEKIT_URL,
    limiter,
)
from core.state import active_calls

router = APIRouter(prefix="/api/v1/calls", tags=["calls"])


class LiveKitTokenBody(BaseModel):
    call_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")


@router.post("/livekit-token")
@limiter.limit("30/minute")
async def create_livekit_token(
    request: Request,
    body: LiveKitTokenBody,
    user_id: str = Depends(get_current_user),
):
    """Cấp token vào phòng LiveKit của một cuộc gọi.

    Chỉ người đã thật sự tham gia cuộc gọi (người gọi, hoặc người đã bấm nhận) mới có token.
    API secret chỉ nằm ở gateway.
    """
    if not (LIVEKIT_URL and LIVEKIT_API_KEY and LIVEKIT_API_SECRET):
        raise HTTPException(status_code=503, detail="Dịch vụ cuộc gọi chưa được cấu hình.")

    call = active_calls.get(body.call_id)
    if not call or user_id not in call.get("joined", ()):
        raise HTTPException(status_code=403, detail="Bạn không tham gia cuộc gọi này.")

    room_name = f"call_{body.call_id}"
    now = int(time.time())
    can_publish_video = call.get("call_type") == "video"
    claims = {
        "iss": LIVEKIT_API_KEY,
        "sub": user_id,
        "name": call.get("names", {}).get(user_id, ""),
        "iat": now,
        "nbf": now - 5,
        "exp": now + LIVEKIT_TOKEN_TTL_SECONDS,
        "video": {
            "roomJoin": True,
            "room": room_name,
            "canPublish": True,
            "canSubscribe": True,
            "canPublishData": False,
            "canPublishSources": ["microphone", "camera"] if can_publish_video else ["microphone"],
        },
    }
    token = jwt.encode(claims, LIVEKIT_API_SECRET, algorithm="HS256")
    return {"url": LIVEKIT_URL, "token": token, "room_name": room_name, "identity": user_id}
