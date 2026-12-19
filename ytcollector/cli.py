"""Command-line entry point. Command surface follows SPEC section 9.

Every command is a stub at milestone 0; each is filled in by its own milestone.
"""

from __future__ import annotations

import os
from typing import Annotated

import typer

app = typer.Typer(
    name="ytc",
    help="YouTube collector for the Procom Steam/Twitch trend study.",
    no_args_is_help=True,
    add_completion=False,
)

DEFAULT_STUDY = os.environ.get("YTC_STUDY", "battle_royale")

# Stages that put work on the task queue, in pipeline order.
STAGE_KINDS = ("search", "videos", "channels", "comments", "panel")

def _runtime(study: str):
    """Open a session and build the client, tracker and settings the stages need."""
    from ytcollector.client import YouTubeClient
    from ytcollector.config import load_settings, youtube_api_key
    from ytcollector.db import session_scope
    from ytcollector.quota import QuotaLimits, QuotaTracker

    settings = load_settings()
    scope = session_scope()
    session = scope.__enter__()
    tracker = QuotaTracker(session, QuotaLimits.from_settings(settings))
    client = YouTubeClient(
        session=session,
        tracker=tracker,
        api_key=youtube_api_key(),
        timeout=int(settings.get("http", {}).get("timeout_seconds", 30)),
        max_retries=int(settings.get("http", {}).get("max_retries", 5)),
        backoff_factor=float(settings.get("http", {}).get("backoff_factor", 2.0)),
    )
    return scope, session, client, settings


def _configure_logging() -> None:
    """One line per event on stdout, and never a full request URL (it holds the key)."""
    import logging
    import sys

    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stdout,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    # The client logs parameters at DEBUG; keep that off in production.
    logging.getLogger("ytcollector.client").setLevel(logging.INFO)


def _stale_slices(session, study: str) -> dict[str, int]:  # type: ignore[no-untyped-def]
    """Collected slices whose query no longer matches the game's current one."""
    from sqlalchemy import func, select

    from ytcollector.models import Game, SearchSlice

    current = {
        row.game_id: row.yt_query
        for row in session.scalars(select(Game).where(Game.study == study))
    }
    rows = session.execute(
        select(SearchSlice.game_id, SearchSlice.query_version, func.count())
        .where(SearchSlice.study == study)
        .group_by(SearchSlice.game_id, SearchSlice.query_version)
    ).all()
    stale: dict[str, int] = {}
    for game_id, used, count in rows:
        if used is not None and used != current.get(game_id):
            stale[game_id] = stale.get(game_id, 0) + int(count)
    return stale


def _ids(value: str | None) -> list[str] | None:
    return [v.strip() for v in value.split(",") if v.strip()] if value else None



Study = Annotated[str, typer.Option("--study", help="Study configuration to use.")]
Games = Annotated[str | None, typer.Option("--games", help="Comma-separated game ids.")]
Limit = Annotated[int | None, typer.Option("--limit", help="Stop after N tasks.")]
DryRun = Annotated[bool, typer.Option("--dry-run", help="Emit no request; report what would run.")]


def _todo(command: str, milestone: int) -> None:
    raise NotImplementedError(f"`ytc {command}` lands in milestone {milestone} (see docs/SPEC.md).")


@app.command("prepare-games")
def prepare_games(
    study: Study = DEFAULT_STUDY,
    force_fields: Annotated[
        str | None,
        typer.Option("--force-fields", help="Tunable fields to overwrite, comma-separated."),
    ] = None,
) -> None:
    """Step 0: build the `games` table from the study file and the Twitch CSV."""
    from ytcollector.config import load_study
    from ytcollector.db import session_scope
    from ytcollector.games import prepare_games as run

    config = load_study(study)
    with session_scope() as session:
        result = run(session, config, force_fields=_ids(force_fields) or ())

    typer.echo(
        f"{result.study}: {result.total} games "
        f"({result.created} created, {result.updated} updated), "
        f"{result.enabled} enabled"
    )
    if result.unmatched:
        typer.echo(f"warning: no Twitch rows for {', '.join(result.unmatched)}", err=True)


