"""processing heartbeat and attempts, token version, quota ledger

Revision ID: 20261221_02
Revises: 20260920_01
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261221_02"
down_revision = "20260920_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "users", sa.Column("token_version", sa.Integer(), server_default="0", nullable=False)
    )
    op.add_column(
        "documents", sa.Column("textract_started_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column("documents", sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "documents", sa.Column("attempts", sa.Integer(), server_default="0", nullable=False)
    )
    # Existing jobs count from the time their document was created.
    op.execute(
        "UPDATE documents SET textract_started_at = created_at WHERE textract_job_id IS NOT NULL"
    )
    op.create_index("ix_documents_created_at", "documents", ["created_at"])
    op.create_index("ix_query_logs_created_at", "query_logs", ["created_at"])
    op.create_table(
        "textract_runs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "owner_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("document_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("pages", sa.Integer(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )
    op.create_index("ix_textract_runs_owner_id", "textract_runs", ["owner_id"])
    op.create_index("ix_textract_runs_created_at", "textract_runs", ["created_at"])


def downgrade() -> None:
    op.drop_table("textract_runs")
    op.drop_index("ix_query_logs_created_at", table_name="query_logs")
    op.drop_index("ix_documents_created_at", table_name="documents")
    op.drop_column("documents", "attempts")
    op.drop_column("documents", "heartbeat_at")
    op.drop_column("documents", "textract_started_at")
    op.drop_column("users", "token_version")
