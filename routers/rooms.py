from typing import Annotated, Literal, Optional

import grpc
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

import chat_pb2
from auth import get_current_user
from core.config import GRPC_TIMEOUT, ROOM_TYPE_FROM_API, to_http_error
from core.state import (
    find_hidden_ids,
    format_poll_response,
    pinned_proto_to_dict,
    poll_proto_to_dict,
    room_to_dict,
)

router = APIRouter(prefix="/api/v1/rooms", tags=["rooms"])


class CreateRoomBody(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    type: Literal["DIRECT", "GROUP"]
    name: str = Field(default="", max_length=50)
    member_ids: list[Annotated[str, Field(min_length=1, max_length=100)]] = Field(
        min_length=1, max_length=99
    )


class AddRoomMembersBody(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    member_ids: list[Annotated[str, Field(min_length=1, max_length=100)]] = Field(
        min_length=1, max_length=99
    )


class UpdateRoomNameBody(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=50)


class MarkReadBody(BaseModel):
    read_up_to_timestamp: int = Field(default=0, ge=0)


class PinMessageBody(BaseModel):
    message_id: str = Field(min_length=1, max_length=100)


class CreatePollBody(BaseModel):
    question: str = Field(min_length=1, max_length=500)
    options: list[str]
    is_multiple_choice: bool = False
    is_anonymous: bool = False


@router.get("")
async def list_rooms(
    request: Request,
    user_id: str = Depends(get_current_user),
):
    try:
        resp = await request.app.state.stub.ListRooms(
            chat_pb2.ListRoomsRequest(user_id=user_id), timeout=GRPC_TIMEOUT
        )
    except grpc.RpcError as e:
        raise to_http_error(e, expose_details=True)

    return {"rooms": [room_to_dict(r) for r in resp.rooms]}


@router.post("")
async def create_room(
    payload: CreateRoomBody,
    request: Request,
    user_id: str = Depends(get_current_user),
):
    if find_hidden_ids(payload.member_ids, hide_admins=False):
        raise HTTPException(status_code=400, detail="Có người dùng không khả dụng.")
    try:
        resp = await request.app.state.stub.CreateRoom(
            chat_pb2.CreateRoomRequest(
                creator_id=user_id,
                type=ROOM_TYPE_FROM_API[payload.type],
                name=payload.name,
                member_ids=payload.member_ids,
            ),
            timeout=GRPC_TIMEOUT,
        )
    except grpc.RpcError as e:
        raise to_http_error(e, expose_details=True)

    return room_to_dict(resp)


@router.post("/{room_id}/leave")
async def leave_room(
    room_id: str,
    request: Request,
    user_id: str = Depends(get_current_user),
):
    try:
        resp = await request.app.state.stub.LeaveRoom(
            chat_pb2.LeaveRoomRequest(user_id=user_id, room_id=room_id),
            timeout=GRPC_TIMEOUT,
        )
    except grpc.RpcError as e:
        raise to_http_error(e, expose_details=True)
    return {"ok": resp.is_success, "room_id": room_id, "message": resp.status_message}


@router.post("/{room_id}/members")
async def add_room_members(
    room_id: str,
    payload: AddRoomMembersBody,
    request: Request,
    user_id: str = Depends(get_current_user),
):
    if find_hidden_ids(payload.member_ids, hide_admins=False):
        raise HTTPException(status_code=400, detail="Có người dùng không khả dụng.")
    try:
        resp = await request.app.state.stub.AddRoomMembers(
            chat_pb2.AddRoomMembersRequest(
                user_id=user_id,
                room_id=room_id,
                member_ids=payload.member_ids,
            ),
            timeout=GRPC_TIMEOUT,
        )
    except grpc.RpcError as e:
        raise to_http_error(e, expose_details=True)
    return {
        "ok": True,
        "room_id": room_id,
        "added_count": resp.added_count,
        "room": room_to_dict(resp.room),
    }


@router.patch("/{room_id}/name")
async def update_room_name(
    room_id: str,
    payload: UpdateRoomNameBody,
    request: Request,
    user_id: str = Depends(get_current_user),
):
    try:
        resp = await request.app.state.stub.UpdateRoomName(
            chat_pb2.UpdateRoomNameRequest(user_id=user_id, room_id=room_id, name=payload.name),
            timeout=GRPC_TIMEOUT,
        )
    except grpc.RpcError as e:
        raise to_http_error(e, expose_details=True)
    return {
        "ok": True,
        "room_id": room_id,
        "new_name": resp.room.name,
        "room": room_to_dict(resp.room),
    }


@router.post("/{room_id}/read")
async def mark_room_read(
    room_id: str,
    request: Request,
    payload: Optional[MarkReadBody] = None,
    user_id: str = Depends(get_current_user),
):
    try:
        await request.app.state.stub.MarkRoomRead(
            chat_pb2.MarkRoomReadRequest(
                user_id=user_id,
                room_id=room_id,
                read_up_to_timestamp=payload.read_up_to_timestamp if payload else 0,
            ),
            timeout=GRPC_TIMEOUT,
        )
    except grpc.RpcError as e:
        raise to_http_error(e, expose_details=True)

    return {"ok": True}


@router.post("/{room_id}/polls")
async def create_poll(
    room_id: str,
    body: CreatePollBody,
    request: Request,
    user_id: str = Depends(get_current_user),
):
    """Tạo cuộc bình chọn mới trong phòng chat. Java ghi poll và tin nhắn cùng lúc."""
    try:
        resp = await request.app.state.stub.CreatePoll(
            chat_pb2.CreatePollRequest(
                user_id=user_id,
                room_id=room_id,
                question=body.question,
                options=body.options,
                is_multiple_choice=body.is_multiple_choice,
                is_anonymous=body.is_anonymous,
            ),
            timeout=GRPC_TIMEOUT,
        )
    except grpc.RpcError as e:
        raise to_http_error(e, expose_details=True)

    formatted = format_poll_response(poll_proto_to_dict(resp.poll))
    return {
        "ok": True,
        "poll_id": resp.poll.poll_id,
        "message_id": resp.poll.message_id,
        "poll": formatted,
    }


@router.post("/{room_id}/pin")
async def pin_message(
    room_id: str,
    body: PinMessageBody,
    request: Request,
    user_id: str = Depends(get_current_user),
):
    """Ghim tin nhắn quan trọng lên đầu phòng chat."""
    try:
        resp = await request.app.state.stub.PinMessage(
            chat_pb2.PinMessageRequest(user_id=user_id, room_id=room_id, message_id=body.message_id),
            timeout=GRPC_TIMEOUT,
        )
    except grpc.RpcError as e:
        raise to_http_error(e, expose_details=True)

    return {"ok": True, "room_id": room_id, "pinned_message": pinned_proto_to_dict(resp.pinned_message)}


@router.delete("/{room_id}/pin")
async def unpin_message(
    room_id: str,
    request: Request,
    user_id: str = Depends(get_current_user),
):
    """Bỏ ghim tin nhắn của phòng chat."""
    try:
        await request.app.state.stub.UnpinMessage(
            chat_pb2.UnpinMessageRequest(user_id=user_id, room_id=room_id),
            timeout=GRPC_TIMEOUT,
        )
    except grpc.RpcError as e:
        raise to_http_error(e, expose_details=True)

    return {"ok": True, "room_id": room_id, "pinned_message": None}
