"""Calibration cohort enrollment, snapshot tracking, and comments (SPEC_CALIBRATION C1).

Fresh videos are enrolled shortly after publication and re-snapshotted on an
age-based schedule so view and comment curves can be observed directly rather
than inferred from years-old cumulative counters.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ytcollector import config as config_module
from ytcollector.client import ApiError, QuotaExceededError, YouTubeClient
from ytcollector.config import ConfigError
from ytcollector.derive import match_game
from ytcollector.models import CohortVideo, Game, GameVideo, VideoSnapshot
from ytcollector.quota import QuotaExhausted
from ytcollector.stages import comments as comments_stage
from ytcollector.stages import videos as videos_stage
from ytcollector.stages.search import StageResult

logger = logging.getLogger("ytcollector.cohort")

BATCH_SIZE = 50
MAX_MISSED_CHECKS = 3
INTERMEDIATE_COMMENTS_DAYS = 14


@dataclass(frozen=True)
class ScheduleRule:
    until_age: int
    every: int


@dataclass(frozen=True)
class CohortConfig:
    cohort: str
    study: str
    games: list[str]
    enrollment_days: int = 14
    videos_per_game_per_day: int = 10
    window_hours: int = 48
    discovery_order: str = "viewCount"
    tracking_days: int = 56
    snapshot_schedule: list[ScheduleRule] = field(
        default_factory=lambda: [
            ScheduleRule(14, 1),
            ScheduleRule(28, 2),
            ScheduleRule(56, 7),
        ]
    )
    search_calls_per_day: int = 6
    units_per_day: int = 500


@dataclass
class CohortEnrollResult:
    enrolled: int = 0
    search_calls: int = 0
    video_calls: int = 0
    stopped_on_quota: bool = False
    window_closed: bool = False


@dataclass
class CohortTrackResult:
    tracked: int = 0
    done: int = 0
    lost: int = 0
    calls: int = 0
    stopped_on_quota: bool = False


def _as_utc(moment: datetime) -> datetime:
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)


def load_cohort(name: str = "calibration", directory: Path | None = None) -> CohortConfig:
    """Load a cohort YAML definition from ``config/cohorts/<name>.yml``."""
    cohorts_dir = directory or (config_module.CONFIG_DIR / "cohorts")
    path = cohorts_dir / f"{name}.yml"
    if not path.is_file():
        raise ConfigError(f"cohort config not found: {path}")
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ConfigError(f"invalid cohort config: {path}")

    games = [str(g) for g in (raw.get("games") or []) if str(g).strip()]
    if not raw.get("study") or not games:
        raise ConfigError(f"cohort config requires study and games: {path}")

    discovery = raw.get("discovery") or {}
    budget = raw.get("budget") or {}
    schedule_raw = raw.get("snapshot_schedule") or [
        {"until_age": 14, "every": 1},
        {"until_age": 28, "every": 2},
        {"until_age": 56, "every": 7},
    ]
    schedule = sorted(
        [
            ScheduleRule(until_age=int(item["until_age"]), every=max(1, int(item["every"])))
            for item in schedule_raw
        ],
        key=lambda r: r.until_age,
    )
    return CohortConfig(
        cohort=str(raw.get("cohort") or name),
        study=str(raw["study"]),
        games=games,
        enrollment_days=max(1, int(raw.get("enrollment_days", 14))),
        videos_per_game_per_day=max(1, int(raw.get("videos_per_game_per_day", 10))),
        window_hours=max(1, int(discovery.get("window_hours", 48))),
        discovery_order=str(discovery.get("order", "viewCount")),
        tracking_days=max(1, int(raw.get("tracking_days", 56))),
        snapshot_schedule=schedule,
        search_calls_per_day=max(0, int(budget.get("search_calls_per_day", 6))),
        units_per_day=max(0, int(budget.get("units_per_day", 500))),
    )


def schedule_interval_days(age_days: float, schedule: list[ScheduleRule]) -> int:
    """Return the snapshot interval in days for a video of age ``age_days``."""
    for rule in schedule:
        if age_days <= rule.until_age:
            return rule.every
    return schedule[-1].every if schedule else 7


def is_due_for_snapshot(
    row: CohortVideo,
    published_at: datetime | None,
    now: datetime,
    schedule: list[ScheduleRule],
) -> bool:
    """Whether a tracked cohort video needs a snapshot at ``now``."""
    if row.status != "tracking":
        return False
    now_utc = _as_utc(now)
    if row.last_tracked_at is None:
        return True
    last_utc = _as_utc(row.last_tracked_at)
    until_utc = _as_utc(row.tracking_until)
    if now_utc >= until_utc:
        return last_utc < until_utc
    anchor = _as_utc(published_at or row.enrolled_at)
    age_days = max(0.0, (now_utc - anchor).total_seconds() / 86400.0)
    every = schedule_interval_days(age_days, schedule)
    return (now_utc - last_utc) >= timedelta(days=every)


def _published_by_video(session: Session, video_ids: list[str]) -> dict[str, datetime]:
    if not video_ids:
        return {}
    rows = session.execute(
        select(VideoSnapshot.video_id, func.min(VideoSnapshot.published_at))
        .where(
            VideoSnapshot.video_id.in_(video_ids),
            VideoSnapshot.published_at.isnot(None),
        )
        .group_by(VideoSnapshot.video_id)
    ).all()
    return {vid: _as_utc(pub) for vid, pub in rows if pub is not None}


def enroll(
    session: Session,
    client: YouTubeClient,
    config: CohortConfig,
    *,
    now: datetime | None = None,
    dry_run: bool = False,
) -> CohortEnrollResult:
    """Discover and enroll fresh matching videos into the calibration cohort."""
    now_utc = _as_utc(now or datetime.now(UTC))
    result = CohortEnrollResult()

    first_enrolled = session.scalar(
        select(func.min(CohortVideo.enrolled_at)).where(CohortVideo.cohort == config.cohort)
    )
    if first_enrolled is not None and (
        now_utc - _as_utc(first_enrolled)
    ) >= timedelta(days=config.enrollment_days):
        result.window_closed = True
        return result

    by_id = {
        row.game_id: row
        for row in session.scalars(
            select(Game).where(Game.study == config.study, Game.game_id.in_(config.games))
        )
    }
    ordered_games = [by_id[gid] for gid in config.games if gid in by_id]
    if not ordered_games:
        return result

    enrolled_ids = set(
        session.scalars(
            select(CohortVideo.video_id).where(CohortVideo.cohort == config.cohort)
        )
    )
    published_after = (now_utc - timedelta(hours=config.window_hours)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    period_start = now_utc.strftime("%Y-%m-01")
    tracking_until = now_utc + timedelta(days=config.tracking_days)

    for game in ordered_games:
        if result.search_calls >= config.search_calls_per_day:
            break
        if dry_run:
            result.search_calls += 1
            continue
        try:
            response = client.search(
                q=game.yt_query,
                published_after=published_after,
                order=config.discovery_order,
                max_results=BATCH_SIZE,
                video_category_id="20",
            )
        except (QuotaExhausted, QuotaExceededError):
            result.stopped_on_quota = True
            break
        except ApiError as exc:
            logger.warning("cohort enroll search failed for %s: %s", game.game_id, exc)
            result.search_calls += 1
            continue

        result.search_calls += 1
        candidates: list[tuple[int, str]] = []
        seen_in_page: set[str] = set()
        for rank, item in enumerate(response.get("items") or [], start=1):
            vid = str(((item.get("id") or {}).get("videoId")) or "")
            if not vid or vid in seen_in_page or vid in enrolled_ids:
                continue
            seen_in_page.add(vid)
            candidates.append((rank, vid))
        if not candidates:
            continue

        try:
            vid_response = client.videos(ids=[vid for _, vid in candidates[:BATCH_SIZE]])
        except (QuotaExhausted, QuotaExceededError):
            result.stopped_on_quota = True
            break
        except ApiError as exc:
            logger.warning("cohort enroll videos failed for %s: %s", game.game_id, exc)
            continue

        result.video_calls += 1
        items_by_id = {
            str(item.get("id")): item for item in (vid_response.get("items") or []) if item.get("id")
        }
        enrolled_for_game = 0
        for rank, vid in candidates[:BATCH_SIZE]:
            item = items_by_id.get(vid)
            if item is None:
                continue
            snap = videos_stage.build_snapshot(item, now_utc)
            matched, reason = match_game(
                game.match_terms or [],
                game.exclude_terms or [],
                title=snap.title,
                tags=snap.tags,
                description=snap.description,
            )
            if not matched:
                continue
            session.merge(snap)
            if session.get(GameVideo, (config.study, game.game_id, vid, period_start)) is None:
                session.add(
                    GameVideo(
                        study=config.study,
                        game_id=game.game_id,
                        video_id=vid,
                        period_start=period_start,
                        rank=rank,
                        source="cohort",
                        title_match=True,
                        match_reason=reason,
                        collected_at=now_utc,
                    )
                )
            age_hours = (
                max(0.0, (now_utc - _as_utc(snap.published_at)).total_seconds() / 3600.0)
                if snap.published_at is not None
                else None
            )
            session.add(
                CohortVideo(
                    cohort=config.cohort,
                    video_id=vid,
                    game_id=game.game_id,
                    enrolled_at=now_utc,
                    age_hours_at_enrollment=age_hours,
                    discovery_order=config.discovery_order,
                    discovery_rank=rank,
                    tracking_until=tracking_until,
                    status="tracking",
                    missed_checks=0,
                    last_tracked_at=now_utc,
                )
            )
            enrolled_ids.add(vid)
            enrolled_for_game += 1
            result.enrolled += 1
            if enrolled_for_game >= config.videos_per_game_per_day:
                break
        session.commit()

    session.commit()
    return result


def track(
    session: Session,
    client: YouTubeClient,
    config: CohortConfig,
    *,
    now: datetime | None = None,
    dry_run: bool = False,
) -> CohortTrackResult:
    """Take scheduled snapshots for tracked cohort videos and mark done/lost."""
    now_utc = _as_utc(now or datetime.now(UTC))
    result = CohortTrackResult()

    rows = list(
        session.scalars(
            select(CohortVideo)
            .where(CohortVideo.cohort == config.cohort, CohortVideo.status == "tracking")
            .order_by(CohortVideo.video_id)
        )
    )
    if not rows:
        return result

    pub_by_id = _published_by_video(session, [r.video_id for r in rows])
    due: list[CohortVideo] = []
    for row in rows:
        if is_due_for_snapshot(row, pub_by_id.get(row.video_id), now_utc, config.snapshot_schedule):
            due.append(row)
        elif now_utc >= _as_utc(row.tracking_until):
            row.status = "done"
            result.done += 1

    if dry_run:
        result.tracked = len(due)
        session.rollback()
        return result

    for start in range(0, len(due), BATCH_SIZE):
        batch = due[start : start + BATCH_SIZE]
        batch_ids = [row.video_id for row in batch]
        try:
            response = client.videos(ids=batch_ids)
        except (QuotaExhausted, QuotaExceededError):
            result.stopped_on_quota = True
            break
        except ApiError as exc:
            logger.warning("cohort track batch failed: %s", exc)
            continue

        result.calls += 1
        items_by_id = {
            str(item.get("id")): item for item in (response.get("items") or []) if item.get("id")
        }
        for row in batch:
            item = items_by_id.get(row.video_id)
            row.last_tracked_at = now_utc
            if item is not None:
                session.merge(videos_stage.build_snapshot(item, now_utc))
                row.missed_checks = 0
                result.tracked += 1
                if now_utc >= _as_utc(row.tracking_until):
                    row.status = "done"
                    result.done += 1
            else:
                row.missed_checks = int(row.missed_checks or 0) + 1
                if row.missed_checks >= MAX_MISSED_CHECKS:
                    row.status = "lost"
                    result.lost += 1
        session.commit()

    session.commit()
    return result


def collect_cohort_comments(
    session: Session,
    client: YouTubeClient,
    config: CohortConfig,
    *,
    now: datetime | None = None,
    reserve: int = 1_000,
    dry_run: bool = False,
) -> StageResult:
    """Collect intermediate (14d) and final comments for cohort videos without compaction."""
    now_utc = _as_utc(now or datetime.now(UTC))
    result = StageResult()
    if config.units_per_day <= 0:
        return result

    rows = list(
        session.scalars(
            select(CohortVideo)
            .where(
                CohortVideo.cohort == config.cohort,
                CohortVideo.status.in_(["tracking", "done"]),
                CohortVideo.comments_final_done.is_(False),
            )
            .order_by(CohortVideo.enrolled_at, CohortVideo.video_id)
        )
    )
    if not rows:
        return result

    pub_by_id = _published_by_video(session, [r.video_id for r in rows])
    final_due: list[CohortVideo] = []
    mid_due: list[CohortVideo] = []
    for row in rows:
        if row.status == "done":
            final_due.append(row)
        elif not row.comments_14d_done:
            anchor = pub_by_id.get(row.video_id) or _as_utc(row.enrolled_at)
            if (now_utc - anchor) >= timedelta(days=INTERMEDIATE_COMMENTS_DAYS):
                mid_due.append(row)

    candidates = [(row, True) for row in final_due] + [(row, False) for row in mid_due]
    if dry_run:
        result.processed = len(candidates)
        return result

    spent_start = int(client.tracker.peek()["units"])
    usable = int(client.tracker.limits.usable_units)
    budget_reserve = max(reserve, usable - (spent_start + config.units_per_day))

    for row, is_final in candidates:
        if client.tracker.remaining_units(reserve=budget_reserve) <= 0:
            result.stopped_on_quota = True
            break
        incremental = bool(is_final and row.comments_14d_done)
        try:
            stored, _, outcome = comments_stage.collect_video(
                session,
                client,
                row.video_id,
                reserve=budget_reserve,
                compact=False,
                incremental=incremental,
            )
        except (QuotaExhausted, QuotaExceededError):
            result.stopped_on_quota = True
            break
        except ApiError as exc:
            logger.warning("cohort comments failed for %s: %s", row.video_id, exc)
            result.errors += 1
            continue

        result.items += stored
        result.processed += 1
        if outcome in {"complete", "disabled", "truncated"}:
            if is_final:
                row.comments_final_done = True
            else:
                row.comments_14d_done = True
            session.commit()

    session.commit()
    return result


def cohort_status(
    session: Session,
    cohort_name: str = "calibration",
    config: CohortConfig | None = None,
) -> dict[str, Any]:
    """Read-only summary of a calibration cohort for CLI and web display."""
    configured = config is not None
    if config is None:
        try:
            config = load_cohort(cohort_name)
            configured = True
        except ConfigError:
            config = None

    rows = list(
        session.scalars(select(CohortVideo).where(CohortVideo.cohort == cohort_name))
    )
    video_ids = [r.video_id for r in rows]
    snapshots_total = 0
    if video_ids:
        snapshots_total = int(
            session.scalar(
                select(func.count())
                .select_from(VideoSnapshot)
                .where(VideoSnapshot.video_id.in_(video_ids))
            )
            or 0
        )

    tracking = sum(1 for r in rows if r.status == "tracking")
    done = sum(1 for r in rows if r.status == "done")
    lost = sum(1 for r in rows if r.status == "lost")
    c14 = sum(1 for r in rows if r.comments_14d_done)
    cfinal = sum(1 for r in rows if r.comments_final_done)

    by_game: dict[str, dict[str, int]] = {}
    for row in rows:
        bucket = by_game.setdefault(
            row.game_id, {"total": 0, "tracking": 0, "done": 0, "lost": 0}
        )
        bucket["total"] += 1
        if row.status in {"tracking", "done", "lost"}:
            bucket[row.status] += 1

    enrollment_days = config.enrollment_days if config is not None else 14
    enrollment_elapsed_days = 0
    enrollment_active = False
    first_enrolled_at: str | None = None
    if rows:
        first_dt = min(_as_utc(r.enrolled_at) for r in rows)
        first_enrolled_at = first_dt.isoformat()
        enrollment_elapsed_days = max(0, int((datetime.now(UTC) - first_dt).total_seconds() // 86400))
        enrollment_active = enrollment_elapsed_days < enrollment_days

    return {
        "cohort": config.cohort if config is not None else cohort_name,
        "configured": configured,
        "games": list(config.games) if config is not None else sorted(by_game),
        "total": len(rows),
        "tracking": tracking,
        "done": done,
        "lost": lost,
        "snapshotsTotal": snapshots_total,
        "snapshotsPerVideo": round(snapshots_total / len(rows), 2) if rows else 0.0,
        "comments14dDone": c14,
        "commentsFinalDone": cfinal,
        "enrollmentDays": enrollment_days,
        "enrollmentElapsedDays": enrollment_elapsed_days,
        "enrollmentActive": enrollment_active,
        "firstEnrolledAt": first_enrolled_at,
        "byGame": by_game,
    }