@app.command()
def plan(
    study: Study = DEFAULT_STUDY,
    slicing: Annotated[str, typer.Option("--slicing")] = "month",
    games: Games = None,
    limit: Limit = None,
    pages_per_slice: Annotated[int, typer.Option("--pages-per-slice")] = 1,
    comments: Annotated[
        bool, typer.Option("--comments", help="Estimate comment sampling cost (F6).")
    ] = False,
) -> None:
    """Show pending slices, cost per quota counter and the estimated number of days."""
    from ytcollector.config import load_settings, load_study
    from ytcollector.db import session_scope
    from ytcollector.planning import day_estimate
    from ytcollector.quota import QuotaLimits
    from ytcollector.stages import comments as comments_stage
    from ytcollector.stages import search as search_stage
    from ytcollector.tasks import TaskQueue

    settings = load_settings()
    limits = QuotaLimits.from_settings(settings)

    if comments:
        c_cfg = settings.get("comments", {})
        daily_units = max(1, limits.usable_units - limits.units_reserve)
        with session_scope() as session:
            report = comments_stage.plan_comment_sample(
                session,
                study,
                min_comments=int(c_cfg.get("min_comments", 30)),
                max_comments=int(c_cfg.get("max_threads_per_video", 50_000)),
                top_n_per_slice=int(c_cfg.get("top_n_per_slice", 10)),
                games=_ids(games),
                units_per_day=daily_units,
            )
        typer.echo(
            f"study: {study}  top_n_per_slice: {report['top_n_per_slice']}  "
            f"sample: {report['sample_videos']} videos "
            f"({report['complete_videos']} complete, {report['remaining_videos']} remaining)"
        )
        typer.echo(
            f"estimated: {report['estimated_units']} units = "
            f"{report['estimated_days']} days at {report['units_per_day']} units/day"
        )
        for game_id, row in sorted(
            report["by_game"].items(), key=lambda kv: -kv[1]["estimated_units"]
        ):
            typer.echo(
                f"  {game_id:<28} sample={row['sample_videos']:>5} "
                f"done={row['complete_videos']:>4} rem={row['remaining_videos']:>5} "
                f"units={row['estimated_units']:>6}"
            )
        return

    config = load_study(study)

    with session_scope() as session:
        slices = search_stage.plan(
            session, study, slicing=slicing,
            before=config.months_before_first, after=config.months_after_last,
            games=_ids(games),
        )
        if limit:
            slices = slices[:limit]
        done = TaskQueue(session, study).count("search", status="done")
        stale = _stale_slices(session, study)

    calls = len(slices) * pages_per_slice
    remaining = max(0, calls - done)
    typer.echo(f"study: {study}  slicing: {slicing}  pages per slice: {pages_per_slice}")
    typer.echo(f"slices: {len(slices)}   search calls: {calls}   already done: {done}")
    typer.echo(
        f"remaining: {remaining} search calls  "
        f"= {day_estimate(remaining, limits.usable_search_calls)} days "
        f"at {limits.usable_search_calls}/day"
    )
    typer.echo(
        "units: videos+channels are about "
        f"{-(-len(slices) * 50 // 50)} units, well inside {limits.usable_units}/day"
    )
    if stale:
        total = sum(stale.values())
        typer.echo(
            f"\n{total} collected slice(s) used a query that has since changed; "
            "`ytc rematch` re-decides them without any call, re-collecting is a choice:"
        )
        for game_id, count in sorted(stale.items(), key=lambda kv: -kv[1]):
            typer.echo(f"  {game_id:<28}{count:>6}")


@app.command()
def search(
    study: Study = DEFAULT_STUDY,
    slicing: Annotated[str, typer.Option("--slicing")] = "month",
    games: Games = None,
    limit: Limit = None,
    pages_per_slice: Annotated[int, typer.Option("--pages-per-slice")] = 1,
    dry_run: DryRun = False,
) -> None:
    """Step 1: discover videos with search.list."""
    from ytcollector.config import load_study
    from ytcollector.stages import search as search_stage
    from ytcollector.tasks import TaskQueue

    config = load_study(study)
    scope, session, client, _ = _runtime(study)
    try:
        queue = TaskQueue(session, study)
        queue.recover_orphans("search")
        slices = search_stage.plan(
            session, study, slicing=slicing,
            before=config.months_before_first, after=config.months_after_last,
            games=_ids(games),
        )
        search_stage.enqueue(queue, slices, pages_per_slice=pages_per_slice)
        session.commit()
        result = search_stage.run(session, client, study, limit=limit, dry_run=dry_run)
    finally:
        scope.__exit__(None, None, None)

    typer.echo(
        f"search: {result.processed} slices, {result.items} videos, {result.calls} calls"
        + (" (quota exhausted)" if result.stopped_on_quota else "")
    )


