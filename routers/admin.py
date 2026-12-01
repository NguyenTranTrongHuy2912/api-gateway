import os
import re
from typing import Literal, Optional

import grpc
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

import chat_pb2
from auth import get_current_admin, set_user_role
from core.config import GRPC_TIMEOUT, log, mongo_db, to_http_error
from core.state import active_calls, active_user_connections, end_user_sessions
from vector_db import vector_db

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])


class SetUserRoleBody(BaseModel):
    role: Literal["ADMIN", "USER"]


class SetUserStatusBody(BaseModel):
    is_active: bool


class AdminRequestOtpBody(BaseModel):
    account: str
    display_name: Optional[str] = ""


class CreateUserAdminBody(BaseModel):
    account: str
    password: str
    display_name: str
    role: Literal["ADMIN", "USER"] = "USER"
    otp_code: str = Field(min_length=1, max_length=10)


@router.get("/stats")
async def get_admin_stats(
    request: Request,
    admin_id: str = Depends(get_current_admin),
):
    total_users = 0
    total_admins = 0
    total_active_users = 0
    total_rooms = 0
    total_messages = 0
    grpc_connected = False

    try:
        resp = await request.app.state.auth_stub.GetSystemStats(
            chat_pb2.GetSystemStatsRequest(), timeout=GRPC_TIMEOUT
        )
        total_users = resp.total_users
        total_admins = resp.total_admins
        total_active_users = resp.total_active_users
        total_rooms = resp.total_rooms
        total_messages = resp.total_messages
        grpc_connected = True
    except Exception as e:
        log.warning("GetSystemStats gRPC call failed, fallback to mongo: %s", e)
        if mongo_db is not None:
            try:
                total_users = mongo_db["users"].count_documents({})
                total_admins = mongo_db["users"].count_documents({"role": "ADMIN"})
                total_active_users = mongo_db["users"].count_documents({"is_active": True})
                total_rooms = mongo_db["rooms"].count_documents({})
                total_messages = mongo_db["messages"].count_documents({})
            except Exception as me:
                log.warning("Admin stats mongo count error: %s", me)

    gemini_configured = bool(
        os.getenv("GEMINI_API_KEY", "").strip() or os.getenv("GOOGLE_API_KEY", "").strip()
    )

    return {
        "database": "MongoDB Atlas Cloud",
        "status": "Online",
        "system_status": "Healthy" if grpc_connected else "Degraded (Fallback)",
        "total_users": total_users,
        "total_admins": total_admins,
        "total_active_users": total_active_users,
        "total_rooms": total_rooms,
        "total_messages": total_messages,
        "vector_indexed_messages": vector_db.count(),
        "online_users_count": len(active_user_connections),
        "active_calls_count": len(active_calls),
        "gemini_configured": gemini_configured,
        "grpc_connected": grpc_connected,
        "admin_id": admin_id,
        "system_role": "ADMIN",
    }


@router.get("/users")
async def get_admin_users(
    admin_id: str = Depends(get_current_admin),
    q: Optional[str] = Query(None),
    role: Optional[Literal["ADMIN", "USER"]] = Query(None),
    status_filter: Optional[Literal["active", "suspended"]] = Query(None, alias="status"),
):
    if mongo_db is None:
        return {"users": []}

    conditions = []
    if q and q.strip():
        search_term = re.escape(q.strip())
        conditions.append({
            "$or": [
                {"account": {"$regex": search_term, "$options": "i"}},
                {"display_name": {"$regex": search_term, "$options": "i"}},
            ]
        })
    if role:
        conditions.append({"role": role})
    if status_filter == "active":
        conditions.append({"is_active": True})
    elif status_filter == "suspended":
        conditions.append({"is_active": False})

    query = {"$and": conditions} if conditions else {}
    docs = mongo_db["users"].find(query, {"password_hash": 0}).sort("created_at", -1).limit(50)
    users_list = []
    for d in docs:
        uid = d.get("_id", "")
        users_list.append({
            "user_id": uid,
            "account": d.get("account", ""),
            "display_name": d.get("display_name", ""),
            "role": d.get("role", "USER"),
            "is_active": d.get("is_active", True),
            "avatar_url": d.get("avatar_url", ""),
            "created_at": d.get("created_at", 0),
            "is_online": uid in active_user_connections and len(active_user_connections[uid]) > 0,
        })

    return {"users": users_list}


@router.get("/rooms")
async def get_admin_rooms(
    admin_id: str = Depends(get_current_admin),
    q: Optional[str] = Query(None),
    room_type: Optional[Literal["DIRECT", "GROUP"]] = Query(None, alias="type"),
):
    """Giám sát phòng chat theo metadata (bảo vệ quyền riêng tư, không đọc nội dung tin nhắn)."""
    if mongo_db is None:
        return {"rooms": []}

    conditions = []
    if q and q.strip():
        search_term = re.escape(q.strip())
        conditions.append({"name": {"$regex": search_term, "$options": "i"}})
    if room_type:
        conditions.append({"type": room_type})

    query = {"$and": conditions} if conditions else {}
    docs = mongo_db["rooms"].find(
        query,
        {"_id": 1, "name": 1, "type": 1, "member_ids": 1, "last_message_at": 1, "created_at": 1},
    ).sort("last_message_at", -1).limit(50)

    rooms_list = []
    for d in docs:
        rooms_list.append({
            "room_id": str(d.get("_id", "")),
            "name": d.get("name") or "Trò chuyện trực tiếp",
            "type": d.get("type", "DIRECT"),
            "member_count": len(d.get("member_ids") or []),
            "last_message_at": d.get("last_message_at", 0),
            "created_at": d.get("created_at", 0),
        })

    return {"rooms": rooms_list}


