"""Milestone F6: stratified comment sampling, skipped tasks, planner and view coverage."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
import responses
from typer.testing import CliRunner

from ytcollector.cli import app
from ytcollector.client import YouTubeClient
from ytcollector.models import Comment, Game, GameVideo, Task, VideoCommentState, VideoSnapshot
from ytcollector.quota import QuotaLimits, QuotaTracker
from ytcollector.stages import comments as stage
from ytcollector.tasks import DONE, PENDING, SKIPPED, TaskQueue

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _seed_game(
    session: object,
    game_id: str,
    peak_month: str = "2020-06",
    first_month: str = "2020-01",
) -> None:
    session.add(  # type: ignore[attr-defined]
        Game(
            study="s",
            game_id=game_id,
            game_name=game_id,
            twitch_names=[game_id],
            yt_query=game_id,
            match_terms=[game_id],
            role="leader",
            enabled=True,
            first_month=first_month,
            peak_month=peak_month,
        )
    )


def _seed_video(
    session: object,
    video_id: str,
    game_id: str,
    period_start: str,
    views: int,
    comments: int = 100,
    source: str = "search",
) -> None:
    session.add(  # type: ignore[attr-defined]
        GameVideo(
            study="s",
            game_id=game_id,
            video_id=video_id,
            period_start=period_start,
            source=source,
            title_match=True,
        )
    )
    session.add(  # type: ignore[attr-defined]
        VideoSnapshot(
            video_id=video_id,
            collected_at=NOW,
            channel_id="UC1",
            comment_count=comments,
            view_count=views,
        )
    )


def test_top_n_per_slice_creates_only_ten_tasks(session: object) -> None:
    _seed_game(session, "apex")
    for i in range(50):
        _seed_video(session, f"v{i:02d}", "apex", "2020-06-01", views=i * 100)
    session.commit()  # type: ignore[attr-defined]

    tracker = QuotaTracker(session, QuotaLimits(100, 10_000, 0.0))  # type: ignore[arg-type]
    client = YouTubeClient(session=session, tracker=tracker, api_key="TEST", backoff_factor=0.0)  # type: ignore[arg-type]
    stage.run(session, client, "s", top_n_per_slice=10, dry_run=True)  # type: ignore[arg-type]

    queue = TaskQueue(session, "s")  # type: ignore[arg-type]
    assert queue.count(stage.KIND, status=PENDING) == 10
    pending_keys = {
        t.task_key
        for t in session.query(Task).filter(Task.status == PENDING).all()  # type: ignore[attr-defined]
    }
    assert pending_keys == {f"video:v{i:02d}" for i in range(40, 50)}


def test_out_of_sample_pending_task_is_marked_skipped_and_done_kept(session: object) -> None:
    _seed_game(session, "apex")
    _seed_video(session, "keep", "apex", "2020-06-01", views=10_000)
    _seed_video(session, "drop", "apex", "2020-06-01", views=100)
    _seed_video(session, "done", "apex", "2020-06-01", views=50)
    session.add(Comment(video_id="done", comment_id_hash="h1", comment_published_at=NOW))  # type: ignore[attr-defined]
    session.add(VideoCommentState(video_id="done", complete=True, n_stored=1))  # type: ignore[attr-defined]
    queue = TaskQueue(session, "s")  # type: ignore[arg-type]
    queue.enqueue(stage.KIND, "video:drop", payload={"video_id": "drop"}, priority=0)
    done_task = queue.enqueue(stage.KIND, "video:done", payload={"video_id": "done"}, priority=1)
    queue.complete(done_task)
    session.commit()  # type: ignore[attr-defined]

    pending, sampled = stage.sampled_videos(session, "s", top_n_per_slice=1)  # type: ignore[arg-type]
    skipped = stage.reconcile_queue(queue, sampled, pending)
    stage.enqueue(queue, pending)
    session.commit()  # type: ignore[attr-defined]

    assert skipped == 1
    assert queue._get(stage.KIND, "video:drop").status == SKIPPED  # type: ignore[union-attr]
    assert queue._get(stage.KIND, "video:keep").status == PENDING  # type: ignore[union-attr]
    assert queue._get(stage.KIND, "video:done").status == DONE  # type: ignore[union-attr]
    assert queue.progress(stage.KIND)[SKIPPED] == 1


def test_ordering_round_robins_games_outward_from_peak(session: object) -> None:
    _seed_game(session, "alpha", peak_month="2020-06")
    _seed_game(session, "beta", peak_month="2020-03")
    _seed_video(session, "a_far", "alpha", "2020-01-01", views=500)
    _seed_video(session, "a_peak", "alpha", "2020-06-01", views=100)
    _seed_video(session, "b_peak", "beta", "2020-03-01", views=100)
    _seed_video(session, "b_near", "beta", "2020-04-01", views=500)
    session.commit()  # type: ignore[attr-defined]

    pending, _ = stage.sampled_videos(session, "s", top_n_per_slice=5)  # type: ignore[arg-type]
    assert [vid for _, vid, _ in pending] == ["a_peak", "b_peak", "a_far", "b_near"]


def test_plan_comments_command_emits_no_request(
    tmp_path: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from ytcollector.db import create_all

    url = f"sqlite:///{tmp_path}/plan.db"  # type: ignore[str-bytes-safe]
    engine = create_engine(url, future=True)
    create_all(engine)
    with sessionmaker(bind=engine, future=True)() as session:
        _seed_game(session, "apex")
        _seed_video(session, "v1", "apex", "2020-06-01", views=1_000, comments=250)
        _seed_video(session, "v2", "apex", "2020-06-01", views=500, comments=100)
        session.commit()
    engine.dispose()

    monkeypatch.setenv("DATABASE_URL", url)
    with responses.RequestsMock() as mocked:
        result = CliRunner().invoke(app, ["plan", "--study", "s", "--comments"])
        assert len(mocked.calls) == 0

    assert result.exit_code == 0
    assert "sample: 2 videos" in result.output
    assert "estimated: 4 units" in result.output


def test_coverage_stats_view_weighted(session: object) -> None:
    _seed_game(session, "apex")
    _seed_video(session, "big", "apex", "2020-06-01", views=900)
    _seed_video(session, "small", "apex", "2020-06-01", views=100)
    session.add(VideoCommentState(video_id="big", complete=True, truncated=False, disabled=False))  # type: ignore[attr-defined]
    session.commit()  # type: ignore[attr-defined]

    stats = stage.coverage_stats(session, "s", top_n_per_slice=10)  # type: ignore[arg-type]
    assert stats["sampleVideos"] == 2
    assert stats["sampleComplete"] == 1
    assert stats["viewsTotal"] == 1000
    assert stats["viewsComplete"] == 900
    assert stats["viewCoverage"] == pytest.approx(0.9)
    assert stats["byGame"]["apex"]["viewCoverage"] == pytest.approx(0.9)


def test_coverage_stats_is_one_when_complete_video_has_all_views(session: object) -> None:
    _seed_game(session, "apex")
    _seed_video(session, "only", "apex", "2020-06-01", views=500)
    session.add(VideoCommentState(video_id="only", complete=True, truncated=False, disabled=False))  # type: ignore[attr-defined]
    session.commit()  # type: ignore[attr-defined]

    stats = stage.coverage_stats(session, "s", top_n_per_slice=10)  # type: ignore[arg-type]
    assert stats["viewCoverage"] == pytest.approx(1.0)
