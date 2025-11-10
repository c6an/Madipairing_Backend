from sqlalchemy import Column, BigInteger, Text
from sqlalchemy.dialects.postgresql import UUID
from db.base import Base


class UserPillBox(Base):
    __tablename__ = 'user_pill_box'

    id = Column(BigInteger, primary_key=True)
    user_id = Column(UUID(as_uuid=False), nullable=False)
    pill_id = Column(BigInteger, nullable=False)
    alias = Column(Text, nullable=True)
    note = Column(Text, nullable=True)

