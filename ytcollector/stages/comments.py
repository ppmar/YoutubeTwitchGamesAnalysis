"""Step 4 — comment timestamps (SPEC section 5).

Comments are the only natively dated signal YouTube exposes, which makes them the
backbone of the attention score. Three constraints shape this stage:

- **The history must be complete.** ``order=time`` returns the newest first, so a
  cap amputates the *beginning* of a video's life — exactly the part that matters.
  A video that hits the cap is marked truncated and falls back to method B.
- **Minimise what is kept.** Only the timestamp, the like and reply counts. No
  author, no author id, no text. The comment id is hashed so duplicates can be
  spotted without storing a reversible identifier.
- **Resume mid-video.** A popular video can outlive the day's budget; the page
  token is stored so tomorrow continues instead of starting over.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import delete, func, insert, select
from sqlalchemy.orm import Session

from ytcollector.client import ApiError, QuotaExceededError, YouTubeClient
from ytcollector.models import (
    Comment,
    Game,
    GameVideo,
    Task,
    VideoCommentDay,
    VideoCommentState,
    VideoSnapshot,
)
from ytcollector.planning import _month_index, day_estimate
from ytcollector.quota import QuotaExhausted
from ytcollector.stages.search import StageResult
from ytcollector.stages.videos import _parse_time
from ytcollector.tasks import PENDING, SKIPPED, TaskQueue

logger = logging.getLogger("ytcollector.comments")

KIND = "comments"
PAGE_SIZE = 100


def hash_comment_id(comment_id: str) -> str:
    """One-way hash: enough to deduplicate, useless for re-identification."""
    return hashlib.sha256(comment_id.encode()).hexdigest()


def eligible_videos(
    session: Session,
    study: str,
    min_comments: int = 30,
    max_comments: int | None = None,
) -> list[tuple[str, str, int]]:
    """Videos worth collecting, as ``(game_id, video_id, view_count)``.

    Only matched videos with enough comments for the distribution to mean
    anything, and not already finished, truncated or disabled. Ordered by views
    inside each game, then interleaved across games so no single game eats the
    whole budget.
    """
    newest = (
        select(VideoSnapshot.video_id, func.max(VideoSnapshot.collected_at).label("collected_at"))
        .group_by(VideoSnapshot.video_id)
        .subquery()
    )
    filters = [
        VideoSnapshot.collected_at == newest.c.collected_at,
        GameVideo.study == study,
        GameVideo.title_match.is_(True),
        GameVideo.source.is_(None) | (GameVideo.source != "cohort"),
        VideoSnapshot.comment_count >= min_comments,
        # Collection state lives on the video, never on a snapshot.
        VideoSnapshot.video_id.notin_(
            select(VideoCommentState.video_id).where(
                VideoCommentState.disabled.is_(True)
                | VideoCommentState.truncated.is_(True)
                | VideoCommentState.complete.is_(True)
            )
        ),
    ]
    if max_comments is not None:
        filters.append(VideoSnapshot.comment_count <= max_comments)

    rows = session.execute(
        select(GameVideo.game_id, VideoSnapshot.video_id, VideoSnapshot.view_count)
        .join(newest, VideoSnapshot.video_id == newest.c.video_id)
        .join(GameVideo, GameVideo.video_id == VideoSnapshot.video_id)
        .where(*filters)
        .distinct()
    ).all()

    by_game: dict[str, list[tuple[str, str, int]]] = {}
    for game_id, video_id, views in rows:
        by_game.setdefault(game_id, []).append((game_id, video_id, views or 0))
    for items in by_game.values():
        items.sort(key=lambda t: -t[2])

    # Round-robin across games: one video each, then the next, and so on.
    interleaved: list[tuple[str, str, int]] = []
    seen: set[str] = set()
    for index in range(max((len(v) for v in by_game.values()), default=0)):
        for game_id in sorted(by_game):
            items = by_game[game_id]
            if index < len(items) and items[index][1] not in seen:
                seen.add(items[index][1])
                interleaved.append(items[index])
    return interleaved


def _slice_distance(period_start: str, peak_month: str | None) -> int:
    if not peak_month:
        return 0
    return abs(_month_index(period_start) - _month_index(peak_month))


def sampled_videos(
    session: Session,
    study: str,
    *,
    min_comments: int = 30,
    max_comments: int | None = None,
    top_n_per_slice: int = 10,
    games: list[str] | None = None,
) -> tuple[list[tuple[str, str, int]], set[str]]:
    """Stratified F6 sample: top ``top_n_per_slice`` videos by views per (game, slice).

    Returns ``(pending_ordered, all_sampled_ids)``. Ordering alternates
    round-robin across enabled games, walking each game's slices outward from
    its Twitch peak month and descending by views inside each slice.
    """
    if top_n_per_slice <= 0:
        return [], set()

    newest = (
        select(VideoSnapshot.video_id, func.max(VideoSnapshot.collected_at).label("collected_at"))
        .group_by(VideoSnapshot.video_id)
        .subquery()
    )
    filters = [
        VideoSnapshot.collected_at == newest.c.collected_at,
        GameVideo.study == study,
        GameVideo.title_match.is_(True),
        GameVideo.source != "cohort",
        Game.study == study,
        Game.game_id == GameVideo.game_id,
        Game.enabled.is_(True),
        VideoSnapshot.comment_count >= min_comments,
        VideoSnapshot.video_id.notin_(
            select(VideoCommentState.video_id).where(VideoCommentState.disabled.is_(True))
        ),
    ]
    if max_comments is not None:
        filters.append(VideoSnapshot.comment_count <= max_comments)
    if games:
        filters.append(GameVideo.game_id.in_(games))

    rows = session.execute(
        select(
            GameVideo.game_id,
            GameVideo.period_start,
            VideoSnapshot.video_id,
            VideoSnapshot.view_count,
            Game.peak_month,
            Game.first_month,
        )
        .join(newest, VideoSnapshot.video_id == newest.c.video_id)
        .join(GameVideo, GameVideo.video_id == VideoSnapshot.video_id)
        .join(Game, (Game.study == GameVideo.study) & (Game.game_id == GameVideo.game_id))
        .where(*filters)
        .distinct()
    ).all()

    by_slice: dict[tuple[str, str], dict[str, int]] = {}
    anchor_by_game: dict[str, str | None] = {}
    for game_id, period_start, video_id, views, peak_month, first_month in rows:
        key = (game_id, period_start)
        bucket = by_slice.setdefault(key, {})
        value = int(views or 0)
        if video_id not in bucket or value > bucket[video_id]:
            bucket[video_id] = value
        anchor_by_game.setdefault(game_id, peak_month or first_month)

    slices_by_game: dict[str, list[str]] = {}
    for game_id, period_start in by_slice:
        slices_by_game.setdefault(game_id, []).append(period_start)

    ordered_by_game: dict[str, list[tuple[str, str, int]]] = {}
    for game_id, periods in slices_by_game.items():
        peak = anchor_by_game.get(game_id)
        periods.sort(key=lambda p: (_slice_distance(p, peak), p))
        game_items: list[tuple[str, str, int]] = []
        seen_in_game: set[str] = set()
        for period_start in periods:
            candidates = sorted(
                by_slice[(game_id, period_start)].items(),
                key=lambda kv: (-kv[1], kv[0]),
            )[:top_n_per_slice]
            for video_id, views in candidates:
                if video_id not in seen_in_game:
                    seen_in_game.add(video_id)
                    game_items.append((game_id, video_id, views))
        ordered_by_game[game_id] = game_items

    ordered_sample: list[tuple[str, str, int]] = []
    seen_global: set[str] = set()
    max_len = max((len(items) for items in ordered_by_game.values()), default=0)
    for index in range(max_len):
        for game_id in sorted(ordered_by_game):
            items = ordered_by_game[game_id]
            if index < len(items) and items[index][1] not in seen_global:
                seen_global.add(items[index][1])
                ordered_sample.append(items[index])

    all_sampled_ids = {video_id for _, video_id, _ in ordered_sample}
    finished_ids = set(
        session.scalars(
            select(VideoCommentState.video_id).where(
                VideoCommentState.complete.is_(True) | VideoCommentState.truncated.is_(True)
            )
        )
    )
    pending_ordered = [item for item in ordered_sample if item[1] not in finished_ids]
    return pending_ordered, all_sampled_ids


def reconcile_queue(
    queue: TaskQueue,
    sampled_ids: set[str],
    ordered_pending: list[tuple[str, str, int]],
) -> int:
    """Move out-of-sample pending comment tasks to ``skipped`` and refresh priorities."""
    priority_by_key = {f"video:{video_id}": idx for idx, (_, video_id, _) in enumerate(ordered_pending)}
    tasks = list(
        queue.session.scalars(
            select(Task).where(
                Task.study == queue.study,
                Task.kind == KIND,
                Task.status.in_([PENDING, SKIPPED]),
            )
        )
    )
    newly_skipped = 0
    for task in tasks:
        video_id = task.task_key.removeprefix("video:")
        if video_id not in sampled_ids:
            if task.status == PENDING:
                task.status = SKIPPED
                newly_skipped += 1
        elif task.task_key in priority_by_key:
            task.priority = priority_by_key[task.task_key]
            if task.status == SKIPPED:
                task.status = PENDING
    queue.session.flush()
    return newly_skipped


def plan_comment_sample(
    session: Session,
    study: str,
    *,
    min_comments: int = 30,
    max_comments: int = 50_000,
    top_n_per_slice: int = 10,
    games: list[str] | None = None,
    units_per_day: int = 8_500,
) -> dict[str, Any]:
    """Estimate the unit cost and days needed to collect the F6 comment sample."""
    pending_ordered, all_sampled = sampled_videos(
        session,
        study,
        min_comments=min_comments,
        max_comments=max_comments,
        top_n_per_slice=top_n_per_slice,
        games=games,
    )
    newest = (
        select(VideoSnapshot.video_id, func.max(VideoSnapshot.collected_at).label("collected_at"))
        .group_by(VideoSnapshot.video_id)
        .subquery()
    )
    counts_by_video: dict[str, int] = {}
    if all_sampled:
        for video_id, comment_count in session.execute(
            select(VideoSnapshot.video_id, VideoSnapshot.comment_count)
            .join(
                newest,
                (VideoSnapshot.video_id == newest.c.video_id)
                & (VideoSnapshot.collected_at == newest.c.collected_at),
            )
            .where(VideoSnapshot.video_id.in_(all_sampled))
        ).all():
            counts_by_video[video_id] = int(comment_count or 0)

    complete_ids = set(
        session.scalars(
            select(VideoCommentState.video_id).where(
                VideoCommentState.video_id.in_(all_sampled) if all_sampled else False,
                VideoCommentState.complete.is_(True),
                VideoCommentState.truncated.is_(False),
                VideoCommentState.disabled.is_(False),
            )
        )
    )

    per_game: dict[str, dict[str, int]] = {}
    pending_set = {video_id for _, video_id, _ in pending_ordered}
    # Assign each sampled video to the game that claimed it in the queue ordering.
    assigned_game: dict[str, str] = {}
    for game_id, video_id, _ in pending_ordered:
        assigned_game.setdefault(video_id, game_id)
    if len(assigned_game) < len(all_sampled):
        for game_id, video_id in session.execute(
            select(GameVideo.game_id, GameVideo.video_id).where(
                GameVideo.study == study,
                GameVideo.title_match.is_(True),
                GameVideo.source != "cohort",
                GameVideo.video_id.in_(all_sampled),
            )
        ).all():
            assigned_game.setdefault(video_id, game_id)

    total_units = 0
    for video_id in sorted(all_sampled):
        game_id = assigned_game.get(video_id, "unknown")
        bucket = per_game.setdefault(
            game_id,
            {"sample_videos": 0, "complete_videos": 0, "remaining_videos": 0, "estimated_units": 0},
        )
        bucket["sample_videos"] += 1
        if video_id in complete_ids:
            bucket["complete_videos"] += 1
        if video_id in pending_set:
            bucket["remaining_videos"] += 1
            units = (counts_by_video.get(video_id, 0) + PAGE_SIZE - 1) // PAGE_SIZE
            bucket["estimated_units"] += units
            total_units += units

    effective_daily = max(1, units_per_day)
    return {
        "top_n_per_slice": top_n_per_slice,
        "sample_videos": len(all_sampled),
        "complete_videos": len(complete_ids),
        "remaining_videos": len(pending_ordered),
        "estimated_units": total_units,
        "units_per_day": effective_daily,
        "estimated_days": day_estimate(total_units, effective_daily),
        "by_game": per_game,
    }


def coverage_stats(
    session: Session,
    study: str,
    *,
    min_comments: int = 30,
    max_comments: int = 50_000,
    top_n_per_slice: int = 10,
) -> dict[str, Any]:
    """Sample count and view-weighted coverage, globally and per game (F6)."""
    _, all_sampled = sampled_videos(
        session,
        study,
        min_comments=min_comments,
        max_comments=max_comments,
        top_n_per_slice=top_n_per_slice,
    )
    newest = (
        select(VideoSnapshot.video_id, func.max(VideoSnapshot.collected_at).label("collected_at"))
        .group_by(VideoSnapshot.video_id)
        .subquery()
    )
    complete_ids = set(
        session.scalars(
            select(VideoCommentState.video_id).where(
                VideoCommentState.complete.is_(True),
                VideoCommentState.truncated.is_(False),
                VideoCommentState.disabled.is_(False),
            )
        )
    )
    rows = session.execute(
        select(GameVideo.game_id, VideoSnapshot.video_id, VideoSnapshot.view_count)
        .join(newest, VideoSnapshot.video_id == newest.c.video_id)
        .join(GameVideo, GameVideo.video_id == VideoSnapshot.video_id)
        .where(
            VideoSnapshot.collected_at == newest.c.collected_at,
            GameVideo.study == study,
            GameVideo.title_match.is_(True),
            GameVideo.source != "cohort",
        )
        .distinct()
    ).all()

    views_by_video: dict[str, int] = {}
    views_total_by_game: dict[str, int] = {}
    views_complete_by_game: dict[str, int] = {}
    seen_pair: set[tuple[str, str]] = set()
    for game_id, video_id, views in rows:
        value = int(views or 0)
        views_by_video[video_id] = value
        pair = (game_id, video_id)
        if pair in seen_pair:
            continue
        seen_pair.add(pair)
        views_total_by_game[game_id] = views_total_by_game.get(game_id, 0) + value
        if video_id in complete_ids:
            views_complete_by_game[game_id] = views_complete_by_game.get(game_id, 0) + value

    views_total = sum(views_by_video.values())
    views_complete = sum(v for vid, v in views_by_video.items() if vid in complete_ids)
    per_game = {
        game_id: {
            "viewsTotal": total,
            "viewsComplete": views_complete_by_game.get(game_id, 0),
            "viewCoverage": (
                round(views_complete_by_game.get(game_id, 0) / total, 4) if total > 0 else 0.0
            ),
        }
        for game_id, total in views_total_by_game.items()
    }
    return {
        "sampleVideos": len(all_sampled),
        "sampleComplete": len(all_sampled & complete_ids),
        "viewsTotal": views_total,
        "viewsComplete": views_complete,
        "viewCoverage": round(views_complete / views_total, 4) if views_total > 0 else 0.0,
        "byGame": per_game,
    }


def enqueue(queue: TaskQueue, videos: list[tuple[str, str, int]]) -> int:
    existing = set(
        queue.session.scalars(
            select(Task.task_key).where(Task.study == queue.study, Task.kind == KIND)
        )
    )
    new_tasks = []
    for priority, (game_id, video_id, views) in enumerate(videos):
        task_key = f"video:{video_id}"
        if task_key in existing:
            continue
        existing.add(task_key)
        new_tasks.append(
            Task(
                study=queue.study,
                kind=KIND,
                task_key=task_key,
                payload={"game_id": game_id, "video_id": video_id, "view_count": views},
                priority=priority,
                status=PENDING,
            )
        )
    if new_tasks:
        queue.session.add_all(new_tasks)
        queue.session.flush()
    return len(new_tasks)


def _extract_page_rows(video_id: str, response: dict) -> dict[tuple[str, str], dict]:
    """Turn one commentThreads page into deduplicated comment row dicts."""
    now = datetime.now(UTC)
    unique: dict[tuple[str, str], dict] = {}
    for item in response.get("items") or []:
        top = ((item.get("snippet") or {}).get("topLevelComment") or {}).get("snippet") or {}
        published = _parse_time(top.get("publishedAt"))
        if published is None:
            continue
        comment_hash = hash_comment_id(str(item.get("id")))
        unique[(video_id, comment_hash)] = {
            "video_id": video_id,
            "comment_id_hash": comment_hash,
            "comment_published_at": published,
            "like_count": top.get("likeCount"),
            "reply_count": (item.get("snippet") or {}).get("totalReplyCount"),
            "collected_at": now,
        }
    return unique


def _store_page(session: Session, video_id: str, response: dict) -> int:
    """Persist one page of threads. Timestamps only.

    Written as one bulk insert that ignores duplicates, never a merge per row: a
    popular video carries tens of thousands of comments, and merging each one
    would issue a SELECT apiece and keep every object in the session until the
    process ran out of memory.
    """
    unique = _extract_page_rows(video_id, response)
    if not unique:
        return 0
    session.execute(_insert_ignoring_duplicates(session), list(unique.values()))
    return len(unique)


def _store_page_with_new_count(session: Session, video_id: str, response: dict) -> tuple[int, int]:
    """Persist one page and return ``(page_valid_count, newly_inserted_count)``."""
    unique = _extract_page_rows(video_id, response)
    if not unique:
        return 0, 0
    hashes = {comment_hash for _, comment_hash in unique}
    existing = set(
        session.scalars(
            select(Comment.comment_id_hash).where(
                Comment.video_id == video_id,
                Comment.comment_id_hash.in_(hashes),
            )
        )
    )
    session.execute(_insert_ignoring_duplicates(session), list(unique.values()))
    return len(unique), len(hashes - existing)


def _insert_ignoring_duplicates(session: Session) -> Any:
    """An INSERT that skips rows already stored, for the session's dialect."""
    dialect = session.get_bind().dialect.name
    if dialect == "postgresql":
        from sqlalchemy.dialects.postgresql import insert as pg_insert

        statement = pg_insert(Comment)
        return statement.on_conflict_do_nothing(
            index_elements=["video_id", "comment_id_hash"]
        )
    if dialect == "sqlite":
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        statement = sqlite_insert(Comment)
        return statement.on_conflict_do_nothing(
            index_elements=["video_id", "comment_id_hash"]
        )
    return insert(Comment)


