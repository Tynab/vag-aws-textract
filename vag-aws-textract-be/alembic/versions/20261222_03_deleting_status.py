"""deleting document status

Revision ID: 20261222_03
Revises: 20261221_02
"""

from alembic import op

revision = "20261222_03"
down_revision = "20261221_02"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TYPE documentstatus ADD VALUE IF NOT EXISTS 'DELETING'")


def downgrade() -> None:
    # PostgreSQL cannot drop an enum value: rebuild the type without it.
    op.execute("UPDATE documents SET status = 'FAILED' WHERE status = 'DELETING'")
    op.execute("ALTER TYPE documentstatus RENAME TO documentstatus_old")
    op.execute(
        "CREATE TYPE documentstatus AS ENUM ('UPLOADED', 'TEXTRACT_SUBMITTED', "
        "'TEXTRACT_PROCESSING', 'INDEXING', 'READY', 'FAILED')"
    )
    op.execute("DROP INDEX IF EXISTS ix_documents_status")
    op.execute(
        "ALTER TABLE documents ALTER COLUMN status TYPE documentstatus "
        "USING status::text::documentstatus"
    )
    op.execute("CREATE INDEX ix_documents_status ON documents (status)")
    op.execute("DROP TYPE documentstatus_old")
