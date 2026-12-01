import re
from typing import Optional

import grpc
from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator

import chat_pb2
from auth import get_current_user, get_user_role, revoke_user_tokens
from core.config import GRPC_TIMEOUT, log, make_vn_regex, mongo_db, to_http_error
from core.state import (
    active_user_connections,
    find_hidden_ids,
    find_related_ids,
    get_user_avatar_cached,
    set_user_avatar_cached,
    user_push_tokens,
)

router = APIRouter(prefix="/api/v1/users", tags=["users"])


class UpdateProfileBody(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    display_name: Optional[str] = Field(default=None, min_length=1, max_length=50)
    avatar_url: Optional[str] = Field(default=None, max_length=1000)

    @model_validator(mode="after")
    def _at_least_one(self):
        if self.display_name is None and self.avatar_url is None:
            raise ValueError("display_name or avatar_url is required")
        return self


class ChangePasswordLoggedInBody(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    current_password: str = Field(min_length=1, max_length=64)
    new_password: str = Field(min_length=6, max_length=64)


class RegisterPushTokenBody(BaseModel):
    push_token: str = Field(min_length=5, max_length=255)


@router.get("/me")
async def get_my_profile(
    user_id: str = Depends(get_current_user),
):
    role = get_user_role(user_id)
    if mongo_db is not None:
        try:
            u = mongo_db["users"].find_one({"_id": user_id}, {"role": 1, "display_name": 1, "account": 1})
            if u and "role" in u:
                role = u["role"]
        except Exception:
            pass
    return {
        "user_id": user_id,
        "role": role,
        "is_admin": role == "ADMIN",
    }


@router.get("/search")
async def search_users(
    request: Request,
    q: str = Query(default="", max_length=100),
    limit: int = Query(10, ge=1, le=20),
    user_id: str = Depends(get_current_user),
):
    q_clean = q.strip()
    if len(q_clean) < 2:
        return {"users": []}

    requester_role = get_user_role(user_id)
    users_list = []

    try:
        resp = await request.app.state.stub.SearchUsers(
            chat_pb2.SearchUsersRequest(requester_id=user_id, query=q_clean, limit=limit * 2),
            timeout=GRPC_TIMEOUT,
        )
        for u in resp.users:
            users_list.append({
                "user_id": u.user_id,
                "display_name": u.display_name,
                "email": u.email,
                "avatar_url": get_user_avatar_cached(u.user_id),
                "is_self": u.user_id == user_id,
            })
    except Exception as grpc_err:
        log.warning("gRPC SearchUsers call failed or timed out: %s", grpc_err)

    if not users_list and mongo_db is not None:
        try:
            vn_pat = make_vn_regex(q_clean)
            reg = re.compile(vn_pat, re.I)
            query_filter = {
                "is_active": {"$ne": False},
                "$or": [
                    {"account": reg},
                    {"display_name": reg},
                ],
            }
            if requester_role != "ADMIN":
                query_filter["role"] = {"$ne": "ADMIN"}

            cursor = mongo_db["users"].find(query_filter, {"password_hash": 0}).limit(limit)
            for doc in cursor:
                uid = doc["_id"]
                acc = doc.get("account", "")
                users_list.append({
                    "user_id": uid,
                    "display_name": doc.get("display_name", "") or acc.split("@")[0],
                    "email": acc,
                    "avatar_url": doc.get("avatar_url", ""),
                    "is_self": uid == user_id,
                })
        except Exception as mongo_err:
            log.error("Mongo search fallback error: %s", mongo_err)

    hidden_ids = find_hidden_ids(
        (u["user_id"] for u in users_list if not u.get("is_self")),
        hide_admins=requester_role != "ADMIN",
    )
    final_users = [u for u in users_list if u["user_id"] not in hidden_ids]

    return {"users": final_users[:limit]}


@router.get("/suggestions")
async def get_user_suggestions(
    request: Request,
    limit: int = Query(10, ge=1, le=20),
    user_id: str = Depends(get_current_user),
):
    """Gợi ý bạn bè phù hợp. Tuyệt đối ẩn danh tính và tài khoản Admin khỏi người dùng thường."""
    requester_role = get_user_role(user_id)
    users_list = []
    exclude_ids = find_related_ids(user_id)

    if mongo_db is not None:
        try:
            query = {
                "_id": {"$nin": [user_id, *exclude_ids]},
                "is_active": {"$ne": False},
            }
            if requester_role != "ADMIN":
                query["role"] = {"$ne": "ADMIN"}

            docs = mongo_db["users"].find(query, {"password_hash": 0}).limit(limit)
            for d in docs:
                acc = d.get("account", "")
                users_list.append({
                    "user_id": str(d.get("_id", "")),
                    "display_name": d.get("display_name", "") or acc.split("@")[0],
                    "email": acc,
                    "avatar_url": d.get("avatar_url", ""),
                })
            if users_list:
                return {"users": users_list}
        except Exception as e:
            log.warning("User suggestions from mongo error: %s", e)

    try:
        resp = await request.app.state.stub.SearchUsers(
            chat_pb2.SearchUsersRequest(requester_id=user_id, query="user", limit=limit * 2),
            timeout=GRPC_TIMEOUT,
        )
        hidden_ids = find_hidden_ids(
            (u.user_id for u in resp.users), hide_admins=requester_role != "ADMIN"
        )
        for u in resp.users:
            if u.user_id == user_id or u.user_id in hidden_ids or u.user_id in exclude_ids:
                continue
            users_list.append({
                "user_id": u.user_id,
                "display_name": u.display_name,
                "email": u.email,
                "avatar_url": get_user_avatar_cached(u.user_id),
            })
            if len(users_list) >= limit:
                break
    except Exception:
        pass

    return {"users": users_list}


@router.get("/online")
async def get_online_users(request: Request, user_id: str = Depends(get_current_user)):
    """Bảo mật quyền riêng tư: Chỉ trả về trạng thái của bạn bè đang Online, không để lộ tài khoản Admin hay người lạ."""
    try:
        resp = await request.app.state.stub.ListFriends(
            chat_pb2.ListFriendsReq(user_id=user_id),
            timeout=GRPC_TIMEOUT,
        )
        friend_ids = {f.user_id for f in resp.friends}
        return {"online_user_ids": [uid for uid in active_user_connections.keys() if uid in friend_ids]}
    except Exception:
        return {"online_user_ids": []}


@router.post("/push-token")
async def register_push_token(
    payload: RegisterPushTokenBody,
    user_id: str = Depends(get_current_user),
):
    user_push_tokens[user_id] = payload.push_token
    if mongo_db is not None:
        try:
            mongo_db["users"].update_one(
                {"_id": user_id},
                {"$set": {"push_token": payload.push_token}},
            )
        except Exception as e:
            log.warning("Could not save push token to Mongo: %s", e)
    log.info("Registered push token for user %s: %s", user_id, payload.push_token)
    return {"ok": True}


@router.put("/profile")
async def update_profile(
    payload: UpdateProfileBody,
    request: Request,
    user_id: str = Depends(get_current_user),
):
    try:
        resp = await request.app.state.auth_stub.UpdateProfile(
            chat_pb2.UpdateProfileRequest(
                user_id=user_id,
                display_name=payload.display_name or "",
                avatar_url=payload.avatar_url or "",
            ),
            timeout=GRPC_TIMEOUT,
        )
    except grpc.RpcError as e:
        raise to_http_error(e, expose_details=True)
    if resp.avatar_url:
        set_user_avatar_cached(user_id, resp.avatar_url)
    return {
        "ok": resp.is_success,
        "display_name": resp.display_name,
        "avatar_url": resp.avatar_url,
    }


@router.post("/change-password")
async def change_password_logged_in(
    payload: ChangePasswordLoggedInBody,
    request: Request,
    user_id: str = Depends(get_current_user),
):
    try:
        resp = await request.app.state.auth_stub.ChangePasswordLoggedIn(
            chat_pb2.ChangePasswordLoggedInRequest(
                user_id=user_id,
                current_password=payload.current_password,
                new_password=payload.new_password,
            ),
            timeout=GRPC_TIMEOUT,
        )
    except grpc.RpcError as e:
        raise to_http_error(e, expose_details=True)
    revoke_user_tokens(user_id)
    return {"ok": resp.is_success, "message": resp.status_message}
