"""tool_audit 表新增 edited_args_redacted 列（票 06：改参批准的审计凭证）

args_redacted 恒记实际执行的参数（有修改即 edited）；edited_args_redacted 记用户
改后参数的脱敏版，仅在改参批准时非空。模型提议的原始参数已在 checkpoint /
业务表 messages 的 AIMessage.tool_calls 里，规范三段式审计完整。

Revision ID: 0004_add_edited_args_redacted
Revises: 0003_add_devices
Create Date: 2026-11-28
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004_add_edited_args_redacted"
down_revision: str | Sequence[str] | None = "0003_add_devices"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("tool_audit", sa.Column("edited_args_redacted", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("tool_audit", "edited_args_redacted")