def _day_expr(session: Session) -> Any:
    if session.get_bind().dialect.name == "postgresql":
        return func.to_char(func.timezone("UTC", Comment.comment_published_at), "YYYY-MM-DD")
    return func.strftime("%Y-%m-%d", Comment.comment_published_at)


def rollup_video_days(session: Session, video_id: str, *, compact: bool = False) -> int:
    """Aggregate one video's raw comments into ``video_comment_days``.

    When ``compact`` is true, raw rows in ``comments`` are deleted only after
    verifying the daily rollup total matches the raw row count.
    """
    day_col = _day_expr(session)
    rows = session.execute(
        select(
            day_col.label("day"),
            func.count(),
            func.coalesce(func.sum(Comment.like_count), 0),
            func.coalesce(func.sum(Comment.reply_count), 0),
        )
        .where(Comment.video_id == video_id)
        .group_by(day_col)
    ).all()
    if not rows:
        existing = session.scalar(
            select(func.coalesce(func.sum(VideoCommentDay.n_comments), 0)).where(
                VideoCommentDay.video_id == video_id
            )
        )
        return int(existing or 0)

    raw_count = sum(int(count) for _, count, _, _ in rows)
    total_in_table = int(
        session.scalar(
            select(func.count()).select_from(Comment).where(Comment.video_id == video_id)
        )
        or 0
    )
    if raw_count != total_in_table:
        raise RuntimeError(
            f"comment rollup mismatch for {video_id}: {raw_count} grouped != {total_in_table} raw"
        )

    session.execute(delete(VideoCommentDay).where(VideoCommentDay.video_id == video_id))
    session.execute(
        insert(VideoCommentDay),
        [
            {
                "video_id": video_id,
                "day": str(day),
                "n_comments": int(count),
                "likes_sum": int(likes),
                "replies_sum": int(replies),
            }
            for day, count, likes, replies in rows
            if day is not None
        ],
    )
    session.flush()

    if compact:
        session.execute(delete(Comment).where(Comment.video_id == video_id))
        session.flush()
    return raw_count


