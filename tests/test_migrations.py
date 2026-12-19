"""Alembic migration tests against temporary SQLite databases."""

from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

from ytcollector.config import PROJECT_ROOT


def _alembic_config() -> Config:
    return Config(str(PROJECT_ROOT / "alembic.ini"))


def test_comment_days_migration_backfills_and_adds_schema_objects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "mig.db"
    url = f"sqlite:///{db_path}"
    monkeypatch.setenv("DATABASE_URL", url)

    cfg = _alembic_config()
    command.upgrade(cfg, "a1f3c7d49e20")

    engine = create_engine(url, future=True)
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO comments
                    (video_id, comment_id_hash, comment_published_at,
                     like_count, reply_count, collected_at)
                VALUES
                    ('v1', 'h1', '2020-01-05 10:00:00', 3, 1, '2026-11-13 10:00:00'),
                    ('v1', 'h2', '2020-01-05 18:00:00', 2, 0, '2026-11-13 10:00:00'),
                    ('v1', 'h3', '2020-01-06 09:00:00', NULL, NULL, '2026-11-13 10:00:00')
                """
            )
        )

    command.upgrade(cfg, "head")

    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT video_id, day, n_comments, likes_sum, replies_sum "
                "FROM video_comment_days ORDER BY day"
            )
        ).all()
        assert rows == [
            ("v1", "2020-01-05", 2, 5, 1),
            ("v1", "2020-01-06", 1, 0, 0),
        ]

    inspector = inspect(engine)
    quota_cols = {c["name"] for c in inspector.get_columns("quota_ledger")}
    assert {"search_at_exhaustion", "units_at_exhaustion"} <= quota_cols
    game_video_indexes = {idx["name"] for idx in inspector.get_indexes("game_videos")}
    assert "ix_game_videos_video_id" in game_video_indexes
    assert "cohort_videos" in inspector.get_table_names()
    cohort_cols = {c["name"] for c in inspector.get_columns("cohort_videos")}
    assert {
        "cohort",
        "video_id",
        "game_id",
        "enrolled_at",
        "age_hours_at_enrollment",
        "discovery_order",
        "discovery_rank",
        "tracking_until",
        "status",
        "missed_checks",
        "last_tracked_at",
        "comments_14d_done",
        "comments_final_done",
    } <= cohort_cols
    cohort_indexes = {idx["name"] for idx in inspector.get_indexes("cohort_videos")}
    assert "ix_cohort_videos_status" in cohort_indexes
    engine.dispose()
