import os
from datetime import datetime, timedelta, timezone
from typing import Optional

import jwt  # PyJWT (not used for Google verify here)
import requests
from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from db.database import get_db
from models.auth_identity import AuthIdentity
from models.user import User
from schemas.auth import GoogleLoginRequest
from auth.app_token import create_access_token
from auth.app_token import _get_secret as _app_secret


router = APIRouter(prefix="/auth/google", tags=["auth"])

JWT_ALG = "HS256"


def _fetch_google_userinfo_via_access_token(access_token: str) -> dict:
    resp = requests.get(
        "https://www.googleapis.com/oauth2/v3/userinfo",
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=5,
    )
    if resp.status_code != 200:
        raise HTTPException(status_code=401, detail="Invalid Google access token")
    return resp.json()  # expects keys: sub, email, email_verified, name, picture


def _fetch_google_userinfo_via_id_token(id_token: str) -> dict:
    # Lightweight verification via tokeninfo endpoint
    resp = requests.get(
        "https://oauth2.googleapis.com/tokeninfo",
        params={"id_token": id_token},
        timeout=5,
    )
    if resp.status_code != 200:
        raise HTTPException(status_code=401, detail="Invalid Google id_token")
    data = resp.json()
    # Normalize fields to match userinfo shape
    return {
        "sub": data.get("sub"),
        "email": data.get("email"),
        "email_verified": data.get("email_verified") in (True, "true", "1", 1),
    }


def _make_signup_token(sub: str, email: Optional[str]) -> str:
    payload = {
        "iss": "your-app",
        "sub": "google_signup",
        "provider": "google",
        "provider_user_id": str(sub),
        "email": email,
        "exp": datetime.now(tz=timezone.utc) + timedelta(minutes=10),
    }
    return jwt.encode(payload, _app_secret(), algorithm=JWT_ALG)


def _parse_signup_token(token: str) -> tuple[str, Optional[str]]:
    try:
        payload = jwt.decode(token, _app_secret(), algorithms=[JWT_ALG])
        if payload.get("sub") != "google_signup" or payload.get("provider") != "google":
            raise HTTPException(status_code=400, detail="Invalid signup token")
        return str(payload["provider_user_id"]), payload.get("email")
    except (jwt.ExpiredSignatureError, jwt.InvalidTokenError):
        raise HTTPException(status_code=400, detail="Invalid/expired signup token")


@router.post("/login")
def google_login(
    payload: Optional[GoogleLoginRequest] = None,
    authorization: Optional[str] = Header(default=None),
    require_signup: bool = Query(False, description="true면 최초 로그인시 409 + signup_token 반환"),
    db: Session = Depends(get_db),
):
    access_token: Optional[str] = None
    id_token: Optional[str] = None
    if authorization and authorization.startswith("Bearer "):
        access_token = authorization.split(" ", 1)[1]
    elif payload and payload.id_token:
        id_token = payload.id_token
    else:
        raise HTTPException(status_code=400, detail="Missing Bearer access token or id_token")

    info = (
        _fetch_google_userinfo_via_access_token(access_token)
        if access_token
        else _fetch_google_userinfo_via_id_token(id_token)  # type: ignore[arg-type]
    )

    sub = str(info.get("sub")) if info.get("sub") is not None else None
    email = info.get("email")
    email_lower = email.lower() if isinstance(email, str) else None

    if not sub:
        raise HTTPException(status_code=400, detail="Google user id not found in token")

    # 1) Already linked google identity?
    user = db.scalar(
        select(User)
        .join(AuthIdentity, AuthIdentity.user_id == User.id)
        .where((AuthIdentity.provider == "google") & (AuthIdentity.provider_user_id == sub))
    )
    if user:
        # backfill email if missing
        mapping = db.scalar(
            select(AuthIdentity).where(
                (AuthIdentity.provider == "google") & (AuthIdentity.provider_user_id == sub)
            )
        )
        if mapping and not mapping.email and email_lower:
            mapping.email = email_lower
            db.commit()
        return {"login": "ok", "user_id": str(user.id), "access_token": create_access_token(str(user.id))}

    # 2) Not linked yet: dedup by email across identities
    if email_lower:
        existing_user = db.scalar(
            select(User)
            .join(AuthIdentity, AuthIdentity.user_id == User.id)
            .where(AuthIdentity.email == email_lower)
        )
        if existing_user:
            # attach google identity to existing user
            db.add(
                AuthIdentity(
                    user_id=existing_user.id,
                    provider="google",
                    provider_user_id=sub,
                    email=email_lower,
                )
            )
            db.commit()
            return {"login": "ok", "user_id": str(existing_user.id), "access_token": create_access_token(str(existing_user.id))}

    # 3) First login: either return signup_required (if requested) or auto-create
    if require_signup:
        return JSONResponse(
            status_code=409,
            content={
                "signup_required": True,
                "signup_token": _make_signup_token(sub, email_lower),
            },
        )

    # default: auto-create
    user = User()
    db.add(user)
    db.flush()
    db.add(
        AuthIdentity(
            user_id=user.id,
            provider="google",
            provider_user_id=sub,
            email=email_lower,
        )
    )
    db.commit()
    db.refresh(user)
    return {"login": "ok", "user_id": str(user.id), "access_token": create_access_token(str(user.id))}


@router.post("/signup")
def google_signup(
    signup_token: Optional[str] = None,
    payload: Optional[GoogleLoginRequest] = None,
    authorization: Optional[str] = Header(default=None),
    db: Session = Depends(get_db),
):
    # Accept either signup_token (preferred) or id_token/access_token
    g_sub: Optional[str] = None
    g_email: Optional[str] = None
    if signup_token:
        g_sub, g_email = _parse_signup_token(signup_token)
    else:
        access_token: Optional[str] = None
        id_token: Optional[str] = None
        if authorization and authorization.startswith("Bearer "):
            access_token = authorization.split(" ", 1)[1]
        elif payload and payload.id_token:
            id_token = payload.id_token
        else:
            raise HTTPException(status_code=400, detail="Provide signup_token or id_token/Authorization")
        info = (
            _fetch_google_userinfo_via_access_token(access_token)
            if access_token
            else _fetch_google_userinfo_via_id_token(id_token)  # type: ignore[arg-type]
        )
        g_sub = str(info.get("sub")) if info.get("sub") is not None else None
        g_email = info.get("email")
        if not g_sub:
            raise HTTPException(status_code=400, detail="Google user id not found")

    # if exists → 409
    existing = db.scalar(
        select(User)
        .join(AuthIdentity, AuthIdentity.user_id == User.id)
        .where((AuthIdentity.provider == "google") & (AuthIdentity.provider_user_id == g_sub))
    )
    if existing:
        raise HTTPException(status_code=409, detail="User already exists")

    # Create user + mapping
    user = User()
    db.add(user)
    db.flush()
    db.add(
        AuthIdentity(
            user_id=user.id,
            provider="google",
            provider_user_id=g_sub,
            email=(g_email.lower() if isinstance(g_email, str) else None),
        )
    )
    db.commit()
    db.refresh(user)
    return {"signup": "ok", "user_id": str(user.id), "access_token": create_access_token(str(user.id))}
