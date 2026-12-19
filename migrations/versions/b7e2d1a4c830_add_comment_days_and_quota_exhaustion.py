"""add video_comment_days, quota exhaustion fields and game_videos index

Revision ID: b7e2d1a4c830
Revises: a1f3c7d49e20
Create Date: 2026-12-19 07:10:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "b7e2d1a4c830"
down_revision = "a1f3c7d49e20"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "video_comment_days",
        sa.Column("video_id", sa.String(length=32), nullable=False),
        sa.Column("day", sa.String(length=10), nullable=False),
        sa.Column("n_comments", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("likes_sum", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("replies_sum", sa.BigInteger(), nullable=False, server_default="0"),
        sa.PrimaryKeyConstraint("video_id", "day"),
    )

    dialect = op.get_bind().dialect.name
    if dialect == "postgresql":
        op.execute(
            """
            INSERT INTO video_comment_days
                (video_id, day, n_comments, likes_sum, replies_sum)
            SELECT video_id,
                   to_char(timezone('UTC', comment_published_at), 'YYYY-MM-DD'),
                   COUNT(*)::integer,
                   COALESCE(SUM(like_count), 0)::bigint,
                   COALESCE(SUM(reply_count), 0)::bigint
            FROM comments
            GROUP BY video_id, to_char(timezone('UTC', comment_published_at), 'YYYY-MM-DD')
            ON CONFLICT (video_id, day) DO NOTHING
            """
        )
    else:
        op.execute(
            """
            INSERT OR IGNORE INTO video_comment_days
                (video_id, day, n_comments, likes_sum, replies_sum)
            SELECT video_id,
                   strftime('%Y-%m-%d', comment_published_at),
                   COUNT(*),
                   COALESCE(SUM(like_count), 0),
                   COALESCE(SUM(reply_count), 0)
            FROM comments
            GROUP BY video_id, strftime('%Y-%m-%d', comment_published_at)
            """
        )

    op.add_column(
        "quota_ledger", sa.Column("search_at_exhaustion", sa.Integer(), nullable=True)
    )
    op.add_column(
        "quota_ledger", sa.Column("units_at_exhaustion", sa.Integer(), nullable=True)
    )
    op.create_index("ix_game_videos_video_id", "game_videos", ["video_id"])


def downgrade() -> None:
    op.drop_index("ix_game_videos_video_id", table_name="game_videos")
    with op.batch_alter_table("quota_ledger") as batch:
        batch.drop_column("units_at_exhaustion")
        batch.drop_column("search_at_exhaustion")
    op.drop_table("video_comment_days")
