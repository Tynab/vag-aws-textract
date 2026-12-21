"""processing heartbeat, token version and quota indexes

Revision ID: 20261221_02
Revises: 20260920_01
"""

import sqlalchemy as sa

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
    # Existing jobs count from the time their document was created.
    op.execute(
        "UPDATE documents SET textract_started_at = created_at WHERE textract_job_id IS NOT NULL"
    )
    op.create_index("ix_documents_created_at", "documents", ["created_at"])
    op.create_index("ix_query_logs_created_at", "query_logs", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_query_logs_created_at", table_name="query_logs")
    op.drop_index("ix_documents_created_at", table_name="documents")
    op.drop_column("documents", "heartbeat_at")
    op.drop_column("documents", "textract_started_at")
    op.drop_column("users", "token_version")