@app.command()
def videos(study: Study = DEFAULT_STUDY, dry_run: DryRun = False) -> None:
    """Step 2: fetch video statistics."""
    from ytcollector.stages import videos as videos_stage

    scope, session, client, _ = _runtime(study)
    try:
        result = videos_stage.run(session, client, study, dry_run=dry_run)
    finally:
        scope.__exit__(None, None, None)
    typer.echo(f"videos: {result.items} snapshots, {result.calls} calls")


@app.command()
def channels(study: Study = DEFAULT_STUDY, dry_run: DryRun = False) -> None:
    """Step 3: fetch channel statistics."""
    from ytcollector.stages import channels as channels_stage

    scope, session, client, _ = _runtime(study)
    try:
        result = channels_stage.run(session, client, study, dry_run=dry_run)
    finally:
        scope.__exit__(None, None, None)
    typer.echo(f"channels: {result.items} snapshots, {result.calls} calls")


@app.command()
def comments(
    study: Study = DEFAULT_STUDY,
    games: Games = None,
    min_comments: Annotated[int, typer.Option("--min-comments")] = 30,
    max_threads_per_video: Annotated[int, typer.Option("--max-threads-per-video")] = 50_000,
    top_n_per_slice: Annotated[int | None, typer.Option("--top-n-per-slice")] = None,
    incremental: Annotated[
        bool, typer.Option("--incremental", help="Stop at the first page of known comments.")
    ] = False,
    limit: Limit = None,
    dry_run: DryRun = False,
) -> None:
    """Step 4: collect comment timestamps (dates only, no author and no text)."""
    from ytcollector.stages import comments as comments_stage
    from ytcollector.tasks import TaskQueue

    scope, session, client, settings = _runtime(study)
    try:
        TaskQueue(session, study).recover_orphans("comments")
        effective_top_n = (
            top_n_per_slice
            if top_n_per_slice is not None
            else int(settings.get("comments", {}).get("top_n_per_slice", 10))
        )
        result = comments_stage.run(
            session, client, study,
            min_comments=min_comments,
            max_threads_per_video=max_threads_per_video,
            games=_ids(games),
            reserve=int(settings.get("quota", {}).get("units_reserve", 1000)),
            limit=limit,
            dry_run=dry_run,
            compact=bool(settings.get("comments", {}).get("compact_on_complete", True)),
            top_n_per_slice=effective_top_n,
            incremental=incremental,
        )
    finally:
        scope.__exit__(None, None, None)

    typer.echo(
        f"comments: {result.processed} videos, {result.items} timestamps"
        + (" (unit reserve reached)" if result.stopped_on_quota else "")
    )


@app.command("compact-comments")
def compact_comments(dry_run: DryRun = False) -> None:
    """Roll up finished videos into video_comment_days and drop raw comment rows."""
    from ytcollector.db import session_scope
    from ytcollector.stages import comments as comments_stage

    _configure_logging()
    with session_scope() as session:
        videos_done, rows_done = comments_stage.compact_completed_videos(
            session, dry_run=dry_run
        )
    mode = " [dry run]" if dry_run else ""
    typer.echo(f"compact-comments{mode}: {videos_done} videos, {rows_done} rows")


@app.command("channel-panel")
def channel_panel(
    study: Study = DEFAULT_STUDY,
    min_subscribers: Annotated[int, typer.Option("--min-subscribers")] = 100_000,
    dry_run: DryRun = False,
) -> None:
    """Step 5 (phase 2): collect uploads of the fixed channel panel."""
    from ytcollector.stages import panel as panel_stage

    _configure_logging()
    scope, session, client, _ = _runtime(study)
    try:
        result = panel_stage.run(
            session, client, study, min_subscribers=min_subscribers, dry_run=dry_run
        )
        firsts = panel_stage.first_videos_per_channel(session, study)
    finally:
        scope.__exit__(None, None, None)

    typer.echo(
        f"channel-panel: {result.processed} channels, {result.items} new game links"
        + (" (quota exhausted)" if result.stopped_on_quota else "")
    )
    typer.echo(f"first-video records: {len(firsts)} (game, channel) pairs")


