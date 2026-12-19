"""A read-only web view of the collection.

SPEC section 13 puts visualisation out of scope; this was added on request. It
reads the collection database and never writes to it, and it never calls the
YouTube API, so it cannot spend quota.
"""

from __future__ import annotations

import base64
import io
import os
import secrets
import threading
import time
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ytcollector import config as config_module
from ytcollector import tables
from ytcollector import trends as trends_module
from ytcollector.attention import months_between
from ytcollector.config import database_url, load_settings, load_study
from ytcollector.db import readonly_session_scope
from ytcollector.games import load_twitch_months
from ytcollector.models import (
    ChannelSnapshot,
    Comment,
    Game,
    GameMonth,
    GameVideo,
    QuotaLedger,
    Task,
    VideoCommentDay,
    VideoCommentState,
    VideoSnapshot,
)
from ytcollector.planning import day_estimate
from ytcollector.quota import PACIFIC, QuotaLimits, QuotaTracker, exhaustion_warnings
from ytcollector.stages import cohort as cohort_stage
from ytcollector.stages import comments as comments_stage
from ytcollector.stages import search as search_stage
from ytcollector.tasks import TaskQueue
from ytcollector.web import matrix_view

HERE = Path(__file__).resolve().parent
LEADERS = ["fortnite", "call-of-duty-warzone", "apex-legends", "pubg"]
DEFAULT_CACHE_TTL = 300.0
STALL_AFTER_HOURS = 36.0
_state_cache_lock = threading.Lock()
TrendsVersion = tuple[str, int | None]
_state_cache: dict[tuple[str, str, bool], tuple[float, TrendsVersion, dict[str, Any]]] = {}


def _cache_ttl() -> float:
    raw = os.environ.get("YTC_WEB_CACHE_TTL", str(DEFAULT_CACHE_TTL))
    try:
        return max(0.0, float(raw))
    except ValueError:
        return DEFAULT_CACHE_TTL


def clear_state_cache() -> None:
    """Drop the in-process state cache (used by tests)."""
    with _state_cache_lock:
        _state_cache.clear()
        _cached_trends_frame.cache_clear()


def get_cached_state(study: str) -> dict[str, Any]:
    """Return ``collect_state`` from a short TTL cache, reading in rollback-only mode."""
    ttl = _cache_ttl()
    key = (database_url(), study, matrix_view.is_enabled())
    version = _trends_version()
    if ttl > 0:
        now = time.monotonic()
        with _state_cache_lock:
            entry = _state_cache.get(key)
            if entry is not None and entry[1] == version and (now - entry[0]) < ttl:
                return entry[2]
    with readonly_session_scope() as session:
        state = collect_state(session, study)
    if ttl > 0:
        with _state_cache_lock:
            _state_cache[key] = (time.monotonic(), version, state)
    return state

