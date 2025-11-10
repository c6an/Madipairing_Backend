import os
from datetime import datetime, timedelta, timezone
from typing import Optional, Tuple

import jwt
from fastapi import HTTPException


ALGO = "HS256"

# Cache the resolved secret within process lifetime to keep tokens stable
_SECRET_CACHE: Optional[bytes] = None


def _get_secret() -> bytes:
    """Return the application secret for JWT signing/verification.

    Priority:
      1) APP_SECRET from environment (utf-8 encoded)
      2) Auto-generate a strong random 32-byte secret (os.urandom)

    The generated secret is cached for the process lifetime so tokens
    remain valid until the process restarts.
    """
    global _SECRET_CACHE
    if _SECRET_CACHE is not None:
        return _SECRET_CACHE
    sec = os.getenv("APP_SECRET")
    if sec:
        _SECRET_CACHE = sec.encode("utf-8")
    else:
        _SECRET_CACHE = os.urandom(32)
    return _SECRET_CACHE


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
