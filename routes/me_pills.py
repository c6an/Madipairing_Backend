import uuid
from fastapi import APIRouter, Depends, Header, HTTPException
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from db.database import get_db
from models.pill import Pill
from models.user import User
from models.user_pill_box import UserPillBox
from schemas.pill_box import AddUserPillRequest, UserPillItem, PillLite, UpdateUserPillRequest
from auth.app_token import parse_access_token


router = APIRouter(prefix="/me/pills", tags=["mypage"])


def get_current_user_id(
    authorization: str | None = Header(default=None, alias="Authorization"),
    db: Session = Depends(get_db),
) -> str:
    if not (authorization and authorization.startswith("Bearer ")):
        raise HTTPException(status_code=401, detail="Authorization required")
    token = authorization.split(" ", 1)[1]
    uid = parse_access_token(token)
    usr = db.get(User, uid)
    if not usr:
        raise HTTPException(status_code=401, detail="User not found")
    return uid


@router.get("", response_model=list[UserPillItem])
def list_my_pills(user_id: str = Depends(get_current_user_id), db: Session = Depends(get_db)):
    rows = (
        db.execute(
            select(UserPillBox, Pill)
            .join(Pill, Pill.id == UserPillBox.pill_id)
            .where(UserPillBox.user_id == user_id)
            .order_by(UserPillBox.id.desc())
        )
        .all()
    )
    items: list[UserPillItem] = []
    for upb, pill in rows:
        eff = prec = stor = None
        # note 필드에 JSON으로 저장된 스냅샷을 파싱 시도
        try:
            import json
            if upb.note:
                obj = json.loads(upb.note)
                if isinstance(obj, dict):
                    eff = obj.get("efficacy")
                    prec = obj.get("precautions")
                    stor = obj.get("storage")
        except Exception:
            pass
        items.append(
            UserPillItem(
                pill=PillLite(id=pill.id, name=pill.name, category=pill.category, image_url=pill.image_url),
                alias=upb.alias,
                note=upb.note,
                efficacy=eff,
                precautions=prec,
                storage=stor,
            )
        )
    return items


@router.post("", response_model=UserPillItem, status_code=201)
def add_my_pill(body: AddUserPillRequest, user_id: str = Depends(get_current_user_id), db: Session = Depends(get_db)):
    # Resolve or create pill
    pill: Pill | None = None
    if body.pill_id is not None:
        pill = db.get(Pill, body.pill_id)
        if not pill:
            raise HTTPException(status_code=404, detail="Pill not found")
    elif body.recognized is not None:
        rec = body.recognized
        if rec.external_code:
            # Only consider external_code if it's numeric (itemSeq). Ignore non-numeric codes like imprints.
            ext = rec.external_code.strip()
            if ext.isdigit():
                pill = db.scalar(select(Pill).where(Pill.external_code == ext))
            else:
                pill = None
        if not pill:
            pill = Pill(
                external_code=(rec.external_code.strip() if (rec.external_code and rec.external_code.strip().isdigit()) else None),
                name=rec.name,
                brand=rec.brand,
                category=rec.category,
                image_url=rec.image_url,
            )
            db.add(pill)
            db.flush()
    else:
        raise HTTPException(status_code=400, detail="Provide pill_id or recognized")

    # Prevent duplicates: same user_id + pill_id already present
    existing = db.scalar(
        select(UserPillBox).where(UserPillBox.user_id == user_id, UserPillBox.pill_id == pill.id)
    )
    if existing:
        raise HTTPException(status_code=409, detail="Pill already exists in user's pill box")

    # Insert into user pill box
    # Build note JSON if snapshot fields provided
    note_val = body.note
    if body.efficacy or body.precautions or body.storage:
        try:
            import json
            obj = {}
            if note_val:
                try:
                    prev = json.loads(note_val)
                    if isinstance(prev, dict):
                        obj.update(prev)
                    else:
                        obj["note_text"] = note_val
                except Exception:
                    obj["note_text"] = note_val
            if body.efficacy:
                obj["efficacy"] = body.efficacy
            if body.precautions:
                obj["precautions"] = body.precautions
            if body.storage:
                obj["storage"] = body.storage
            note_val = json.dumps(obj, ensure_ascii=False)
        except Exception:
            pass

    upb = UserPillBox(user_id=user_id, pill_id=pill.id, alias=body.alias, note=note_val)
    db.add(upb)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="Conflict adding pill")

    # Parse snapshot from note for response
    eff = prec = stor = None
    try:
        import json
        if upb.note:
            o = json.loads(upb.note)
            if isinstance(o, dict):
                eff = o.get("efficacy")
                prec = o.get("precautions")
                stor = o.get("storage")
    except Exception:
        pass

    return UserPillItem(
        pill=PillLite(id=pill.id, name=pill.name, category=pill.category, image_url=pill.image_url),
        alias=upb.alias,
        note=upb.note,
        efficacy=eff,
        precautions=prec,
        storage=stor,
    )

