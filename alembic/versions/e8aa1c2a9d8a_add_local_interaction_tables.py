"""Add local interaction tables (drug_interactions_local, pill_interactions_local)

Revision ID: e8aa1c2a9d8a
Revises: b0f1c3d4e5f6
Create Date: 2025-11-05 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'e8aa1c2a9d8a'
down_revision: Union[str, Sequence[str], None] = 'b0f1c3d4e5f6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Create drug_interactions_local if missing
    op.execute(
        """
        DO $$ BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_class WHERE relname='drug_interactions_local') THEN
                CREATE TABLE drug_interactions_local (
                    id bigserial PRIMARY KEY,
                    ingredient_a_name text NOT NULL,
                    ingredient_b_name text NOT NULL,
                    severity text NOT NULL,
                    description text NULL,
                    source text NOT NULL,
                    updated_at timestamptz NOT NULL DEFAULT now()
                );
                CREATE INDEX ix_dil_a ON drug_interactions_local(ingredient_a_name);
                CREATE INDEX ix_dil_b ON drug_interactions_local(ingredient_b_name);
            END IF;
        END $$;
        """
    )
    # Create pill_interactions_local if missing
    op.execute(
        """
        DO $$ BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_class WHERE relname='pill_interactions_local') THEN
                CREATE TABLE pill_interactions_local (
                    id bigserial PRIMARY KEY,
                    pill_lo_id bigint NOT NULL,
                    pill_hi_id bigint NOT NULL,
                    severity text NOT NULL,
                    description text NULL,
                    source text NOT NULL,
                    updated_at timestamptz NOT NULL DEFAULT now()
                );
                CREATE UNIQUE INDEX uq_pil_pair ON pill_interactions_local(pill_lo_id, pill_hi_id);
                CREATE INDEX ix_pil_lo ON pill_interactions_local(pill_lo_id);
                CREATE INDEX ix_pil_hi ON pill_interactions_local(pill_hi_id);
            END IF;
        END $$;
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS pill_interactions_local")
    op.execute("DROP TABLE IF EXISTS drug_interactions_local")