@app.command("refresh-stats")
def refresh_stats(study: Study = DEFAULT_STUDY) -> None:
    """Append a dated snapshot of statistics for every known video."""
    from sqlalchemy import select

    from ytcollector.models import GameVideo
    from ytcollector.stages import videos as videos_stage

    scope, session, client, _ = _runtime(study)
    try:
        ids = list(
            session.scalars(
                select(GameVideo.video_id).where(GameVideo.study == study).distinct()
            )
        )
        result = videos_stage.run(session, client, study, video_ids=ids)
    finally:
        scope.__exit__(None, None, None)
    typer.echo(f"refresh-stats: {result.items} new snapshots over {len(ids)} videos")


@app.command("build-tables")
def build_tables(study: Study = DEFAULT_STUDY) -> None:
    """Rebuild analysis tables from cached raw responses, with no network calls."""
    from ytcollector import tables
    from ytcollector.db import session_scope

    with session_scope() as session:
        counts = tables.build(session, study)
        conflicts = tables.join_key_conflicts(session, study)

    for table, rows in counts.items():
        typer.echo(f"{table}: {rows} rows")
    if conflicts:
        typer.echo(f"error: {conflicts} duplicate (game_id, year, month) keys", err=True)
        raise typer.Exit(1)


@app.command("build-attention")
def build_attention(
    study: Study = DEFAULT_STUDY,
    calibrated: Annotated[bool, typer.Option("--calibrated/--no-calibrated")] = False,
) -> None:
    """Compute the monthly attention score per game (SPEC section 6)."""
    from ytcollector import attention as attention_module
    from ytcollector.db import session_scope

    with session_scope() as session:
        rows = attention_module.build(session, study, calibrated=calibrated)
        report = attention_module.validation_report(session)

    typer.echo(f"attention: {rows} game-months ({'calibrated' if calibrated else 'r = 1'})")
    if report.get("observations", 0) >= 2:
        typer.echo(
            f"validation: {report['observations']} snapshot deltas, "
            f"median relative error {report['median_relative_error']:.2%}"
            + (
                f", rank correlation {report['rank_correlation']:.3f}"
                if "rank_correlation" in report
                else ""
            )
        )
    else:
        typer.echo("validation: not enough weekly snapshots yet (need 4+)")


@app.command()
def export(
    study: Study = DEFAULT_STUDY,
    format: Annotated[str, typer.Option("--format")] = "parquet",
    out: Annotated[str, typer.Option("--out")] = "exports",
) -> None:
    """Export the analysis tables to Parquet or CSV."""
    from pathlib import Path

    import pandas as pd
    from sqlalchemy import select

    from ytcollector import tables
    from ytcollector.db import session_scope
    from ytcollector.models import GameMonth

    directory = Path(out)
    directory.mkdir(parents=True, exist_ok=True)

    with session_scope() as session:
        frames = {
            "games": tables.games_frame(session, study),
            "yt_game_month": pd.DataFrame(
                [
                    {c.name: getattr(r, c.name) for c in GameMonth.__table__.columns}
                    for r in session.scalars(select(GameMonth).where(GameMonth.study == study))
                ]
            ),
        }

    for name, frame in frames.items():
        path = directory / f"{study}_{name}.{'parquet' if format == 'parquet' else 'csv'}"
        if format == "parquet":
            frame.to_parquet(path, index=False)
        else:
            frame.to_csv(path, index=False)
        typer.echo(f"{path}: {len(frame)} rows")


@app.command()
def status(study: Study = DEFAULT_STUDY) -> None:
    """Show remaining quota and progress per stage."""
    from sqlalchemy import func, select

    from ytcollector.config import load_settings
    from ytcollector.db import readonly_session_scope
    from ytcollector.models import Game
    from ytcollector.quota import QuotaLimits, QuotaTracker, exhaustion_warnings
    from ytcollector.tasks import TaskQueue

    limits = QuotaLimits.from_settings(load_settings())
    with readonly_session_scope() as session:
        quota = QuotaTracker(session, limits).peek()
        games = session.scalar(
            select(func.count()).select_from(Game).where(Game.study == study, Game.enabled)
        )
        queue = TaskQueue(session, study)
        stages = {kind: queue.progress(kind) for kind in STAGE_KINDS}

    typer.echo(f"study: {study}  enabled games: {games or 0}")
    typer.echo(
        f"quota {quota['quota_date']} (Pacific): "
        f"search {quota['search_remaining']} left of {limits.usable_search_calls}, "
        f"units {quota['units_remaining']} left of {limits.usable_units}"
    )
    for warning in exhaustion_warnings(quota, limits):
        typer.echo(f"warning: {warning}", err=True)
    for kind, counts in stages.items():
        if any(counts.values()):
            skipped = f"  skipped {counts['skipped']:>5}" if counts.get("skipped") else ""
            typer.echo(
                f"  {kind:<14} pending {counts['pending']:>5}  running {counts['running']:>3}"
                f"  done {counts['done']:>6}  failed {counts['failed']:>4}{skipped}"
            )


