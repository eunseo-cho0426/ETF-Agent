"""user_rate_windows: 사용자별 최근 질문 시각(익명 사용자별 분당 상한)

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-02

사용자마다 1행. 창(최근 60초) 안의 질문 시각만 배열로 둔다(최대 상한 개수).
대화 기록과 따로 두어 대화를 지워도 상한이 풀리지 않고, API 재시작·복제본 증가에도 같은 값을 본다.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY, UUID

revision: str = "0007"
down_revision: str | Sequence[str] | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "user_rate_windows",
        sa.Column(
            "user_id",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("hits", ARRAY(sa.DateTime(timezone=True)), server_default="{}", nullable=False),
    )


def downgrade() -> None:
    op.drop_table("user_rate_windows")
