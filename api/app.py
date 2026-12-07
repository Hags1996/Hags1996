"""Инициализация FastAPI-приложения с GZip, ETag, CORS и централизованной обработкой ошибок."""
from contextlib import asynccontextmanager
import hashlib
import os

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

import db
from api.auth import router as auth_router
from api.routes.analytics import router as analytics_router
from api.routes.branches import router as branches_router
from api.routes.calendar import router as calendar_router
from api.routes.comments import router as comments_router
from api.routes.hr import router as hr_router
from api.routes.knowledge import router as knowledge_router
from api.routes.live import router as live_router
from api.routes.qr import router as qr_router
from core import (
    ConflictError,
    InviteInvalidError,
    NotFoundError,
    PermissionDeniedError,
    ValidationDomainError,
)


class ETagMiddleware(BaseHTTPMiddleware):
    """Лёгкий ETag для GET-ответов: экономия трафика на слабых мобильных устройствах."""

    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        if request.method != "GET" or response.status_code != 200:
            return response
        if "etag" in response.headers:
            return response
        body = b""
        async for chunk in response.body_iterator:
            body += chunk
        etag = f'W/"{hashlib.sha256(body).hexdigest()[:16]}"'
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers={"ETag": etag})
        headers = dict(response.headers)
        headers["ETag"] = etag
        headers.pop("content-length", None)
        return Response(
            content=body,
            status_code=response.status_code,
            headers=headers,
            media_type=response.media_type,
        )


@asynccontextmanager
async def lifespan(_app: FastAPI):
    raw_admin = os.getenv("FIRST_SUPERADMIN_ID", "").strip()
    admin_id = int(raw_admin) if raw_admin.isdigit() else 0
    await db.init_db(admin_id)
    yield


def create_app() -> FastAPI:
    application = FastAPI(
        title="Smena REST API",
        version="1.0.0",
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
        lifespan=lifespan,
    )

    cors_raw = os.getenv("CORS_ORIGINS", "").strip()
    cors_origins = [o.strip() for o in cors_raw.split(",") if o.strip()] if cors_raw else []
    if cors_origins:
        application.add_middleware(
            CORSMiddleware,
            allow_origins=cors_origins,
            allow_credentials=True,
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
            allow_headers=["Authorization", "Content-Type", "If-None-Match"],
        )

    application.add_middleware(ETagMiddleware)
    application.add_middleware(GZipMiddleware, minimum_size=512)

    @application.exception_handler(PermissionDeniedError)
    async def handle_forbidden(_req: Request, exc: PermissionDeniedError):
        return JSONResponse(status_code=403, content={"detail": str(exc)})

    @application.exception_handler(InviteInvalidError)
    async def handle_invite_invalid(_req: Request, exc: InviteInvalidError):
        return JSONResponse(status_code=403, content={"detail": str(exc)})

    @application.exception_handler(NotFoundError)
    async def handle_not_found(_req: Request, exc: NotFoundError):
        return JSONResponse(status_code=404, content={"detail": str(exc)})

    @application.exception_handler(ConflictError)
    async def handle_conflict(_req: Request, exc: ConflictError):
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @application.exception_handler(ValidationDomainError)
    async def handle_validation(_req: Request, exc: ValidationDomainError):
        return JSONResponse(status_code=422, content={"detail": str(exc)})

    @application.get("/health")
    async def health():
        return {"status": "ok"}

    for r in (
        auth_router,
        live_router,
        calendar_router,
        qr_router,
        branches_router,
        comments_router,
        hr_router,
        analytics_router,
        knowledge_router,
    ):
        application.include_router(r)

    return application


app = create_app()
