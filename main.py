#!/usr/bin/env python
import os
from fastapi import FastAPI, Depends
from dotenv import load_dotenv
from auth.kakao import router as kakao_router
from auth.google import router as google_router
from routes.pills import router as pills_router
from routes.interactions import router as interactions_router
from routes.me_pills import router as me_pills_router
from routes.drb_easy import router as drb_router
from routes.user import router as user_router
from routes.search import router as search_router
from fastapi.openapi.docs import get_swagger_ui_html, get_redoc_html
from fastapi.responses import JSONResponse
from auth.docs_guard import require_docs_basic

load_dotenv()

# Conditionally disable docs/openapi in production
APP_ENV = os.getenv("APP_ENV", "dev").lower()
# Default to disabled; require explicit ENABLE_DOCS=true to enable
enable_docs = os.getenv("ENABLE_DOCS", "false").lower() in ("1", "true", "yes")
guard_enabled = bool(os.getenv("DOCS_USER") and os.getenv("DOCS_PASSWORD"))
docs_public = enable_docs and not guard_enabled

app = FastAPI(
    docs_url=("/docs" if docs_public else None),
    redoc_url=("/redoc" if docs_public else None),
    openapi_url=("/openapi.json" if docs_public else None),
)
app.include_router(kakao_router)
app.include_router(google_router)
app.include_router(pills_router)
app.include_router(interactions_router)
app.include_router(me_pills_router)
app.include_router(drb_router)
app.include_router(user_router)
app.include_router(search_router)
# Legacy /login removed. Use /auth/kakao/* endpoints instead.

# Lightweight health endpoint for load balancers
@app.get("/healthz")
def healthz():
    return {"status": "ok"}

# Guarded docs (Basic Auth) if credentials provided and docs enabled
if enable_docs and guard_enabled:
    @app.get("/openapi.json")
    def openapi_json(_: None = Depends(require_docs_basic)):
        return JSONResponse(app.openapi())

    @app.get("/docs")
    def swagger(_: None = Depends(require_docs_basic)):
        return get_swagger_ui_html(openapi_url="/openapi.json", title="API docs")

    @app.get("/redoc")
    def redoc(_: None = Depends(require_docs_basic)):
        return get_redoc_html(openapi_url="/openapi.json", title="API docs")
