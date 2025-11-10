from sqlalchemy import Column, Text, BigInteger, UniqueConstraint, CheckConstraint, ForeignKey
from sqlalchemy.dialects.postgresql import UUID
from db.base import Base


class AuthIdentity(Base):
    __tablename__ = 'auth_identities'

    id = Column(BigInteger, primary_key=True)
    user_id = Column(UUID(as_uuid=False), ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    provider = Column(Text, nullable=False)
    provider_user_id = Column(Text, nullable=False)
    email = Column(Text, nullable=True)

    __table_args__ = (
        UniqueConstraint('provider', 'provider_user_id', name='uq_auth_identities_provider_uid'),
        CheckConstraint("provider IN ('kakao','google')", name='ck_auth_identities_provider'),
    )
