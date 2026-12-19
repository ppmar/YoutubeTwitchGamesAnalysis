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

from ytcollector import tables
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
    VideoCommentDay,
    VideoCommentState,
    VideoSnapshot,
)
from ytcollector.planning import day_estimate
from ytcollector.quota import PACIFIC, QuotaLimits, QuotaTracker, exhaustion_warnings
from ytcollector.stages import comments as comments_stage
from ytcollector.stages import search as search_stage
from ytcollector.tasks import TaskQueue
from ytcollector.web import matrix_view

HERE = Path(__file__).resolve().parent
LEADERS = ["fortnite", "call-of-duty-warzone", "apex-legends", "pubg"]
DEFAULT_CACHE_TTL = 300.0
STALL_AFTER_HOURS = 36.0
_state_cache_lock = threading.Lock()
_state_cache: dict[tuple[str, str, bool], tuple[float, dict[str, Any]]] = {}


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


def get_cached_state(study: str) -> dict[str, Any]:
    """Return ``collect_state`` from a short TTL cache, reading in rollback-only mode."""
    ttl = _cache_ttl()
    key = (database_url(), study, matrix_view.is_enabled())
    if ttl > 0:
        now = time.monotonic()
        with _state_cache_lock:
            entry = _state_cache.get(key)
            if entry is not None and (now - entry[0]) < ttl:
                return entry[1]
    with readonly_session_scope() as session:
        state = collect_state(session, study)
    if ttl > 0:
        with _state_cache_lock:
            _state_cache[key] = (time.monotonic(), state)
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
            youtube_months[month] = youtube_months.get(month, 0.0) + (row["index"] or 0.0)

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

    months = tables.twitch_game_month(session, study, twitch_frame())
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
    if stalled:
        age = (
            f" · aucune activité depuis {int(hours_since_activity)} h"
            if hours_since_activity is not None
            else " · aucune activité récente"
        )
        state_label = f"collecte à l'arrêt{age}"
    else:
        state_label = (
            ("collecte en cours" if done else "en veille")
            + f" · {quota['search_remaining']} appels restants"
            + f" sur {limits.usable_search_calls} aujourd'hui"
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
                "validFrom": g.valid_from,
                "viewCoverage": coverage["byGame"].get(g.game_id, {}).get("viewCoverage", 0.0),
            }
            for g in sorted(roster, key=lambda g: -(g.hours_watched_total or 0))
        ],
        "series": series,
        "restOfGenre": rest,
        "franchises": franchises,
        "attention": attention,
    }


@app.get("/api/state")
def api_state() -> JSONResponse:
    return JSONResponse(get_cached_state(current_study()))


EXPORTS = {
    "yt_game_month": "Le résultat : score d'attention et agrégats mensuels par jeu.",
    "games": "Les jeux de l'étude et leurs agrégats Twitch.",
    "twitch_game_month": "Twitch replié à une ligne par jeu et par mois.",
    "joined": "Twitch et YouTube joints sur (game_id, year, month).",
}


def _export_frame(session: Session, study: str, name: str) -> Any:
    """Build one export as a DataFrame. Everything is derived, nothing is cached."""
    import pandas as pd
    from sqlalchemy import select as sa_select

    if name == "games":
        return tables.games_frame(session, study)

    if name == "twitch_game_month":
        return tables.twitch_game_month(session, study, twitch_frame())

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

    uvicorn.run(
        app,
        host=host,
        port=port or int(os.environ.get("PORT", "8000")),
        log_level="info",
        access_log=False,
    )
