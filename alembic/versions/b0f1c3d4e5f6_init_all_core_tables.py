"""Init all core tables (idempotent create-if-missing)

Revision ID: b0f1c3d4e5f6
Revises: a1f4f8e1b2a3
Create Date: 2025-11-04 09:05:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'b0f1c3d4e5f6'
down_revision: Union[str, Sequence[str], None] = 'a1f4f8e1b2a3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Ensure required extensions
    op.execute("CREATE EXTENSION IF NOT EXISTS pgcrypto;")
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm;")

    # users / auth_identities might already exist from previous revision; create if missing
    op.execute(
        """
        DO $$ BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_class WHERE relname='users') THEN
                CREATE TABLE users (
                    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
                    created_at timestamptz NOT NULL DEFAULT now(),
                    updated_at timestamptz NOT NULL DEFAULT now()
                );
            END IF;
        END $$;
        """
    )
    op.execute(
        """
        DO $$ BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_class WHERE relname='auth_identities') THEN
                CREATE TABLE auth_identities (
                    id bigserial PRIMARY KEY,
                    user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    provider text NOT NULL,
                    provider_user_id text NOT NULL,
                    email text NULL,
                    UNIQUE (provider, provider_user_id)
                );
                CREATE INDEX ix_auth_identities_user_id ON auth_identities(user_id);
            END IF;
        END $$;
        """
    )

    # Core pill tables
    op.execute(
        """
        DO $$ BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_class WHERE relname='pills') THEN
                CREATE TABLE pills (
                    id bigserial PRIMARY KEY,
                    external_code text UNIQUE,
                    name text NOT NULL,
                    brand text,
                    category text,
                    form text,
                    shape text,
                    color text,
                    imprint text,
                    image_url text,
                    is_active boolean NOT NULL DEFAULT TRUE,
                    created_at timestamptz NOT NULL DEFAULT now(),
                    updated_at timestamptz NOT NULL DEFAULT now()
                );
            END IF;
        END $$;
        """
    )
    # trigram indexes for search
    op.execute("CREATE INDEX IF NOT EXISTS ix_pills_name_trgm ON pills USING gin (name gin_trgm_ops);")
    op.execute("CREATE INDEX IF NOT EXISTS ix_pills_imprint_trgm ON pills USING gin (imprint gin_trgm_ops);")

    op.execute(
        """
        DO $$ BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_class WHERE relname='ingredients') THEN
                CREATE TABLE ingredients (
                    id bigserial PRIMARY KEY,
                    name text NOT NULL,
                    atc_code text
                );
            END IF;
        END $$;
        """
    )
    op.execute(
        """
        DO $$ BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_class WHERE relname='pill_ingredients') THEN
                CREATE TABLE pill_ingredients (
                    pill_id bigint NOT NULL,
                    ingredient_id bigint NOT NULL,
                    strength_value numeric(12,4),
                    strength_unit text,
                    PRIMARY KEY (pill_id, ingredient_id)
                );
            END IF;
        END $$;
        """
    )

    op.execute(
        """
        DO $$ BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_class WHERE relname='user_pill_box') THEN
                CREATE TABLE user_pill_box (
                    id bigserial PRIMARY KEY,
                    user_id uuid NOT NULL,
                    pill_id bigint NOT NULL,
                    alias text,
                    note text
                );
            END IF;
        END $$;
        """
    )

    op.execute(
        """
        DO $$ BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_class WHERE relname='pill_extra_info') THEN
                CREATE TABLE pill_extra_info (
                    pill_id bigint PRIMARY KEY,
                    description text,
                    effect_url text,
                    dosage_url text,
                    notice_url text,
                    updated_at timestamptz NOT NULL DEFAULT now(),
                    effect_summary_short text,
                    dosage_summary_short text,
                    warnings_summary_short text
                );
            END IF;
        END $$;
        """
    )
    op.execute(
        """
        DO $$ BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_class WHERE relname='pill_summaries') THEN
                CREATE TABLE pill_summaries (
                    pill_id bigint NOT NULL,
                    model_name text NOT NULL,
                    source text,
                    summary text NOT NULL,
                    tokens_in int,
                    tokens_out int,
                    created_at timestamptz NOT NULL DEFAULT now(),
                    PRIMARY KEY (pill_id, model_name)
                );
            END IF;
        END $$;
        """
    )


def downgrade() -> None:
    # Keep core tables; no destructive rollback for safety
    pass