app = FastAPI(title="Collecteur Procom", docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
templates = Jinja2Templates(directory=str(HERE / "templates"))

_PUBLIC_PATHS = {"/healthz", "/healthz/collector"}


@app.middleware("http")
async def optional_basic_auth(request: Request, call_next: Any) -> Any:
    """Enforce HTTP Basic auth when both YTC_WEB_USER and YTC_WEB_PASSWORD are set."""
    expected_user = os.environ.get("YTC_WEB_USER", "")
    expected_pass = os.environ.get("YTC_WEB_PASSWORD", "")
    if not (expected_user and expected_pass) or request.url.path in _PUBLIC_PATHS:
        return await call_next(request)

    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() == "basic" and token:
        try:
            decoded = base64.b64decode(token).decode("utf-8")
            given_user, sep, given_pass = decoded.partition(":")
        except (ValueError, UnicodeDecodeError):
            sep = ""
            given_user = ""
            given_pass = ""
        if (
            sep
            and secrets.compare_digest(given_user.encode("utf-8"), expected_user.encode("utf-8"))
            and secrets.compare_digest(given_pass.encode("utf-8"), expected_pass.encode("utf-8"))
        ):
            return await call_next(request)

    return JSONResponse(
        status_code=401,
        content={"detail": "authentication required"},
        headers={"WWW-Authenticate": 'Basic realm="Procom"'},
    )


@lru_cache(maxsize=1)
def asset_version() -> str:
    """A short digest of the served assets, appended to their URLs.

    The page is rendered per request, but the browser keeps `app.js` and
    `app.css` as long as its heuristics allow: after a deploy that means new
    markup driven by an old script, which leaves every panel open at once
    because the tab code is not there yet. A version in the query string makes
    the URL change whenever the file does.
    """
    import hashlib

    digest = hashlib.sha256()
    for name in sorted((HERE / "static").glob("*")):
        if name.is_file():
            digest.update(name.name.encode())
            digest.update(name.read_bytes())
    return digest.hexdigest()[:10]


def fr(value: Any) -> str:
    """Group thousands with a narrow no-break space, as French typography does."""
    try:
        return f"{int(value):,}".replace(",", "\u202f")
    except (TypeError, ValueError):
        return "—"


templates.env.filters["fr"] = fr


def current_study() -> str:
    return os.environ.get("YTC_STUDY", "battle_royale")


@lru_cache(maxsize=1)
def twitch_frame() -> Any:
    """The Twitch export, parsed once per process rather than per request."""
    return load_twitch_months()


def _trends_version() -> TrendsVersion:
    path = config_module.GOOGLE_TRENDS_CSV.resolve()
    try:
        return str(path), path.stat().st_mtime_ns
    except FileNotFoundError:
        return str(path), None


@lru_cache(maxsize=1)
def _cached_trends_frame(path: str, mtime_ns: int | None) -> Any:
    return trends_module.load_google_trends(Path(path))


def trends_frame() -> Any:
    return _cached_trends_frame(*_trends_version())


def next_quota_reset(now: datetime | None = None) -> datetime:
    """The next midnight in Pacific time, which is when both counters refill."""
    now = (now or datetime.now(UTC)).astimezone(PACIFIC)
    tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return tomorrow.astimezone(UTC)


def rest_of_genre(series: list[dict[str, Any]]) -> dict[str, Any]:
    """Sum the non-leader games of the study into one series.

    Only games still enabled: the four `role: mode` entries exist for reference
    and must never land in an aggregate presented as the battle royale genre.
    """
    months: dict[str, int] = {}
    games = 0
    for item in series:
        if item["leader"] or not item.get("enabled", True):
            continue
        games += 1
        for month, hours in item["points"]:
            months[month] = months.get(month, 0) + int(hours)
    return {
        "name": f"Reste du genre ({games} jeux)",
        "games": games,
        "points": [[month, months[month]] for month in sorted(months)],
    }


def _reindex(points: list[list]) -> list[list]:
    """Rescale a monthly series to 0-100 on its own peak, like attention_index."""
    peak = max((value for _, value in points), default=0)
    if not peak:
        return [[month, 0.0] for month, _ in points]
    return [[month, round(100.0 * value / peak, 2)] for month, value in points]


def build_franchises(
    config: Any, series: list[dict[str, Any]], attention: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Sum each franchise's members into one Twitch and one YouTube series.

    A franchise is a derived view, never a roster entry: the members keep their
    own series and their own join, so nothing is double-counted in the genre.
    Both sides are rescaled to 0-100 on their own peak, which is the only way to
    compare a measured quantity with an estimated one.
    """
    by_game = {item["game_id"]: item for item in series}
    out: list[dict[str, Any]] = []

    for franchise in getattr(config, "franchises", []):
        present = [m for m in franchise.members if m in by_game]
        if not present:
            continue

        twitch_months: dict[str, int] = {}
        for member in present:
            for month, hours in by_game[member]["points"]:
                twitch_months[month] = twitch_months.get(month, 0) + int(hours)

        youtube_months: dict[str, float] = {}
        members_with_attention: set[str] = set()
        for row in attention:
            if row["game_id"] not in franchise.members:
                continue
            members_with_attention.add(row["game_id"])
            month = f"{row['year']}-{row['month']:02d}"
            value = row["raw"] if row.get("raw") is not None else row.get("index")
            youtube_months[month] = youtube_months.get(month, 0.0) + float(value or 0.0)

        twitch = _reindex([[m, twitch_months[m]] for m in sorted(twitch_months)])
        youtube = _reindex([[m, youtube_months[m]] for m in sorted(youtube_months)])
        out.append({
            "franchise_id": franchise.franchise_id,
            "title": franchise.title,
            "members": franchise.members,
            "membersPresent": present,
            "membersWithAttention": sorted(members_with_attention),
            "twitch": twitch,
            "youtube": youtube,
        })
    return out


def build_reliability(
    series: list[dict[str, Any]],
    attention: list[dict[str, Any]],
    coverage_by_game: dict[str, dict[str, Any]],
    slices_by_game: dict[str, int],
    slices_done_by_game: dict[str, int],
    dataset_last_month: str | None,
    thresholds: dict[str, float],
) -> dict[str, dict[str, Any]]:
    """Compute F3 peak comparison and reliability status per game server-side."""
    min_share_a = float(thresholds.get("min_share_a_at_peak", 0.5))
    min_view_cov = float(thresholds.get("min_view_coverage", 0.5))
    min_slices = float(thresholds.get("min_slices_done_ratio", 0.9))

    series_by_id = {item["game_id"]: item for item in series}
    attention_by_id: dict[str, list[dict[str, Any]]] = {}
    for row in attention:
        attention_by_id.setdefault(row["game_id"], []).append(row)

    out: dict[str, dict[str, Any]] = {}
    for game_id in sorted(set(series_by_id) | set(attention_by_id)):
        tw_points = sorted(series_by_id.get(game_id, {}).get("points", []), key=lambda p: p[0])
        start = tw_points[0][0] if tw_points else None
        end = dataset_last_month if (start and dataset_last_month) else None
        common_window = {"start": start, "end": end} if start and end else None

        twitch_peak: str | None = None
        if tw_points:
            twitch_peak = max(tw_points, key=lambda p: p[1])[0]

        yt_rows = sorted(
            attention_by_id.get(game_id, []),
            key=lambda r: (r["year"], r["month"]),
        )
        if common_window is not None:
            yt_in_window = [
                r
                for r in yt_rows
                if common_window["start"] <= f"{r['year']}-{r['month']:02d}" <= common_window["end"]
            ]
        else:
            yt_in_window = []

        youtube_peak: str | None = None
        peak_row: dict[str, Any] | None = None
        if yt_in_window:
            peak_row = max(
                yt_in_window,
                key=lambda r: float(
                    (r["raw"] if r.get("raw") is not None else r.get("index")) or 0.0
                ),
            )
            youtube_peak = f"{peak_row['year']}-{peak_row['month']:02d}"

        lead_months = (
            months_between(youtube_peak, twitch_peak)
            if (youtube_peak is not None and twitch_peak is not None)
            else None
        )
        share_a_at_peak = float(peak_row.get("share_a") or 0.0) if peak_row is not None else 0.0
        view_coverage = float(coverage_by_game.get(game_id, {}).get("viewCoverage", 0.0))
        slices_done = int(slices_done_by_game.get(game_id, 0))
        slices_planned = max(int(slices_by_game.get(game_id, 0)), slices_done)
        slices_done_ratio = (
            round(slices_done / slices_planned, 4) if slices_planned > 0 else 0.0
        )

        if youtube_peak is None:
            status = "provisoire"
            limiting_reason: str | None = "aucune donnée YouTube sur la fenêtre commune"
        else:
            failures: list[tuple[float, str]] = []
            if share_a_at_peak < min_share_a:
                ratio = share_a_at_peak / min_share_a if min_share_a > 0 else 0.0
                failures.append((ratio, f"{round(share_a_at_peak * 100)} % de méthode A au pic"))
            if view_coverage < min_view_cov:
                ratio = view_coverage / min_view_cov if min_view_cov > 0 else 0.0
                failures.append((ratio, f"{round(view_coverage * 100)} % des vues couvertes"))
            if slices_done_ratio < min_slices:
                ratio = slices_done_ratio / min_slices if min_slices > 0 else 0.0
                failures.append((ratio, f"collecte à {round(slices_done_ratio * 100)} %"))
            if not failures:
                status = "fiable"
                limiting_reason = None
            else:
                status = "provisoire"
                limiting_reason = min(failures, key=lambda item: item[0])[1]

        out[game_id] = {
            "commonWindow": common_window,
            "twitchPeak": twitch_peak,
            "youtubePeak": youtube_peak,
            "leadMonths": lead_months,
            "shareAAtPeak": round(share_a_at_peak, 4),
            "viewCoverage": round(view_coverage, 4),
            "slicesDone": slices_done,
            "slicesPlanned": slices_planned,
            "slicesDoneRatio": slices_done_ratio,
            "status": status,
            "limitingReason": limiting_reason,
        }
    return out


def _scalar(session: Session, column: Any, *where: Any) -> int:
    query = select(func.count()).select_from(column)
    for clause in where:
        query = query.where(clause)
    return int(session.scalar(query) or 0)


def collect_state(session: Session, study: str) -> dict[str, Any]:
    """Everything the page shows, in one pass over the database."""
    settings = load_settings()
    config = load_study(study)
    limits = QuotaLimits.from_settings(settings)
    quota = QuotaTracker(session, limits).peek()

    roster = list(session.scalars(select(Game).where(Game.study == study)))
    enabled = [g for g in roster if g.enabled]

    planned = search_stage.plan(
        session, study,
        slicing=settings.get("search", {}).get("slicing", "month"),
        before=config.months_before_first,
        after=config.months_after_last,
    )
    slices_by_game: dict[str, int] = {}
    for item in planned:
        slices_by_game[item.game_id] = slices_by_game.get(item.game_id, 0) + 1

    slices_done_by_game: dict[str, int] = {}
    for task_key, payload in session.execute(
        select(Task.task_key, Task.payload).where(
            Task.study == study,
            Task.kind == "search",
            Task.status == "done",
        )
    ).all():
        game_id = (payload or {}).get("game_id") if isinstance(payload, dict) else None
        if not game_id:
            game_id = str(task_key).partition(":")[0]
        if game_id:
            slices_done_by_game[str(game_id)] = slices_done_by_game.get(str(game_id), 0) + 1

    queue = TaskQueue(session, study)
    progress = queue.progress("search")
    total_slices = max(len(planned), sum(progress.values()))
    done = progress["done"]

    study_video_filter = GameVideo.source.is_(None) | (GameVideo.source != "cohort")
    non_cohort_video_ids = (
        select(GameVideo.video_id)
        .where(GameVideo.study == study, study_video_filter)
        .distinct()
    )
    cohort_only_video_ids = (
        select(GameVideo.video_id)
        .where(GameVideo.study == study, GameVideo.source == "cohort")
        .except_(non_cohort_video_ids)
    )
    videos = _scalar(
        session, VideoSnapshot.__table__, VideoSnapshot.video_id.notin_(cohort_only_video_ids)
    )
    distinct_videos = int(
        session.scalar(
            select(func.count(func.distinct(VideoSnapshot.video_id))).where(
                VideoSnapshot.video_id.notin_(cohort_only_video_ids)
            )
        )
        or 0
    )
    # Matching is per (game, video) pair, so a video counts as matched once.
    matched = int(
        session.scalar(
            select(func.count(func.distinct(GameVideo.video_id))).where(
                GameVideo.study == study,
                GameVideo.title_match.is_(True),
                study_video_filter,
            )
        )
        or 0
    )

    tw_frame = twitch_frame()
    twitch_window = (
        {
            "first": str(tw_frame["month"].min()),
            "last": str(tw_frame["month"].max()),
        }
        if not tw_frame.empty
        else {"first": None, "last": None}
    )
    months = tables.twitch_game_month(session, study, tw_frame)
    shape_frame = tables.twitch_game_shape(session, study, tw_frame)
    shape = [
        {
            "game_id": str(row.game_id),
            "name": str(row.game_name),
            "role": str(row.role),
            "enabled": bool(row.enabled),
            "hours": int(row.hours_watched_total),
            "months": int(row.months_in_top200),
            "first": str(row.first_month),
            "last": str(row.last_month),
            "peak": str(row.peak_month),
            "peakHours": int(row.peak_hours),
            "riseMonths": int(row.rise_months),
            "riseCensored": bool(row.rise_censored),
            "halfLifeMonths": int(row.half_life_months),
            "halfLifeCensored": bool(row.half_life_censored),
            "presenceAfterPeakMonths": int(row.presence_after_peak_months),
        }
        for row in shape_frame.itertuples()
    ]
    series = []
    if not months.empty:
        names = {g.game_id: g.game_name for g in roster}
        enabled_ids = {g.game_id: g.enabled for g in roster}
        for game_id, group in months.groupby("game_id"):
            points = group.sort_values("year_month")
            series.append({
                "game_id": game_id,
                "name": names.get(game_id, game_id),
                "leader": game_id in LEADERS,
                "enabled": bool(enabled_ids.get(game_id, False)),
                "points": [
                    [row.year_month, int(row.hours_watched)]
                    for row in points.itertuples()
                ],
            })

    # The genre aggregate is built here, not in the page: it must only hold games
    # still in the study. Minecraft is disabled and carried 3.16bn hours, three
    # quarters of what the aggregate used to show (SPEC_FIXES F2).
    rest = rest_of_genre(series)

    attention = [
        {
            "game_id": row.game_id,
            "year": row.year,
            "month": row.month,
            "raw": row.attention_raw,
            "index": row.attention_index,
            "share_a": row.share_method_a,
            "videos": row.n_videos_published,
            "channels": row.n_channels_publishing,
            # Who publishes, and in what format: the material for question 2.
            "hhi": row.channel_hhi,
            "topShare": row.top_channel_view_share,
            "shorts": row.share_shorts,
            "live": row.share_live,
            "medianSubs": row.median_subscribers,
            "commentsDated": row.n_comments_dated,
        }
        for row in session.scalars(
            select(GameMonth)
            .where(GameMonth.study == study, GameMonth.attention_index.isnot(None))
            .order_by(GameMonth.game_id, GameMonth.year, GameMonth.month)
        )
    ]

    franchises = build_franchises(config, series, attention)

    now = datetime.now(UTC)
    reset = next_quota_reset(now)
    hours_left, minutes_left = divmod(int((reset - now).total_seconds()) // 60, 60)

    min_comments = int(settings.get("comments", {}).get("min_comments", 30))
    max_threads = int(settings.get("comments", {}).get("max_threads_per_video", 50_000))
    top_n_per_slice = int(settings.get("comments", {}).get("top_n_per_slice", 10))
    coverage = comments_stage.coverage_stats(
        session,
        study,
        min_comments=min_comments,
        max_comments=max_threads,
        top_n_per_slice=top_n_per_slice,
    )
    rolled_comments = int(
        session.scalar(select(func.coalesce(func.sum(VideoCommentDay.n_comments), 0))) or 0
    )
    unrolled_comments = int(
        session.scalar(
            select(func.count())
            .select_from(Comment)
            .where(Comment.video_id.notin_(select(VideoCommentDay.video_id).distinct()))
        )
        or 0
    )
    comments_total = rolled_comments + unrolled_comments
    quota_warnings = exhaustion_warnings(quota, limits)
    matched_videos_sq = (
        select(GameVideo.video_id)
        .where(
            GameVideo.study == study,
            GameVideo.title_match.is_(True),
            study_video_filter,
        )
        .distinct()
        .subquery()
    )
    latest_snap_sq = (
        select(VideoSnapshot.video_id, func.max(VideoSnapshot.collected_at).label("collected_at"))
        .group_by(VideoSnapshot.video_id)
        .subquery()
    )
    eligible_for_comments = int(
        session.scalar(
            select(func.count(func.distinct(VideoSnapshot.video_id)))
            .join(latest_snap_sq, VideoSnapshot.video_id == latest_snap_sq.c.video_id)
            .join(matched_videos_sq, VideoSnapshot.video_id == matched_videos_sq.c.video_id)
            .where(
                VideoSnapshot.collected_at == latest_snap_sq.c.collected_at,
                VideoSnapshot.comment_count >= min_comments,
            )
        )
        or 0
    )
    complete_videos = int(
        session.scalar(
            select(func.count(func.distinct(VideoCommentState.video_id)))
            .join(matched_videos_sq, VideoCommentState.video_id == matched_videos_sq.c.video_id)
            .where(
                VideoCommentState.complete.is_(True),
                VideoCommentState.truncated.is_(False),
                VideoCommentState.disabled.is_(False),
            )
        )
        or 0
    )
    truncated_videos = int(
        session.scalar(
            select(func.count(func.distinct(VideoCommentState.video_id)))
            .join(matched_videos_sq, VideoCommentState.video_id == matched_videos_sq.c.video_id)
            .where(VideoCommentState.truncated.is_(True))
        )
        or 0
    )
    disabled_videos = int(
        session.scalar(
            select(func.count(func.distinct(VideoCommentState.video_id)))
            .join(matched_videos_sq, VideoCommentState.video_id == matched_videos_sq.c.video_id)
            .where(VideoCommentState.disabled.is_(True))
        )
        or 0
    )
    partial_videos = int(
        session.scalar(
            select(func.count(func.distinct(VideoCommentState.video_id)))
            .join(matched_videos_sq, VideoCommentState.video_id == matched_videos_sq.c.video_id)
            .where(
                VideoCommentState.complete.is_(False),
                VideoCommentState.truncated.is_(False),
                VideoCommentState.disabled.is_(False),
                VideoCommentState.n_stored > 0,
            )
        )
        or 0
    )

    reliability_cfg = settings.get("reliability", {}) or {}
    reliability_thresholds = {
        "min_share_a_at_peak": float(reliability_cfg.get("min_share_a_at_peak", 0.5)),
        "min_view_coverage": float(reliability_cfg.get("min_view_coverage", 0.5)),
        "min_slices_done_ratio": float(reliability_cfg.get("min_slices_done_ratio", 0.9)),
    }
    reliability = build_reliability(
        series=series,
        attention=attention,
        coverage_by_game=coverage["byGame"],
        slices_by_game=slices_by_game,
        slices_done_by_game=slices_done_by_game,
        dataset_last_month=twitch_window["last"],
        thresholds=reliability_thresholds,
    )
    tri_source = trends_module.build_tri_source(
        roster, series, attention, reliability, trends_frame(), twitch_window,
        months_before_first=config.months_before_first,
        reliability_thresholds=reliability_thresholds,
    )
    cohort = cohort_stage.cohort_status(session)

    last_activity = session.scalar(
        select(func.max(QuotaLedger.updated_at)).where(
            (QuotaLedger.search_calls > 0) | (QuotaLedger.units > 0)
        )
    )
    if last_activity is not None and last_activity.tzinfo is None:
        last_activity = last_activity.replace(tzinfo=UTC)
    hours_since_activity = (
        round(max(0.0, (now - last_activity).total_seconds() / 3600.0), 1)
        if last_activity is not None
        else None
    )
    stalled = bool(
        done > 0
        and done < total_slices
        and (hours_since_activity is None or hours_since_activity > STALL_AFTER_HOURS)
    )
    any_running = progress["running"] > 0
    quota_blocked = bool(
        (quota["search_remaining"] <= 0 or quota.get("search_exhausted"))
        and (total_slices - done > 0)
    ) or bool(
        (quota["units_remaining"] <= 0 or quota.get("units_exhausted"))
        and coverage["sampleComplete"] < coverage["sampleVideos"]
    )
    if stalled:
        collector_status = "stalled"
        age = (
            f" · aucune activité depuis {int(hours_since_activity)} h"
            if hours_since_activity is not None
            else " · aucune activité récente"
        )
        state_label = f"collecte à l'arrêt{age}"
    elif any_running:
        collector_status = "running"
        state_label = (
            f"collecte en cours · {quota['search_remaining']}/{limits.usable_search_calls}"
            f" recherches · {quota['units_remaining']}/{limits.usable_units} unités"
        )
    elif total_slices > 0 and done >= total_slices and progress["pending"] == 0:
        collector_status = "completed"
        state_label = "collecte terminée"
    elif done > 0 and quota_blocked:
        collector_status = "waiting_quota"
        state_label = f"en attente du quota · remise à zéro dans {hours_left} h {minutes_left:02d}"
    elif done > 0:
        collector_status = "scheduled"
        state_label = (
            f"en attente du prochain passage · {quota['search_remaining']}"
            f"/{limits.usable_search_calls} recherches · {quota['units_remaining']}"
            f"/{limits.usable_units} unités"
        )
    else:
        collector_status = "idle"
        state_label = (
            f"en veille · {quota['search_remaining']}/{limits.usable_search_calls}"
            f" recherches · {quota['units_remaining']}/{limits.usable_units} unités"
        )

    return {
        "study": study,
        "genresLocal": matrix_view.is_enabled(),
        "title": config.title,
        "generatedAt": now.isoformat(),
        # Rendered server-side so the page reads without JavaScript; the script
        # only turns the countdown into a live one.
        "generatedLabel": now.astimezone(PACIFIC).strftime("%d/%m/%Y à %H:%M")
        + " heure du Pacifique",
        "stateLabel": state_label,
        "collector": {
            "status": collector_status,
            "lastActivityAt": last_activity.isoformat() if last_activity is not None else None,
            "hoursSinceActivity": hours_since_activity,
            "stalled": stalled,
        },
        "quota": {
            **quota,
            "searchPerDay": limits.usable_search_calls,
            "unitsPerDay": limits.usable_units,
            "warnings": quota_warnings,
            "resetsAt": reset.isoformat(),
            "resetsInLabel": f"{hours_left} h {minutes_left:02d}",
        },
        "progress": {
            "totalSlices": total_slices,
            "done": done,
            "pending": progress["pending"],
            "running": progress["running"],
            "failed": progress["failed"],
            "daysTotal": day_estimate(total_slices, limits.usable_search_calls),
            "daysRemaining": day_estimate(
                total_slices - done, limits.usable_search_calls
            ),
            "perDay": limits.usable_search_calls,
        },
        "counts": {
            "games": len(enabled),
            "gamesTotal": len(roster),
            "links": _scalar(
                session, GameVideo.__table__, GameVideo.study == study, study_video_filter
            ),
            "videos": distinct_videos,
            "snapshots": videos,
            "matched": matched,
            "channels": int(
                session.scalar(select(func.count(func.distinct(ChannelSnapshot.channel_id)))) or 0
            ),
            "comments": comments_total,
            # Only complete, non-truncated histories qualify for method A.
            "videosWithComments": complete_videos,
            "videosPartial": partial_videos,
            "videosTruncated": truncated_videos,
            "videosDisabled": disabled_videos,
            "eligibleForComments": eligible_for_comments,
            "sampleForComments": coverage["sampleVideos"],
            "sampleComplete": coverage["sampleComplete"],
            "viewsTotal": coverage["viewsTotal"],
            "viewsComplete": coverage["viewsComplete"],
            "viewCoverage": coverage["viewCoverage"],
        },
        "games": [
            {
                "id": g.game_id,
                "name": g.game_name,
                "role": g.role,
                "enabled": g.enabled,
                "months": g.months_in_top200,
                "first": g.first_month,
                "last": g.last_month,
                "peak": g.peak_month,
                "rank": g.best_rank,
                "hours": g.hours_watched_total,
                "slices": slices_by_game.get(g.game_id, 0),
                "slicesDone": slices_done_by_game.get(g.game_id, 0),
                "validFrom": g.valid_from,
                "viewCoverage": coverage["byGame"].get(g.game_id, {}).get("viewCoverage", 0.0),
                "reliabilityStatus": reliability.get(g.game_id, {}).get("status"),
            }
            for g in sorted(roster, key=lambda g: -(g.hours_watched_total or 0))
        ],
        "twitchWindow": twitch_window,
        "series": series,
        "shape": shape,
        "restOfGenre": rest,
        "franchises": franchises,
        "triSource": tri_source,
        "attention": attention,
        "reliability": reliability,
        "reliabilityThresholds": reliability_thresholds,
        "cohort": cohort,
    }


@app.get("/api/state")
def api_state() -> JSONResponse:
    return JSONResponse(get_cached_state(current_study()))


EXPORTS = {
    "google_trends_game_month": "Recherches Google Trends sur le Web et sur YouTube.",
    "tri_source_month": "Valeurs et indices mensuels des trois sources par jeu.",
    "yt_game_month": "Le résultat : score d'attention et agrégats mensuels par jeu.",
    "games": "Les jeux de l'étude et leurs agrégats Twitch.",
    "twitch_game_month": "Twitch replié à une ligne par jeu et par mois.",
    "twitch_game_shape": "Forme des cycles Twitch (montée, demi-vie durable, censure).",
    "joined": "Twitch et YouTube joints sur (game_id, year, month).",
}


def _export_frame(session: Session, study: str, name: str) -> Any:
    """Build one read-only export, reusing the dashboard snapshot where applicable."""
    import pandas as pd
    from sqlalchemy import select as sa_select

    if name == "google_trends_game_month":
        return trends_frame()

    if name == "tri_source_month":
        state = get_cached_state(study)
        return trends_module.tri_source_export_frame(
            state["triSource"], trends_frame(), state["series"], state["attention"]
        )

    if name == "games":
        return tables.games_frame(session, study)

    if name == "twitch_game_month":
        return tables.twitch_game_month(session, study, twitch_frame())

    if name == "twitch_game_shape":
        return tables.twitch_game_shape(session, study, twitch_frame())

    rows = pd.DataFrame(
        [
            {c.name: getattr(row, c.name) for c in GameMonth.__table__.columns}
            for row in session.scalars(
                sa_select(GameMonth).where(GameMonth.study == study)
            )
        ]
    )
    if name == "yt_game_month":
        return rows

    # joined: the whole point of the study, Twitch beside YouTube.
    twitch = tables.twitch_game_month(session, study, twitch_frame())
    if rows.empty or twitch.empty:
        return twitch if rows.empty else rows
    merged = twitch.merge(
        rows.drop(columns=["study"], errors="ignore"),
        on=["game_id", "year", "month"],
        how="outer",
        suffixes=("_twitch", "_youtube"),
    )
    return merged.sort_values(["game_id", "year", "month"])


@app.get("/export/{name}.csv")
def export_csv(name: str):  # type: ignore[no-untyped-def]
    """Download one table as CSV. Read-only, like everything else here."""
    from fastapi import HTTPException
    from fastapi.responses import StreamingResponse

    if name not in EXPORTS:
        raise HTTPException(status_code=404, detail=f"unknown export: {name}")

    study = current_study()
    with readonly_session_scope() as session:
        frame = _export_frame(session, study, name)

    buffer = io.StringIO()
    frame.to_csv(buffer, index=False)
    buffer.seek(0)
    filename = f"{study}_{name}.csv"
    return StreamingResponse(
        iter([buffer.getvalue()]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/api/genres/matrix")
def api_genres_matrix(
    games: int = 60, tags: int = 40, tag: str = "", appid: int | None = None
) -> JSONResponse:
    """A corner of the game x tag matrix, for the matrix tab.

    Served only when ``YTC_GENRES_LOCAL`` is set, because the matrix is derived
    from client data held under a confidentiality agreement (SPEC_GENRES 3).
    Never an error: the page shows what is missing and how to build it.
    """
    try:
        payload = matrix_view.read_submatrix(
            games=games, tags=tags, tag_query=tag, appid=appid
        )
    except (OSError, ValueError, KeyError, ImportError):
        # A malformed or unreadable local file must not take the page down or
        # leak local filesystem paths or exception details.
        payload = {"available": False, "reason": "unreadable", "detail": "local matrix unreadable"}
    return JSONResponse(payload)


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/healthz/collector")
def healthz_collector() -> JSONResponse:
    collector = get_cached_state(current_study())["collector"]
    if collector["stalled"]:
        return JSONResponse(status_code=503, content={"status": "stalled", **collector})
    return JSONResponse(status_code=200, content={"status": "ok", **collector})


@app.get("/")
def index(request: Request):  # type: ignore[no-untyped-def]
    state = get_cached_state(current_study())
    return templates.TemplateResponse(
        request, "index.html", {"state": state, "assets": asset_version()}
    )


def serve(host: str = "0.0.0.0", port: int | None = None) -> None:
    """Run the server. Railway supplies the port in ``PORT``."""
    import uvicorn

    # Parse the two static datasets once before accepting the first dashboard request.
    twitch_frame()
    trends_frame()
    uvicorn.run(
        app,
        host=host,
        port=port or int(os.environ.get("PORT", "8000")),
        log_level="info",
        access_log=False,
    )
