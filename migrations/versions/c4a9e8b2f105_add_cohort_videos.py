"""Add cohort_videos table for calibration cohort tracking (SPEC_CALIBRATION C1).

Revision ID: c4a9e8b2f105
Revises: b7e2d1a4c830
Create Date: 2026-12-19
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "c4a9e8b2f105"
down_revision = "b7e2d1a4c830"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "cohort_videos",
        sa.Column("cohort", sa.String(length=64), nullable=False),
        sa.Column("video_id", sa.String(length=32), nullable=False),
        sa.Column("game_id", sa.String(length=128), nullable=False),
        sa.Column("enrolled_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("age_hours_at_enrollment", sa.Float(), nullable=True),
        sa.Column("discovery_order", sa.String(length=32), nullable=False),
        sa.Column("discovery_rank", sa.Integer(), nullable=True),
        sa.Column("tracking_until", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("missed_checks", sa.Integer(), nullable=False),
        sa.Column("last_tracked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("comments_14d_done", sa.Boolean(), nullable=False),
        sa.Column("comments_final_done", sa.Boolean(), nullable=False),
        sa.PrimaryKeyConstraint("cohort", "video_id"),
    )
    op.create_index("ix_cohort_videos_status", "cohort_videos", ["cohort", "status"])


def downgrade() -> None:
    op.drop_index("ix_cohort_videos_status", table_name="cohort_videos")
    op.drop_table("cohort_videos")
