import logging
import os
import re
import unicodedata

from dotenv import load_dotenv
import grpc
from fastapi import HTTPException
from pymongo import MongoClient
from slowapi import Limiter
from slowapi.util import get_remote_address

import chat_pb2

load_dotenv(override=False)

log = logging.getLogger("gateway")

# Backend gRPC address & timeout
JAVA_GRPC_TARGET = os.getenv("JAVA_GRPC_TARGET", "localhost:50051")
GRPC_TIMEOUT = float(os.getenv("GRPC_TIMEOUT", "15.0"))

# Cloudinary configuration
CLOUDINARY_CLOUD_NAME = os.getenv("CLOUDINARY_CLOUD_NAME", "")
CLOUDINARY_API_KEY = os.getenv("CLOUDINARY_API_KEY", "")
CLOUDINARY_API_SECRET = os.getenv("CLOUDINARY_API_SECRET", "")
CLOUDINARY_FOLDER = os.getenv("CLOUDINARY_FOLDER", "chatapp").strip("/")
IMAGE_INCOMING_TRANSFORMATION = "c_limit,w_1600,h_1600"

# LiveKit (media cuộc gọi). Đặt trong biến môi trường của gateway, KHÔNG đưa vào app.
LIVEKIT_URL = os.getenv("LIVEKIT_URL", "").strip()  # ví dụ wss://ten-du-an.livekit.cloud
LIVEKIT_API_KEY = os.getenv("LIVEKIT_API_KEY", "").strip()
LIVEKIT_API_SECRET = os.getenv("LIVEKIT_API_SECRET", "").strip()
LIVEKIT_TOKEN_TTL_SECONDS = int(os.getenv("LIVEKIT_TOKEN_TTL_SECONDS", "7200"))

# MongoDB connection (used for admin, extra metadata, and resilient fallback)
MONGO_URI = os.getenv("MONGO_URI", "").strip()
MONGO_DB_NAME = os.getenv("MONGO_DB_NAME", "chat_db")
mongo_db = None
if MONGO_URI:
    try:
        mongo_client = MongoClient(MONGO_URI, serverSelectionTimeoutMS=5000)
        mongo_db = mongo_client[MONGO_DB_NAME]
        log.info("Admin MongoDB connected successfully")
    except Exception as e:
        log.warning("Admin MongoDB connection error: %s", e)

# Rate Limiter
limiter = Limiter(key_func=get_remote_address)

# Constants
FRIENDSHIP_COLLECTION = "friendships"
FRIEND_REQUEST_COLLECTION = "friend_requests"
MAX_CONTENT_LEN = 2000

HTTP_BY_GRPC = {
    grpc.StatusCode.INVALID_ARGUMENT: 400,
    grpc.StatusCode.UNAUTHENTICATED: 401,
    grpc.StatusCode.PERMISSION_DENIED: 403,
    grpc.StatusCode.NOT_FOUND: 404,
    grpc.StatusCode.ALREADY_EXISTS: 409,
    grpc.StatusCode.FAILED_PRECONDITION: 400,
    grpc.StatusCode.ABORTED: 409,
    grpc.StatusCode.RESOURCE_EXHAUSTED: 429,
    grpc.StatusCode.UNAVAILABLE: 503,
    grpc.StatusCode.DEADLINE_EXCEEDED: 504,
}

DETAIL_BY_STATUS = {
    401: "Unauthenticated",
    403: "Forbidden",
    404: "Not found",
    409: "Conflict",
    429: "Too many requests",
    503: "Chat backend is unavailable",
    504: "Chat backend timed out",
}

ROOM_TYPE_TO_API = {
    chat_pb2.ROOM_TYPE_DIRECT: "DIRECT",
    chat_pb2.ROOM_TYPE_GROUP: "GROUP",
}
ROOM_TYPE_FROM_API = {
    "DIRECT": chat_pb2.ROOM_TYPE_DIRECT,
    "GROUP": chat_pb2.ROOM_TYPE_GROUP,
}
MESSAGE_TYPE_TO_API = {
    chat_pb2.MESSAGE_TYPE_TEXT: "TEXT",
    chat_pb2.MESSAGE_TYPE_IMAGE: "IMAGE",
    chat_pb2.MESSAGE_TYPE_VIDEO: "VIDEO",
}


def to_http_error(e: grpc.RpcError, expose_details: bool = False) -> HTTPException:
    code = e.code()
    status_code = HTTP_BY_GRPC.get(code, 500)
    log.warning("gRPC call failed: %s - %s", code, e.details())

    if status_code == 400:
        detail = e.details() or "Invalid request"
    elif expose_details and status_code in (401, 403, 404, 409, 429):
        detail = e.details() or DETAIL_BY_STATUS.get(status_code, "Error")
    else:
        detail = DETAIL_BY_STATUS.get(status_code, "Internal gateway error")
    return HTTPException(status_code=status_code, detail=detail)


def normalize_vn(text: str) -> str:
    """Chuyển tiếng Việt có dấu về không dấu để so khớp linh hoạt."""
    text = text.lower().replace("đ", "d")
    nfkd = unicodedata.normalize("NFKD", text)
    return "".join(c for c in nfkd if not unicodedata.combining(c)).strip()


_VN_VOWEL_GROUPS = {
    "a": "[aàáảãạăằắẳẵặâầấẩẫậ]",
    "e": "[eèéẻẽẹêềếểễệ]",
    "i": "[iìíỉĩị]",
    "o": "[oòóỏõọôồốổỗộơờớởỡợ]",
    "u": "[uùúủũụưừứửữự]",
    "y": "[yỳýỷỹỵ]",
    "d": "[dđ]",
}
_CHAR_TO_VN_GROUP = {
    _c: _pat for _pat in _VN_VOWEL_GROUPS.values() for _c in _pat[1:-1]
}


def make_vn_regex(s: str) -> str:
    pattern = ""
    for char in s.lower():
        if char in _CHAR_TO_VN_GROUP:
            pattern += _CHAR_TO_VN_GROUP[char]
        elif char in ".^$*+?()[{\\|":
            pattern += "\\" + char
        else:
            pattern += char
    return pattern


def is_own_image_url(url: str) -> bool:
    """Chỉ chấp nhận file media (ảnh, video, tài liệu raw) nằm trong đúng tài khoản + thư mục Cloudinary của mình."""
    if not CLOUDINARY_CLOUD_NAME or not url:
        return False
    pattern = (
        rf"^https://res\.cloudinary\.com/{re.escape(CLOUDINARY_CLOUD_NAME)}/(?:image|video|raw)/upload/"
        rf"(?:v\d+/)?{re.escape(CLOUDINARY_FOLDER)}/[A-Za-z0-9_-]+\.[A-Za-z0-9]+$"
    )
    return re.match(pattern, url) is not None