@app.command()
def daily(study: Study = DEFAULT_STUDY, dry_run: DryRun = False) -> None:
    """Full daily run, launched by the Railway cron service."""
    from ytcollector import daily as daily_module
    from ytcollector.config import load_settings, load_study
    from ytcollector.db import LockNotAcquired, execution_lock

    _configure_logging()

    # A deploy restarts the cron service, so a freshly deployed collector would
    # start spending quota on its own. YTC_DRY_RUN lets the service be deployed
    # and verified before it is allowed to collect for real.
    if os.environ.get("YTC_DRY_RUN", "").lower() in {"1", "true", "yes"}:
        dry_run = True
        typer.echo("daily: YTC_DRY_RUN is set, no request will be sent")

    config = load_study(study)
    settings = load_settings()

    scope, session, client, _ = _runtime(study)
    try:
        with execution_lock(session):
            summary = daily_module.run(session, client, config, settings, dry_run=dry_run)
    except LockNotAcquired:
        # Another run is already spending the quota. Nothing to do, and this is
        # not an error: the cron must still exit cleanly.
        typer.echo("daily: another run holds the lock, exiting")
        return
    finally:
        scope.__exit__(None, None, None)

    typer.echo(summary.as_line())
    typer.echo(
        f"quota {summary.quota['quota_date']} (Pacific): "
        f"search {summary.quota['search_remaining']} left, "
        f"units {summary.quota['units_remaining']} left"
    )


@app.command()
def rematch(
    study: Study = DEFAULT_STUDY,
    games: Games = None,
    sync_terms: Annotated[
        bool,
        typer.Option("--sync-terms/--no-sync-terms",
                     help="Take the queries and terms from the study file first."),
    ] = True,
) -> None:
    """Re-decide which videos belong to which game, then rebuild. No API call."""
    from ytcollector import attention as attention_module
    from ytcollector import tables
    from ytcollector.db import session_scope
    from ytcollector.rematch import rematch as run

    _configure_logging()
    with session_scope() as session:
        result = run(session, study, games=_ids(games), sync=sync_terms)
        counts = tables.build(session, study)
        rows = attention_module.build(session, study)

    typer.echo(
        f"rematch: {result.pairs} pairs, {result.changed} changed "
        f"({result.now_matching} now matching, {result.now_rejected} now rejected)"
    )
    for game_id, counts_for_game in sorted(
        result.by_game.items(), key=lambda kv: -kv[1]["changed"]
    )[:10]:
        if not counts_for_game["changed"]:
            continue
        typer.echo(
            f"  {game_id:<28} {counts_for_game['changed']:>5} changed, "
            f"{counts_for_game['excluded']:>5} excluded of {counts_for_game['pairs']}"
        )
    typer.echo(f"rebuilt: {counts['yt_game_month']} game-months, {rows} with attention")


@app.command("audit-queries")
def audit_queries(study: Study = DEFAULT_STUDY) -> None:
    """Report, per game, what its query brought back and what it stole. No API call."""
    from ytcollector.db import session_scope
    from ytcollector.rematch import HIGH_OVERLAP, LOW_MATCH_RATE
    from ytcollector.rematch import audit_queries as run

    with session_scope() as session:
        audits = run(session, study)

    typer.echo(f"{'game':<28}{'videos':>8}{'match':>8}{'excl.':>8}  worst overlap")
    flagged = 0
    for audit in audits:
        if not audit.videos:
            continue
        other, share = audit.worst_overlap
        mark = "  <-- check" if audit.flagged else ""
        flagged += 1 if audit.flagged else 0
        typer.echo(
            f"{audit.game_id:<28}{audit.videos:>8}{audit.match_rate:>7.0%}"
            f"{audit.excluded_rate:>8.0%}  "
            + (f"{other} {share:.0%}" if other else "-")
            + mark
        )
    typer.echo(
        f"\n{flagged} game(s) under {LOW_MATCH_RATE:.0%} match "
        f"or over {HIGH_OVERLAP:.0%} overlap"
    )


