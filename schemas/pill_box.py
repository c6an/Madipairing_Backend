from pydantic import BaseModel, Field
from typing import Optional


class RecognizedPillIn(BaseModel):
    external_code: Optional[str] = None
    name: str
    brand: Optional[str] = None
    category: Optional[str] = Field(default=None, description="drug|supplement|herbal 등")
    image_url: Optional[str] = None


class AddUserPillRequest(BaseModel):
    pill_id: Optional[int] = None
    recognized: Optional[RecognizedPillIn] = None
    alias: Optional[str] = None
    note: Optional[str] = None
    # Optional snapshot fields to store with the user pill
    efficacy: Optional[str] = Field(default=None, description="효과/효능 스냅샷")
    precautions: Optional[str] = Field(default=None, description="주의사항 스냅샷")
    storage: Optional[str] = Field(default=None, description="보관방법 스냅샷")


class PillLite(BaseModel):
    id: int
    name: str
    category: Optional[str] = None
    image_url: Optional[str] = None


class UserPillItem(BaseModel):
    pill: PillLite
    alias: Optional[str] = None
    note: Optional[str] = None
    efficacy: Optional[str] = None
    precautions: Optional[str] = None
    storage: Optional[str] = None


class UpdateUserPillRequest(BaseModel):
    alias: Optional[str] = Field(default=None, description="사용자 지정 이름(별칭). null이면 제거")
    note: Optional[str] = Field(default=None, description="메모. null이면 제거")
    efficacy: Optional[str] = Field(default=None, description="효과/효능 스냅샷. null이면 제거")
    precautions: Optional[str] = Field(default=None, description="주의사항 스냅샷. null이면 제거")
    storage: Optional[str] = Field(default=None, description="보관방법 스냅샷. null이면 제거")