@router.delete("/{pill_id}", status_code=204)
def remove_my_pill(pill_id: int, user_id: str = Depends(get_current_user_id), db: Session = Depends(get_db)):
    upb = db.scalar(
        select(UserPillBox).where(UserPillBox.user_id == user_id, UserPillBox.pill_id == pill_id)
    )
    if not upb:
        return  # idempotent delete
    db.delete(upb)
    db.commit()
    return

@router.delete("", status_code=204)
def remove_all_my_pills(user_id: str = Depends(get_current_user_id), db: Session = Depends(get_db)):
    db.execute(
        delete(UserPillBox).where(UserPillBox.user_id == user_id)
    )
    
    db.commit()
    return

@router.patch("/{pill_id}", response_model=UserPillItem)
def update_my_pill(
    pill_id: int,
    body: UpdateUserPillRequest,
    user_id: str = Depends(get_current_user_id),
    db: Session = Depends(get_db),
):
    upb = db.scalar(
        select(UserPillBox).where(UserPillBox.user_id == user_id, UserPillBox.pill_id == pill_id)
    )
    if not upb:
        raise HTTPException(status_code=404, detail="User pill not found")
    # Update alias/note; allow explicit null to clear
    if body.alias is not None:
        upb.alias = body.alias or None
    # Merge snapshot fields into note JSON
    if body.note is not None or body.efficacy is not None or body.precautions is not None or body.storage is not None:
        try:
            import json
            obj = {}
            if upb.note:
                try:
                    prev = json.loads(upb.note)
                    if isinstance(prev, dict):
                        obj.update(prev)
                    else:
                        obj["note_text"] = upb.note
                except Exception:
                    obj["note_text"] = upb.note
            if body.note is not None:
                # plain note text into note_text key
                if body.note:
                    obj["note_text"] = body.note
                else:
                    obj.pop("note_text", None)
            if body.efficacy is not None:
                if body.efficacy:
                    obj["efficacy"] = body.efficacy
                else:
                    obj.pop("efficacy", None)
            if body.precautions is not None:
                if body.precautions:
                    obj["precautions"] = body.precautions
                else:
                    obj.pop("precautions", None)
            if body.storage is not None:
                if body.storage:
                    obj["storage"] = body.storage
                else:
                    obj.pop("storage", None)
            upb.note = json.dumps(obj, ensure_ascii=False)
        except Exception:
            # Fallback: set/clear plain note
            upb.note = body.note or None
    db.commit()
    pill = db.get(Pill, pill_id)
    if not pill:
        # Should not happen; guard anyway
        raise HTTPException(status_code=404, detail="Pill not found")
    # Parse snapshot again for response
    eff = prec = stor = None
    try:
        import json
        if upb.note:
            o = json.loads(upb.note)
            if isinstance(o, dict):
                eff = o.get("efficacy")
                prec = o.get("precautions")
                stor = o.get("storage")
    except Exception:
        pass

    return UserPillItem(
        pill=PillLite(id=pill.id, name=pill.name, category=pill.category, image_url=pill.image_url),
        alias=upb.alias,
        note=upb.note,
        efficacy=eff,
        precautions=prec,
        storage=stor,
    )
