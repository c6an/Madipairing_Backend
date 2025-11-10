from typing import List, Optional
from pydantic import BaseModel


class InteractionItem(BaseModel):
    ingredient_a: str
    ingredient_b: str
    rxcui_a: Optional[str] = None
    rxcui_b: Optional[str] = None
    description: Optional[str] = None
    severity: Optional[str] = None
    source: Optional[str] = None


class InteractionResponse(BaseModel):
    pill_a_id: int
    pill_b_id: int
    interactions: List[InteractionItem] = []
    highest_severity: Optional[str] = None


class NameInteractionResponse(BaseModel):
    drug_a: str
    drug_b: str
    rxcui_a: Optional[str] = None
    rxcui_b: Optional[str] = None
    interactions: List[InteractionItem] = []
    highest_severity: Optional[str] = None


class UserConflictItem(BaseModel):
    user_pill_id: int
    pill_id: int
    pill_name: str
    interactions: List[InteractionItem] = []
    highest_severity: Optional[str] = None


class AgainstUserResponse(BaseModel):
    query_pill_id: int
    query_pill_name: str
    conflicts: List[UserConflictItem] = []
    # Overall severity across conflicts (e.g., contraindicated/high/moderate/low)
    highest_severity: Optional[str] = None
    # Whether the pill can be added (false if any contraindicated conflict)
    can_add: bool = True


class PillConflictSummaryItem(BaseModel):
    pill_id: int
    pill_name: str
    interactions: List[InteractionItem] = []
    highest_severity: Optional[str] = None


class PillConflictsResponse(BaseModel):
    query_pill_id: int
    query_pill_name: str
    conflicts: List[PillConflictSummaryItem] = []
    # Added: ingredient-based fallback when product mapping is missing
    ingredient_conflicts: List[InteractionItem] = []
    highest_severity: Optional[str] = None
