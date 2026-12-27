"""add job signatures

Revision ID: 338b10d6b6e7
Revises: 8c1ce35cd840
Create Date: 2026-12-27 01:22:45.867438

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "338b10d6b6e7"
down_revision: str | Sequence[str] | None = "8c1ce35cd840"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    # All nullable, so the running worker keeps working until it is replaced.
    # Existing rows are filled in by `python -m buildlens.sign_jobs`.
    op.add_column("jobs", sa.Column("signature", sa.String(length=16), nullable=True))
    op.add_column("jobs", sa.Column("signature_version", sa.Integer(), nullable=True))
    op.add_column(
        "jobs",
        sa.Column(
            "errors", postgresql.JSONB(none_as_null=True, astext_type=sa.Text()), nullable=True
        ),
    )
    op.create_index(op.f("ix_jobs_signature"), "jobs", ["signature"], unique=False)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(op.f("ix_jobs_signature"), table_name="jobs")
    op.drop_column("jobs", "errors")
    op.drop_column("jobs", "signature_version")
    op.drop_column("jobs", "signature")
