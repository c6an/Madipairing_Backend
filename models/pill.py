from sqlalchemy import Column, Text, BigInteger, Boolean, TIMESTAMP, Numeric
from sqlalchemy.dialects.postgresql import UUID
from db.base import Base


class Pill(Base):
    __tablename__ = 'pills'

    id = Column(BigInteger, primary_key=True)
    external_code = Column(Text, nullable=True)
    name = Column(Text, nullable=False)
    brand = Column(Text, nullable=True)
    category = Column(Text, nullable=True)
    form = Column(Text, nullable=True)
    shape = Column(Text, nullable=True)
    color = Column(Text, nullable=True)
    imprint = Column(Text, nullable=True)
    image_url = Column(Text, nullable=True)
    is_active = Column(Boolean, nullable=False)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False)
    updated_at = Column(TIMESTAMP(timezone=True), nullable=False)


class Ingredient(Base):
    __tablename__ = 'ingredients'

    id = Column(BigInteger, primary_key=True)
    name = Column(Text, nullable=False)
    atc_code = Column(Text, nullable=True)


class PillIngredient(Base):
    __tablename__ = 'pill_ingredients'

    pill_id = Column(BigInteger, primary_key=True)
    ingredient_id = Column(BigInteger, primary_key=True)
    strength_value = Column(Numeric(12, 4), nullable=True)
    strength_unit = Column(Text, nullable=True)


class PillExtraInfo(Base):
    __tablename__ = 'pill_extra_info'

    pill_id = Column(BigInteger, primary_key=True)
    description = Column(Text, nullable=True)
    updated_at = Column(TIMESTAMP(timezone=True), nullable=False)
    effect_summary_short = Column(Text, nullable=True)
    dosage_summary_short = Column(Text, nullable=True)
    warnings_summary_short = Column(Text, nullable=True)