def compact_completed_videos(session: Session, *, dry_run: bool = False) -> tuple[int, int]:
    """Roll up and delete raw comment rows for finished, non-cohort videos."""
    cohort_videos = (
        select(GameVideo.video_id).where(GameVideo.source == "cohort").distinct()
    )
    video_ids = list(
        session.scalars(
            select(Comment.video_id)
            .where(
                Comment.video_id.in_(
                    select(VideoCommentState.video_id).where(
                        VideoCommentState.complete.is_(True)
                        | VideoCommentState.truncated.is_(True)
                    )
                ),
                Comment.video_id.notin_(cohort_videos),
            )
            .distinct()
            .order_by(Comment.video_id)
        )
    )
    if not video_ids:
        return 0, 0
    if dry_run:
        row_count = int(
            session.scalar(
                select(func.count())
                .select_from(Comment)
                .where(Comment.video_id.in_(video_ids))
            )
            or 0
        )
        return len(video_ids), row_count

    compacted_rows = 0
    for index, video_id in enumerate(video_ids, start=1):
        compacted_rows += rollup_video_days(session, video_id, compact=True)
        if index % 25 == 0:
            session.commit()
    session.commit()
    return len(video_ids), compacted_rows


def mark_state(
    session: Session,
    video_id: str,
    *,
    disabled: bool | None = None,
    truncated: bool | None = None,
    complete: bool | None = None,
    stored: int | None = None,
) -> VideoCommentState:
    """Record how far the comment collection got, on the video itself.

    Kept out of ``video_snapshots`` on purpose: a later snapshot would reset it
    and silently hand an amputated history back to method A
    (SPEC_CALIBRATION 3.1).
    """
    state = session.get(VideoCommentState, video_id)
    if state is None:
        state = VideoCommentState(video_id=video_id)
        session.add(state)

    if disabled is not None:
        state.disabled = disabled
    if truncated is not None:
        state.truncated = truncated
        if truncated:
            # A truncated history is not a complete one, whatever came before.
            state.complete = False
    if complete is not None:
        state.complete = complete
    if stored:
        state.n_stored = (state.n_stored or 0) + stored

    bounds = session.execute(
        select(func.min(Comment.comment_published_at), func.max(Comment.comment_published_at))
        .where(Comment.video_id == video_id)
    ).one()
    oldest, newest = bounds
    if oldest is None and newest is None:
        day_oldest, day_newest = session.execute(
            select(func.min(VideoCommentDay.day), func.max(VideoCommentDay.day)).where(
                VideoCommentDay.video_id == video_id
            )
        ).one()
        if day_oldest is not None:
            oldest = datetime.fromisoformat(f"{day_oldest}T00:00:00+00:00")
        if day_newest is not None:
            newest = datetime.fromisoformat(f"{day_newest}T00:00:00+00:00")
    state.oldest_comment_at, state.newest_comment_at = oldest, newest
    state.last_fetched_at = datetime.now(UTC)
    session.flush()
    return state


