import os
from datetime import datetime, timedelta, timezone
from typing import Optional, Tuple

import jwt
from fastapi import HTTPException


ALGO = "HS256"


def _get_secret() -> str:
    sec = os.getenv("APP_SECRET", "change-me-in-.env")
    if sec == "change-me-in-.env":
        # In production, never allow default secret
        if os.getenv("APP_ENV", "dev").lower() in ("prod", "production"):
            raise RuntimeError("APP_SECRET must be set in production")
    return sec


def create_access_token(user_id: str, ttl_minutes: int = 7 * 24 * 60) -> str:
    now = datetime.now(tz=timezone.utc)
    payload = {
        "iss": "medipairing",
        "sub": "access",
        "uid": str(user_id),
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=ttl_minutes)).timestamp()),
    }
    return jwt.encode(payload, _get_secret(), algorithm=ALGO)


def parse_access_token(token: str) -> str:
    try:
        payload = jwt.decode(token, _get_secret(), algorithms=[ALGO])
        if payload.get("sub") != "access" or payload.get("iss") != "medipairing":
            raise HTTPException(status_code=401, detail="Invalid token")
        uid = payload.get("uid")
        if not uid:
            raise HTTPException(status_code=401, detail="Invalid token payload")
        return str(uid)
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token expired")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="Invalid token")

