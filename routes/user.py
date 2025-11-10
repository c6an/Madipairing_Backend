from fastapi import APIRouter, Depends, Header, HTTPException
from sqlalchemy.orm import Session
from sqlalchemy import delete
from db.database import get_db
from models.user import User
from models.user_pill_box import UserPillBox
from auth.app_token import parse_access_token

router = APIRouter(prefix="/user", tags=["external"])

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

@router.delete("/delete", status_code=204)
def remove_user(user_id: str = Depends(get_current_user_id), db: Session = Depends(get_db)):
    db.execute(
        delete(UserPillBox).where(UserPillBox.user_id == user_id)
    )
    
    user = db.get(User, user_id)
    if not user:
        return  # idempotent delete
    db.delete(user)
    
    db.commit()
    return
