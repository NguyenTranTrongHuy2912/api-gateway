import os
from contextlib import asynccontextmanager

import grpc
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from slowapi.errors import RateLimitExceeded

import chat_pb2_grpc
from core.config import JAVA_GRPC_TARGET, limiter
from core.state import active_calls, active_user_connections  # backward-compat re-export
from routers import admin, ai, auth, call, chat, friends, rooms, users, ws
from services.call_service import handle_call_signal  # backward-compat re-export


@asynccontextmanager
async def lifespan(app: FastAPI):
    if JAVA_GRPC_TARGET.endswith(":443"):
        channel = grpc.aio.secure_channel(JAVA_GRPC_TARGET, grpc.ssl_channel_credentials())
    else:
        channel = grpc.aio.insecure_channel(JAVA_GRPC_TARGET)
    app.state.stub = chat_pb2_grpc.ChatServiceStub(channel)
    app.state.auth_stub = chat_pb2_grpc.AuthServiceStub(channel)
    try:
        yield
    finally:
        await channel.close()


app = FastAPI(
    title="FastAPI gRPC Gateway",
    description="API Gateway bridging the mobile client and the Java gRPC backend",
    lifespan=lifespan,
)

app.state.limiter = limiter


@app.exception_handler(RateLimitExceeded)
async def rate_limit_handler(request: Request, exc: RateLimitExceeded):
    return JSONResponse(
        status_code=429,
        content={"detail": "Bạn gửi quá nhiều yêu cầu. Vui lòng thử lại sau 1 phút."},
    )


ALLOWED_ORIGINS = [
    orig.strip()
    for orig in os.getenv("ALLOWED_ORIGINS", "").split(",")
    if orig.strip()
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS if ALLOWED_ORIGINS else ["*"],
    allow_credentials=bool(ALLOWED_ORIGINS),
    allow_methods=["*"],
    allow_headers=["*"],
)

# Mount modular routers
app.include_router(auth.router)
app.include_router(users.router)
app.include_router(admin.router)
app.include_router(friends.router)
app.include_router(rooms.router)
app.include_router(chat.router)
app.include_router(ai.router)
app.include_router(call.router)
app.include_router(ws.router)


@app.get("/")
async def root():
    return {
        "system": "FastAPI gRPC Gateway",
        "status": "Running",
        "docs_url": "/docs",
        "version": "2.2.0",
    }


@app.get("/api/v1/version")
async def get_app_version():
    """Kiểm tra phiên bản triển khai hiện tại của API Gateway."""
    return {
        "version": "2.2.0",
        "service": "api-gateway",
        "call_signaling": "v3_livekit",
        "notes_broadcast": "v2_live",
        "ai_assistant": "gemini_2_5",
        "architecture": "modular_routers",
    }


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