@app.command()
def unlock(
    idle_minutes: Annotated[int, typer.Option("--idle-minutes")] = 5,
) -> None:
    """Release an execution lock left behind by a killed run."""
    from ytcollector.db import release_stale_locks, session_scope, stale_lock_holders

    _configure_logging()
    with session_scope() as session:
        holders = stale_lock_holders(session, idle_minutes)
        if not holders:
            typer.echo("unlock: no stale lock holder found")
            return
        released = release_stale_locks(session, idle_minutes)

    typer.echo(f"unlock: terminated {released} idle session(s) holding an advisory lock")


cohort_app = typer.Typer(help="Calibration cohort enrollment and tracking (C1).")
app.add_typer(cohort_app, name="cohort")


@cohort_app.command("enroll")
def cohort_enroll(
    cohort: Annotated[str, typer.Option("--cohort")] = "calibration",
    dry_run: DryRun = False,
) -> None:
    """Enroll fresh videos into a calibration cohort."""
    from ytcollector.stages import cohort as cohort_stage

    _configure_logging()
    cfg = cohort_stage.load_cohort(cohort)
    scope, session, client, _ = _runtime(cfg.study)
    try:
        result = cohort_stage.enroll(session, client, cfg, dry_run=dry_run)
    finally:
        scope.__exit__(None, None, None)
    state = " (window closed)" if result.window_closed else ""
    quota_note = " (quota exhausted)" if result.stopped_on_quota else ""
    typer.echo(
        f"cohort enroll [{cfg.cohort}]: {result.enrolled} enrolled, "
        f"{result.search_calls} search calls, {result.video_calls} video calls"
        f"{state}{quota_note}"
    )


@cohort_app.command("track")
def cohort_track(
    cohort: Annotated[str, typer.Option("--cohort")] = "calibration",
    dry_run: DryRun = False,
) -> None:
    """Snapshot tracked cohort videos due under the age schedule."""
    from ytcollector.stages import cohort as cohort_stage

    _configure_logging()
    cfg = cohort_stage.load_cohort(cohort)
    scope, session, client, _ = _runtime(cfg.study)
    try:
        result = cohort_stage.track(session, client, cfg, dry_run=dry_run)
    finally:
        scope.__exit__(None, None, None)
    quota_note = " (quota exhausted)" if result.stopped_on_quota else ""
    typer.echo(
        f"cohort track [{cfg.cohort}]: {result.tracked} snapshotted, "
        f"{result.done} done, {result.lost} lost, {result.calls} calls{quota_note}"
    )


@cohort_app.command("status")
def cohort_status_cmd(
    cohort: Annotated[str, typer.Option("--cohort")] = "calibration",
) -> None:
    """Show calibration cohort enrollment, tracking, and comment progress."""
    from ytcollector.db import readonly_session_scope
    from ytcollector.stages import cohort as cohort_stage

    with readonly_session_scope() as session:
        summary = cohort_stage.cohort_status(session, cohort)

    typer.echo(
        f"cohort: {summary['cohort']}  total={summary['total']} "
        f"tracking={summary['tracking']} done={summary['done']} lost={summary['lost']}"
    )
    typer.echo(
        f"snapshots: {summary['snapshotsTotal']} "
        f"({summary['snapshotsPerVideo']:.2f}/video)  "
        f"comments_14d={summary['comments14dDone']} "
        f"comments_final={summary['commentsFinalDone']}"
    )
    for game_id, row in sorted(summary["byGame"].items()):
        typer.echo(
            f"  {game_id:<28} total={row['total']:>4} "
            f"tracking={row['tracking']:>4} done={row['done']:>4} lost={row['lost']:>3}"
        )


def _add_genres() -> None:
    """Attach `ytc genres` (SPEC_GENRES). It is local-only and never in `ytc daily`."""
    from ytcollector.genres.cli import app as genres_app

    app.add_typer(genres_app, name="genres")


_add_genres()


@app.command()
def serve(
    host: Annotated[str, typer.Option("--host")] = "0.0.0.0",
    port: Annotated[int | None, typer.Option("--port")] = None,
) -> None:
    """Serve the read-only web view. Railway supplies the port in PORT."""
    from ytcollector.web.app import serve as run_server

    _configure_logging()
    run_server(host=host, port=port)


if __name__ == "__main__":
    app()