def collect_video(
    session: Session,
    client: YouTubeClient,
    video_id: str,
    page_token: str | None = None,
    max_threads: int = 50_000,
    reserve: int = 1_000,
    start_page: int = 0,
    on_page: Callable[[str | None], None] | None = None,
    compact: bool = False,
    incremental: bool = False,
) -> tuple[int, str | None, str]:
    """Walk a video's comment pages.

    Returns ``(stored, next_page_token, outcome)`` where outcome is ``complete``,
    ``paused``, ``truncated`` or ``disabled``. When ``incremental`` is true,
    stops at the first non-empty page whose comment hashes are all already known.
    """
    stored = 0
    pages = max_threads // PAGE_SIZE
    remaining_pages = max(0, pages - start_page)
    if remaining_pages == 0:
        mark_state(session, video_id, truncated=True, stored=0)
        rollup_video_days(session, video_id, compact=compact)
        return 0, page_token, "truncated"

    for _ in range(remaining_pages):
        try:
            response = client.comment_threads(
                video_id=video_id, page_token=page_token, max_results=PAGE_SIZE, reserve=reserve
            )
        except QuotaExceededError:
            raise
        except ApiError as exc:
            if exc.status == 403 and exc.reason == "commentsDisabled":
                # Comments are off for this video: flag it and move on.
                mark_state(session, video_id, disabled=True)
                return stored, None, "disabled"
            raise

        if incremental:
            total_in_page, new_in_page = _store_page_with_new_count(session, video_id, response)
            stored += new_in_page
            stop_known = total_in_page > 0 and new_in_page == 0
        else:
            stored += _store_page(session, video_id, response)
            stop_known = False

        page_token = response.get("nextPageToken")
        if on_page is not None:
            on_page(None if stop_known else page_token)
        # Commit each page so a long video does not hold one huge transaction and
        # keeps the resume cursor durable if the next page hits quota.
        # No expunge: the page is bulk-inserted at Core level and creates no ORM
        # objects, while expunging would detach the Task this loop still holds.
        session.commit()
        if stop_known or not page_token:
            mark_state(session, video_id, complete=True, stored=stored)
            rollup_video_days(session, video_id, compact=compact)
            return stored, None, "complete"

    # The cap was reached, so the earliest comments are missing. The video can no
    # longer carry method A and is handed to the decay kernel instead.
    mark_state(session, video_id, truncated=True, stored=stored)
    rollup_video_days(session, video_id, compact=compact)
    return stored, page_token, "truncated"


