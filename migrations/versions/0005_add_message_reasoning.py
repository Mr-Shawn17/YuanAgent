"""messages 表新增 reasoning 列（票 09：思考过程全链路留存）

一轮内几段思考按序拼接，记在该轮最后一条 assistant 行（与 tokens、execution_graph
同粒度）；旧消息该列为空（摘要压缩后的思考随消息丢失已接受）。

Revision ID: 0005_add_message_reasoning
Revises: 0004_add_edited_args_redacted
Create Date: 2026-11-28
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import MEDIUMTEXT

revision: str = "0005_add_message_reasoning"
down_revision: str | Sequence[str] | None = "0004_add_edited_args_redacted"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("messages", sa.Column("reasoning", MEDIUMTEXT(), nullable=True))


def downgrade() -> None:
    op.drop_column("messages", "reasoning")
