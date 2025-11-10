from pydantic import BaseModel, Field, ConfigDict
from typing import List, Optional
from datetime import date, time, datetime

class PillIngredientSchema(BaseModel):
    name: str
    strength_value: Optional[float] = Field(default=None)
    strength_unit: Optional[str] = Field(default=None)


class PillBasicSchema(BaseModel):
    id: int
    name: str
    brand: Optional[str] = None
    category: Optional[str] = None
    form: Optional[str] = None
    shape: Optional[str] = None
    color: Optional[str] = None
    imprint: Optional[str] = None
    image_url: Optional[str] = None
    ingredients: List[PillIngredientSchema] = []
    description: Optional[str] = None
    effect_url: Optional[str] = None
    dosage_url: Optional[str] = None
    notice_url: Optional[str] = None
    # DrbEasyDrugInfoService (15075057) summaries (optional)
    effect_summary: Optional[str] = None
    dosage_summary: Optional[str] = None
    warnings_summary: Optional[str] = None
    interactions_summary: Optional[str] = None
    side_effects_summary: Optional[str] = None
    storage_summary: Optional[str] = None
    # Compact (3-4 lines) variants for mobile UI
    effect_summary_short: Optional[str] = None
    dosage_summary_short: Optional[str] = None
    warnings_summary_short: Optional[str] = None


class MedicationScheduleSchema(BaseModel):
    time_of_day: time
    days_of_week: Optional[List[int]] = None
    interval_days: Optional[int] = None


class MedicationPlanSchema(BaseModel):
    id: int
    start_date: date
    end_date: Optional[date] = None
    units_per_dose: Optional[float] = None
    dosage_text: Optional[str] = None
    timezone: str
    schedules: List[MedicationScheduleSchema] = []


class PillLookupResponse(BaseModel):
    query_code: str
    pill: Optional[PillBasicSchema] = None
    user_plans: List[MedicationPlanSchema] = []

class PillOut(BaseModel):
    id: int
    external_code: Optional[str] = None
    name: str
    brand: Optional[str] = None
    category: Optional[str] = None
    form: Optional[str] = None
    shape: Optional[str] = None
    color: Optional[str] = None
    imprint: Optional[str] = None
    image_url: Optional[str] = None
    is_active: bool
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class PillBriefResponse(BaseModel):
    query_code: str
    pill_id: int
    name: str
    image_url: Optional[str] = None
    effect_lines: List[str] = []
    usage_lines: List[str] = []
    interactions_lines: List[str] = []
    warnings_lines: List[str] = []
    storage_lines: List[str] = []

class PillMiniResponse(BaseModel):
    query_code: str
    pill_id: int
    name: str
    image_url: Optional[str] = None
    effect_lines: List[str] = []
    usage_lines: List[str] = []
    precautions_lines: List[str] = []