def run(
    session: Session,
    client: YouTubeClient,
    study: str,
    min_comments: int = 30,
    max_threads_per_video: int = 50_000,
    games: list[str] | None = None,
    reserve: int = 1_000,
    limit: int | None = None,
    dry_run: bool = False,
    compact: bool = False,
    top_n_per_slice: int | None = None,
    incremental: bool = False,
) -> StageResult:
    queue = TaskQueue(session, study)
    if top_n_per_slice is not None:
        videos, all_sampled = sampled_videos(
            session,
            study,
            min_comments=min_comments,
            max_comments=max_threads_per_video,
            top_n_per_slice=top_n_per_slice,
            games=games,
        )
        reconcile_queue(queue, all_sampled, videos)
    else:
        videos = eligible_videos(
            session, study, min_comments, max_comments=max_threads_per_video
        )
        if games:
            videos = [v for v in videos if v[0] in set(games)]
    enqueue(queue, videos)
    session.commit()

    result = StageResult()
    if dry_run:
        result.processed = queue.count(KIND, status="pending")
        logger.info("would collect comments for %d videos", result.processed)
        return result

    while limit is None or result.processed < limit:
        if client.tracker.remaining_units(reserve=reserve) <= 0:
            result.stopped_on_quota = True
            break

        task = queue.claim(KIND)
        if task is None:
            break

        video_id = task.payload["video_id"]
        start_page = int((task.payload or {}).get("pages_fetched", 0))

        def _on_page(next_token: str | None, _task: Task = task) -> None:
            payload = dict(_task.payload or {})
            payload["pages_fetched"] = int(payload.get("pages_fetched", 0)) + 1
            _task.payload = payload
            _task.cursor = next_token

        try:
            stored, token, outcome = collect_video(
                session,
                client,
                video_id,
                page_token=task.cursor,
                max_threads=max_threads_per_video,
                reserve=reserve,
                start_page=start_page,
                on_page=_on_page,
                compact=compact,
                incremental=incremental,
            )
            result.items += stored
            result.processed += 1
            if outcome == "paused":
                queue.pause(task, cursor=token)
            else:
                queue.complete(task)
        except (QuotaExhausted, QuotaExceededError):
            # Keep the latest committed page token: tomorrow resumes this video mid-way.
            queue.pause(task, cursor=task.cursor)
            result.stopped_on_quota = True
            break
        except ApiError as exc:
            if exc.status == 400 and exc.reason == "invalidPageToken" and task.cursor:
                logger.warning("comments %s had stale page token; resetting cursor", video_id)
                payload = dict(task.payload or {})
                payload["pages_fetched"] = 0
                task.payload = payload
                queue.pause(task, cursor=None)
            else:
                queue.fail(task, str(exc))
                result.errors += 1
                logger.warning("comments %s failed: %s", video_id, exc)
        except Exception as exc:  # noqa: BLE001 - recorded, not swallowed
            queue.fail(task, str(exc))
            result.errors += 1
            logger.warning("comments %s failed: %s", video_id, exc)

        session.commit()

    session.commit()
    return result


def monthly_counts(session: Session, video_id: str) -> dict[str, int]:
    """Comments per ``YYYY-MM`` for one video: the input to the attention score."""
    day_rows = session.execute(
        select(VideoCommentDay.day, VideoCommentDay.n_comments).where(
            VideoCommentDay.video_id == video_id
        )
    ).all()
    if day_rows:
        counts: dict[str, int] = {}
        for day, total in day_rows:
            key = str(day)[:7]
            counts[key] = counts.get(key, 0) + int(total)
        return counts

    rows = session.scalars(
        select(Comment.comment_published_at).where(Comment.video_id == video_id)
    )
    counts = {}
    for published in rows:
        if published.tzinfo is None:
            published = published.replace(tzinfo=UTC)
        key = published.astimezone(UTC).strftime("%Y-%m")
        counts[key] = counts.get(key, 0) + 1
    return counts


def _now() -> datetime:
    return datetime.now(UTC)
