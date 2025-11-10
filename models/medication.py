from sqlalchemy import Column, Text, BigInteger, Boolean, TIMESTAMP, Date, Time, SmallInteger, Integer, ForeignKey, Numeric
from sqlalchemy.dialects.postgresql import UUID, ARRAY
from db.base import Base


class MedicationPlan(Base):
    __tablename__ = 'medication_plans'

    id = Column(BigInteger, primary_key=True)
    user_id = Column(UUID(as_uuid=False), nullable=False)
    pill_id = Column(BigInteger, nullable=False)
    start_date = Column(Date, nullable=False)
    end_date = Column(Date, nullable=True)
    units_per_dose = Column(Numeric(8, 2), nullable=True)
    dosage_text = Column(Text, nullable=True)
    timezone = Column(Text, nullable=False)
    active = Column(Boolean, nullable=False)


class MedicationSchedule(Base):
    __tablename__ = 'medication_schedules'

    id = Column(BigInteger, primary_key=True)
    plan_id = Column(BigInteger, ForeignKey('medication_plans.id', ondelete='CASCADE'), nullable=False)
    time_of_day = Column(Time, nullable=False)
    days_of_week = Column(ARRAY(SmallInteger()), nullable=True)
    interval_days = Column(Integer, nullable=True)

