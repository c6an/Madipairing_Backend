# auth/kakao.py
import os, requests
from datetime import datetime, timedelta, timezone
from fastapi import APIRouter, Depends, HTTPException, Header, Query
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session
from sqlalchemy import select
import jwt  # PyJWT
from models.user import User
from models.auth_identity import AuthIdentity
from db.database import get_db
from schemas.auth import SignupRequest
from auth.app_token import create_access_token
from auth.app_token import _get_secret as _app_secret

router = APIRouter(prefix="/auth/kakao", tags=["auth"])

JWT_ALG = "HS256"

def verify_kakao_token(access_token: str) -> dict:
    resp = requests.get(
        "https://kapi.kakao.com/v2/user/me",
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=5,
    )
    if resp.status_code != 200:
        raise HTTPException(status_code=401, detail="Invalid Kakao token")
    return resp.json()

def make_signup_token(provider_user_id: str) -> str:
    payload = {
        "iss": "your-app",
        "sub": "kakao_signup",
        "provider": "kakao",
        "provider_user_id": str(provider_user_id),
        "exp": datetime.now(tz=timezone.utc) + timedelta(minutes=10),
    }
    return jwt.encode(payload, _app_secret(), algorithm=JWT_ALG)

def parse_signup_token(token: str) -> str:
    try:
        payload = jwt.decode(token, _app_secret(), algorithms=[JWT_ALG])
        if payload.get("sub") != "kakao_signup" or payload.get("provider") != "kakao":
            raise HTTPException(status_code=400, detail="Invalid signup token")
        return payload["provider_user_id"]
    except (jwt.ExpiredSignatureError, jwt.InvalidTokenError):
        raise HTTPException(status_code=400, detail="Invalid/expired signup token")

@router.post("/login")
def kakao_login(
    authorization: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=400, detail="Missing Bearer token")
    access_token = authorization.split(" ", 1)[1]

    kuser = verify_kakao_token(access_token)
    kakao_id = str(kuser["id"])
    kakao_email = None
    try:
        kakao_email = (
            kuser.get("kakao_account", {}).get("email") if isinstance(kuser, dict) else None
        )
    except Exception:
        kakao_email = None
    kakao_email_lower = kakao_email.lower() if isinstance(kakao_email, str) else None

    # Look up by provider mapping (new schema)
    user = db.scalar(
        select(User)
        .join(AuthIdentity, AuthIdentity.user_id == User.id)
        .where((AuthIdentity.provider == "kakao") & (AuthIdentity.provider_user_id == kakao_id))
    )
    if user:
        # Backfill email on mapping if missing
        mapping = db.scalar(
            select(AuthIdentity).where(
                (AuthIdentity.provider == "kakao") & (AuthIdentity.provider_user_id == kakao_id)
            )
        )
        if mapping and not mapping.email and kakao_email_lower:
            mapping.email = kakao_email_lower
            db.commit()
        return {"login": "ok", "user_id": str(user.id), "access_token": create_access_token(str(user.id))}

    # Try dedup by email if we have one (link to existing user)
    if kakao_email_lower:
        existing_user = db.scalar(
            select(User)
            .join(AuthIdentity, AuthIdentity.user_id == User.id)
            .where(AuthIdentity.email == kakao_email_lower)
        )
        if existing_user:
            db.add(
                AuthIdentity(
                    user_id=existing_user.id,
                    provider="kakao",
                    provider_user_id=kakao_id,
                    email=kakao_email_lower,
                )
            )
            db.commit()
            return {"login": "ok", "user_id": str(existing_user.id), "access_token": create_access_token(str(existing_user.id))}

    # New user: require explicit signup
    return JSONResponse(
        status_code=409,
        content={
            "signup_required": True,
            "signup_token": make_signup_token(kakao_id),
        },
    )

@router.post("/signup")
def kakao_signup(
    payload: SignupRequest | None = None,
    signup_token: str | None = Query(default=None),
    db: Session = Depends(get_db),
):
    token = None
    if payload and getattr(payload, "signup_token", None):
        token = payload.signup_token
    elif signup_token:
        token = signup_token
    else:
        raise HTTPException(status_code=400, detail="signup_token required")

    kakao_id = parse_signup_token(token)

    # 중복 방지: 새 스키마와 레거시 스키마 모두 확인
    existing = db.scalar(
        select(User)
        .join(AuthIdentity, AuthIdentity.user_id == User.id)
        .where((AuthIdentity.provider == "kakao") & (AuthIdentity.provider_user_id == kakao_id))
    )
    if existing:
        raise HTTPException(status_code=409, detail="User already exists")

    # Create user and mapping
    user = User()
    db.add(user)
    db.flush()  # get generated UUID
    # Store email if available in signup token flow we do not have email; keep None
    mapping = AuthIdentity(
        user_id=user.id,
        provider="kakao",
        provider_user_id=kakao_id,
        email=None,
    )
    db.add(mapping)
    db.commit()
    db.refresh(user)
    return {"signup": "ok", "user_id": str(user.id), "access_token": create_access_token(str(user.id))}