@router.patch("/users/{target_user_id}/role")
async def update_user_role_admin(
    target_user_id: str,
    body: SetUserRoleBody,
    admin_id: str = Depends(get_current_admin),
):
    if body.role != "ADMIN":
        raise HTTPException(
            status_code=400,
            detail="Vì lý do an toàn và bảo mật hệ thống, tài khoản Quản trị viên (ADMIN) không thể bị hạ cấp xuống USER.",
        )

    set_user_role(target_user_id, "ADMIN")
    return {
        "ok": True,
        "user_id": target_user_id,
        "new_role": "ADMIN",
        "updated_by": admin_id,
    }


@router.patch("/users/{target_user_id}/status")
async def update_user_status_admin(
    target_user_id: str,
    body: SetUserStatusBody,
    request: Request,
    admin_id: str = Depends(get_current_admin),
):
    if target_user_id == admin_id and not body.is_active:
        raise HTTPException(status_code=400, detail="Không thể tự khóa tài khoản của chính mình.")

    try:
        await request.app.state.auth_stub.SetUserActive(
            chat_pb2.SetUserActiveRequest(user_id=target_user_id, is_active=body.is_active),
            timeout=GRPC_TIMEOUT,
        )
    except Exception as e:
        log.warning("SetUserActive gRPC call failed, fallback to mongo: %s", e)
        if mongo_db is not None:
            mongo_db["users"].update_one(
                {"_id": target_user_id},
                {"$set": {"is_active": body.is_active}},
            )

    if not body.is_active:
        end_user_sessions(target_user_id)

    return {
        "ok": True,
        "user_id": target_user_id,
        "is_active": body.is_active,
        "updated_by": admin_id,
    }


@router.post("/users/{target_user_id}/force-logout")
async def force_logout_user_admin(
    target_user_id: str,
    admin_id: str = Depends(get_current_admin),
):
    """Thu hồi toàn bộ token & ngắt kết nối realtime hiện tại của người dùng mà không khóa tài khoản."""
    if target_user_id == admin_id:
        raise HTTPException(status_code=400, detail="Không thể tự đăng xuất cưỡng bức chính mình.")

    end_user_sessions(target_user_id)
    return {
        "ok": True,
        "user_id": target_user_id,
        "message": "Đã thu hồi phiên đăng nhập và ngắt kết nối của tài khoản này.",
    }


@router.post("/request-otp")
async def admin_request_otp(
    payload: AdminRequestOtpBody,
    request: Request,
    admin_id: str = Depends(get_current_admin),
):
    account_clean = payload.account.strip().lower()
    if not account_clean or "@" not in account_clean:
        raise HTTPException(status_code=400, detail="Email tài khoản không hợp lệ.")

    try:
        resp = await request.app.state.auth_stub.RequestOtp(
            chat_pb2.RequestOtpRequest(
                account=account_clean,
                purpose=chat_pb2.OTP_PURPOSE_REGISTER,
            ),
            timeout=GRPC_TIMEOUT,
        )
    except grpc.RpcError as e:
        raise to_http_error(e, expose_details=True)

    return {
        "expires_in_seconds": resp.expires_in_seconds,
        "resend_after_seconds": resp.resend_after_seconds,
        "email": account_clean,
        "message": f"Mã xác thực OTP đã được gửi đến {account_clean}. Vui lòng kiểm tra hộp thư đến hoặc mục thư rác (Spam).",
    }


@router.post("/users")
async def create_user_admin(
    payload: CreateUserAdminBody,
    request: Request,
    admin_id: str = Depends(get_current_admin),
):
    account_clean = payload.account.lower().strip()
    otp_clean = payload.otp_code.strip()

    if not account_clean or "@" not in account_clean:
        raise HTTPException(status_code=400, detail="Email tài khoản không hợp lệ.")
    if not payload.password or len(payload.password) < 6:
        raise HTTPException(status_code=400, detail="Mật khẩu phải có ít nhất 6 ký tự.")
    if not otp_clean:
        raise HTTPException(status_code=400, detail="Vui lòng nhập mã xác thực OTP đã được gửi về email.")

    try:
        resp = await request.app.state.auth_stub.Register(
            chat_pb2.RegisterRequest(
                account=account_clean,
                password=payload.password,
                display_name=payload.display_name.strip(),
                otp_code=otp_clean,
            ),
            timeout=GRPC_TIMEOUT,
        )
        if payload.role == "ADMIN":
            set_user_role(resp.user_id, "ADMIN")
        return {
            "ok": True,
            "user_id": resp.user_id,
            "display_name": resp.display_name,
            "account": account_clean,
            "role": payload.role,
            "message": "Đã xác thực OTP và tạo tài khoản người dùng thành công!",
        }
    except grpc.RpcError as e:
        raise to_http_error(e, expose_details=True)


@router.delete("/users/{target_user_id}")
async def delete_user_admin(
    target_user_id: str,
    request: Request,
    admin_id: str = Depends(get_current_admin),
):
    if target_user_id == admin_id:
        raise HTTPException(status_code=400, detail="Không thể xóa tài khoản của chính mình.")

    try:
        await request.app.state.auth_stub.SetUserActive(
            chat_pb2.SetUserActiveRequest(user_id=target_user_id, is_active=False),
            timeout=GRPC_TIMEOUT,
        )
    except Exception as e:
        log.warning("SetUserActive gRPC call failed on delete, fallback to mongo: %s", e)
        if mongo_db is not None:
            mongo_db["users"].update_one(
                {"_id": target_user_id},
                {"$set": {"is_active": False}},
            )

    end_user_sessions(target_user_id)
    return {
        "ok": True,
        "user_id": target_user_id,
        "is_active": False,
        "message": "Đã khóa tài khoản an toàn qua hệ thống.",
    }
