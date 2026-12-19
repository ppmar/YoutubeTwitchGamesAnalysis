"""The daily run (SPEC section 9).

One pass of the whole pipeline, bounded by the day's quota. Three properties
matter more than what it collects:

- **It always terminates.** A Railway cron service that never returns blocks every
  following run.
- **It never runs twice at once.** The advisory lock makes a second launch stop
  instead of spending the quota again.
- **It exits 0 unless the configuration or the database is broken.** An exhausted
  quota is the normal end of a day, not a failure.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from ytcollector import attention as attention_module
from ytcollector import tables
from ytcollector.client import YouTubeClient
from ytcollector.config import ConfigError, StudyConfig
from ytcollector.models import CohortVideo, GameVideo, VideoSnapshot
from ytcollector.planning import day_estimate
from ytcollector.stages import channels as channels_stage
from ytcollector.stages import cohort as cohort_stage
from ytcollector.stages import comments as comments_stage
from ytcollector.stages import search as search_stage
from ytcollector.stages import videos as videos_stage
from ytcollector.tasks import TaskQueue

logger = logging.getLogger("ytcollector.daily")

REFRESH_AFTER_DAYS = 7


@dataclass
class DailySummary:
    """What the run did, printed as the last line of the logs."""

    study: str
    search_calls: int = 0
    search_slices: int = 0
    videos: int = 0
    channels: int = 0
    comments: int = 0
    refreshed: int = 0
    cohort_enrolled: int = 0
    cohort_tracked: int = 0
    cohort_comments: int = 0
    game_months: int = 0
    attention_rows: int = 0
    slices_remaining: int = 0
    days_remaining: int = 0
    quota: dict[str, Any] = field(default_factory=dict)
    dry_run: bool = False

    def as_line(self) -> str:
        mode = " [dry run]" if self.dry_run else ""
        cohort_part = (
            f" cohort_enrolled={self.cohort_enrolled} cohort_tracked={self.cohort_tracked}"
            f" cohort_comments={self.cohort_comments}"
            if (self.cohort_enrolled or self.cohort_tracked or self.cohort_comments)
            else ""
        )
        return (
            f"daily{mode} study={self.study} "
            f"search_calls={self.search_calls} slices={self.search_slices} "
            f"videos={self.videos} channels={self.channels} comments={self.comments} "
            f"refreshed={self.refreshed} game_months={self.game_months} "
            f"attention={self.attention_rows} "
            f"slices_remaining={self.slices_remaining} days_remaining={self.days_remaining}"
            f"{cohort_part}"
        )


def database_size_bytes(session: Session) -> int | None:
    """Return PostgreSQL database size in bytes, or None on other dialects."""
    if session.get_bind().dialect.name != "postgresql":
        return None
    value = session.execute(text("SELECT pg_database_size(current_database())")).scalar_one()
    return int(value)


def videos_due_for_refresh(
    session: Session, study: str, after_days: int = REFRESH_AFTER_DAYS
) -> list[str]:
    """Videos whose newest snapshot is older than ``after_days``.

    Asking whether *any* snapshot in the table was old never fired: search creates
    fresh snapshots for newly discovered videos every day, so the table's maximum
    was always recent and no video was ever re-snapshotted — which also meant the
    weekly series the calibration needs would never exist
    (SPEC_CALIBRATION 3.2).
    """
    cutoff = datetime.now(UTC) - timedelta(days=after_days)
    newest = (
        select(
            VideoSnapshot.video_id,
            func.max(VideoSnapshot.collected_at).label("collected_at"),
        )
        .where(
            VideoSnapshot.video_id.in_(
                select(GameVideo.video_id).where(GameVideo.study == study)
            ),
            VideoSnapshot.video_id.notin_(
                select(CohortVideo.video_id).where(CohortVideo.status == "tracking")
            ),
        )
        .group_by(VideoSnapshot.video_id)
        .subquery()
    )
    return list(
        session.scalars(
            select(newest.c.video_id)
            .where(newest.c.collected_at < cutoff)
            .order_by(newest.c.video_id)
        )
    )


def run(
    session: Session,
    client: YouTubeClient,
    study: StudyConfig,
    settings: dict[str, Any],
    dry_run: bool = False,
) -> DailySummary:
    """Run the pipeline once and return what happened."""
    name = study.study
    summary = DailySummary(study=name, dry_run=dry_run)
    queue = TaskQueue(session, name)

    # A container killed mid-task leaves rows claimed; free them first.
    recovered = queue.recover_orphans()
    if recovered:
        logger.info("recovered %d orphaned tasks", recovered)
    session.commit()

    # Step 0 - calibration cohort runs before main search so missed days are not lost.
    cohort_cfg: cohort_stage.CohortConfig | None = None
    try:
        candidate = cohort_stage.load_cohort("calibration")
        if candidate.study == name:
            cohort_cfg = candidate
    except ConfigError:
        cohort_cfg = None
    if cohort_cfg is not None:
        summary.cohort_enrolled = cohort_stage.enroll(
            session, client, cohort_cfg, dry_run=dry_run
        ).enrolled
        summary.cohort_tracked = cohort_stage.track(
            session, client, cohort_cfg, dry_run=dry_run
        ).tracked

    # Step 1 - search, until the search counter is empty.
    slices = search_stage.plan(
        session, name,
        slicing=settings.get("search", {}).get("slicing", "month"),
        before=study.months_before_first,
        after=study.months_after_last,
    )
    search_stage.enqueue(
        queue, slices, pages_per_slice=int(settings.get("search", {}).get("pages_per_slice", 1))
    )
    session.commit()

    search_result = search_stage.run(session, client, name, dry_run=dry_run)
    summary.search_calls = search_result.calls
    summary.search_slices = search_result.processed

    # Steps 2 and 3 - cheap in units, always worth doing.
    summary.videos = videos_stage.run(session, client, name, dry_run=dry_run).items
    summary.channels = channels_stage.run(session, client, name, dry_run=dry_run).items

    # Weekly snapshot, decided per video, which is what later calibrates the score.
    if not dry_run:
        after_days = int(settings.get("refresh", {}).get("after_days", REFRESH_AFTER_DAYS))
        due = videos_due_for_refresh(session, name, after_days=after_days)
        if due:
            logger.info("refreshing %d due video(s)", len(due))
            summary.refreshed = videos_stage.run(
                session, client, name, video_ids=due
            ).items

    # Step 4 - comments, down to the unit reserve, guarded by disk budget.
    skip_comments = os.environ.get("YTC_SKIP_COMMENTS", "").lower() in {"1", "true", "yes"}
    max_db_bytes = int(settings.get("storage", {}).get("max_db_bytes", 0))
    db_bytes = None if dry_run or skip_comments or max_db_bytes <= 0 else database_size_bytes(session)
    if not dry_run and skip_comments:
        logger.warning("skipping comments stage: YTC_SKIP_COMMENTS is set")
    elif not dry_run and max_db_bytes > 0 and db_bytes is not None and db_bytes >= max_db_bytes:
        logger.warning(
            "skipping comments stage: database size %d bytes reached limit %d bytes",
            db_bytes,
            max_db_bytes,
        )
    else:
        reserve = int(settings.get("quota", {}).get("units_reserve", 1_000))
        if cohort_cfg is not None:
            summary.cohort_comments = cohort_stage.collect_cohort_comments(
                session, client, cohort_cfg, reserve=reserve, dry_run=dry_run
            ).items
        summary.comments = comments_stage.run(
            session, client, name,
            min_comments=int(settings.get("comments", {}).get("min_comments", 30)),
            max_threads_per_video=int(
                settings.get("comments", {}).get("max_threads_per_video", 50_000)
            ),
            reserve=reserve,
            dry_run=dry_run,
            compact=bool(settings.get("comments", {}).get("compact_on_complete", True)),
            top_n_per_slice=int(settings.get("comments", {}).get("top_n_per_slice", 10)),
        ).items

    # Rebuild, which needs no network at all.
    summary.game_months = tables.build(session, name)["yt_game_month"]
    summary.attention_rows = attention_module.build(session, name)

    progress = queue.progress("search")
    summary.slices_remaining = progress["pending"] + progress["running"]
    summary.days_remaining = day_estimate(
        summary.slices_remaining, client.tracker.limits.usable_search_calls
    )
    summary.quota = client.tracker.summary()

    session.commit()
    return summary
