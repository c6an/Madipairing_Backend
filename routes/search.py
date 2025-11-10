from fastapi import APIRouter, Depends, Query, HTTPException
from sqlalchemy import select, or_, func
from sqlalchemy.orm import Session

from db.database import get_db
from models.pill import Pill
from schemas.pill import PillOut 


router = APIRouter(prefix="/search/pills", tags=["search"])

@router.get("", response_model=list[PillOut])
def search_pills(
    q: str = Query(..., min_length=1, description="pill name or category substring"),
    strict: bool = Query(False, description="true면 결과 없을 때 404 반환"),
    db: Session = Depends(get_db)
):
    # Match by name OR category (case-insensitive, substring)
    stmt = select(Pill).where(
        or_(
            Pill.name.ilike(f"%{q}%"),
            Pill.category.ilike(f"%{q}%"),
        )
    )
    rows = db.execute(stmt).scalars().all()
    if strict and not rows:
        raise HTTPException(status_code=404, detail="No pills matched")
    return [PillOut.model_validate(p) for p in rows]


@router.get("/by_name", response_model=list[PillOut])
def search_pills_by_name(
    name: str = Query(..., min_length=1, description="pill name substring"),
    strict: bool = Query(True, description="true면 결과 없을 때 404 반환"),
    db: Session = Depends(get_db),
):
    stmt = select(Pill).where(Pill.name.ilike(f"%{name}%"))
    rows = db.execute(stmt).scalars().all()
    if strict and not rows:
        raise HTTPException(status_code=404, detail="No pills matched")
    return [PillOut.model_validate(p) for p in rows]