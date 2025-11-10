from sqlalchemy import Column, BigInteger, Text, TIMESTAMP, text
from db.base import Base


class DrugInteractionLocal(Base):
    __tablename__ = 'drug_interactions_local'

    id = Column(BigInteger, primary_key=True)
    ingredient_a_name = Column(Text, nullable=False)
    ingredient_b_name = Column(Text, nullable=False)
    severity = Column(Text, nullable=False)
    description = Column(Text, nullable=True)
    source = Column(Text, nullable=False)
    updated_at = Column(TIMESTAMP(timezone=True), nullable=False, server_default=text('now()'))


class PillInteractionLocal(Base):
    __tablename__ = 'pill_interactions_local'

    id = Column(BigInteger, primary_key=True)
    pill_lo_id = Column(BigInteger, nullable=False)
    pill_hi_id = Column(BigInteger, nullable=False)
    severity = Column(Text, nullable=False)
    description = Column(Text, nullable=True)
    source = Column(Text, nullable=False)
    updated_at = Column(TIMESTAMP(timezone=True), nullable=False, server_default=text('now()'))
