from sqlalchemy import Column, TIMESTAMP, text
from sqlalchemy.dialects.postgresql import UUID
from db.base import Base


class User(Base):
    __tablename__ = 'users'

    id = Column(UUID(as_uuid=False), primary_key=True, server_default=text('gen_random_uuid()'))
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, server_default=text('now()'))
    updated_at = Column(TIMESTAMP(timezone=True), nullable=False, server_default=text('now()'))
