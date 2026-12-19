"""Tests for calibration cohort C1, incremental comments, and isolation."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
import responses
from fastapi.testclient import TestClient

from ytcollector import attention as attention_module
from ytcollector import daily as daily_module
from ytcollector import tables
from ytcollector.client import API_ROOT, YouTubeClient
from ytcollector.config import GameConfig, StudyConfig
from ytcollector.models import (
    CohortVideo,
    Comment,
    Game,
    GameMonth,
    GameVideo,
    VideoCommentState,
    VideoSnapshot,
)
from ytcollector.quota import QuotaLimits, QuotaTracker
from ytcollector.stages import cohort as cohort_stage
from ytcollector.stages import comments as comments_stage
from ytcollector.web import app as web


def _make_client(session: object, *, search_limit: int = 100, units_limit: int = 10_000) -> YouTubeClient:
    tracker = QuotaTracker(session, QuotaLimits(search_limit, units_limit, 0.0))  # type: ignore[arg-type]
    return YouTubeClient(session=session, tracker=tracker, api_key="TEST-KEY", backoff_factor=0.0)  # type: ignore[arg-type]


def _seed_games(session: object, study: str = "s", game_ids: tuple[str, ...] = ("fortnite", "pubg")) -> None:
    for gid in game_ids:
        session.add(  # type: ignore[attr-defined]
            Game(
                study=study,
                game_id=gid,
                game_name=gid.title(),
                twitch_names=[gid.title()],
                yt_query=f'"{gid}"',
                match_terms=[gid],
                exclude_terms=[],
                role="leader",
                enabled=True,
                first_month="2020-01",
                last_month="2020-02",
                peak_month="2020-01",
                months_in_top200=2,
            )
        )
    session.commit()  # type: ignore[attr-defined]


def _video_item(vid: str, title: str, published_at: datetime, views: int = 1000) -> dict:
    return {
        "id": vid,
        "snippet": {
            "channelId": "UC1",
            "title": title,
            "description": title,
            "publishedAt": published_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
        "contentDetails": {"duration": "PT10M"},
        "statistics": {"viewCount": str(views), "commentCount": "50"},
    }


def _comment_item(cid: str, published_at: str) -> dict:
    return {
        "id": cid,
        "snippet": {
            "totalReplyCount": 0,
            "topLevelComment": {"snippet": {"publishedAt": published_at, "likeCount": 1}},
        },
    }


def test_default_calibration_config_matches_spec() -> None:
    cfg = cohort_stage.load_cohort("calibration")
    assert cfg.cohort == "calibration"
    assert cfg.study == "battle_royale"
    assert cfg.games == [
        "fortnite",
        "apex-legends",
        "call-of-duty-warzone",
        "pubg",
        "fall-guys",
    ]
    assert cfg.enrollment_days == 14
    assert cfg.videos_per_game_per_day == 10
    assert cfg.tracking_days == 56
    assert cfg.search_calls_per_day == 6
    assert cfg.units_per_day == 500


class TestEnrollment:
    @responses.activate
    def test_respects_search_budget_deduplicates_and_filters_matches(self, session: object) -> None:
        _seed_games(session, game_ids=("fortnite", "pubg", "apex-legends"))
        client = _make_client(session)
        cfg = cohort_stage.CohortConfig(
            cohort="cal",
            study="s",
            games=["fortnite", "pubg", "apex-legends"],
            enrollment_days=14,
            videos_per_game_per_day=1,
            search_calls_per_day=2,
        )
        now = datetime(2026, 12, 19, 8, 0, tzinfo=UTC)
        responses.add(
            responses.GET,
            f"{API_ROOT}/search",
            json={"items": [{"id": {"videoId": "bad"}}, {"id": {"videoId": "fn1"}}, {"id": {"videoId": "fn2"}}]},
        )
        responses.add(
            responses.GET,
            f"{API_ROOT}/videos",
            json={
                "items": [
                    _video_item("bad", "Cooking soup", now - timedelta(hours=10)),
                    _video_item("fn1", "Fortnite highlights", now - timedelta(hours=6)),
                    _video_item("fn2", "Fortnite wins", now - timedelta(hours=4)),
                ]
            },
        )
        responses.add(
            responses.GET,
            f"{API_ROOT}/search",
            json={"items": [{"id": {"videoId": "fn1"}}, {"id": {"videoId": "pg1"}}]},
        )
        responses.add(
            responses.GET,
            f"{API_ROOT}/videos",
            json={"items": [_video_item("pg1", "PUBG clutch", now - timedelta(hours=5))]},
        )

        res = cohort_stage.enroll(session, client, cfg, now=now)  # type: ignore[arg-type]
        assert res.search_calls == 2  # stopped before apex-legends
        assert res.enrolled == 2

        rows = session.query(CohortVideo).order_by(CohortVideo.video_id).all()  # type: ignore[attr-defined]
        assert [r.video_id for r in rows] == ["fn1", "pg1"]
        links = session.query(GameVideo).all()  # type: ignore[attr-defined]
        assert all(link.source == "cohort" for link in links)

        # Second call after enrollment window closes makes zero API calls.
        calls_before = len(responses.calls)
        closed = cohort_stage.enroll(
            session, client, cfg, now=now + timedelta(days=14)  # type: ignore[arg-type]
        )
        assert closed.window_closed is True
        assert closed.search_calls == 0
        assert len(responses.calls) == calls_before


class TestTracking:
    @responses.activate
    def test_schedule_lost_after_three_misses_and_done_at_tracking_until(
        self, session: object
    ) -> None:
        _seed_games(session, game_ids=("fortnite",))
        client = _make_client(session)
        cfg = cohort_stage.CohortConfig(
            cohort="cal", study="s", games=["fortnite"], tracking_days=56
        )
        t0 = datetime(2026, 11, 1, 8, 0, tzinfo=UTC)
        for vid in ("keep", "gone"):
            session.add(VideoSnapshot(video_id=vid, collected_at=t0, published_at=t0, view_count=100))  # type: ignore[attr-defined]
            session.add(  # type: ignore[attr-defined]
                CohortVideo(
                    cohort="cal",
                    video_id=vid,
                    game_id="fortnite",
                    enrolled_at=t0,
                    tracking_until=t0 + timedelta(days=56),
                    status="tracking",
                    missed_checks=0,
                    last_tracked_at=t0,
                )
            )
        session.commit()  # type: ignore[attr-defined]

        # 12 hours later: neither is due yet (interval=1d).
        early = cohort_stage.track(session, client, cfg, now=t0 + timedelta(hours=12))  # type: ignore[arg-type]
        assert early.calls == 0

        # Miss 1 at day 1, miss 2 at day 2, miss 3 at day 3 for "gone".
        for day in (1, 2, 3):
            responses.add(
                responses.GET,
                f"{API_ROOT}/videos",
                json={"items": [_video_item("keep", "Fortnite", t0, views=100 * (day + 1))]},
            )
            res = cohort_stage.track(session, client, cfg, now=t0 + timedelta(days=day))  # type: ignore[arg-type]
            assert res.tracked == 1
            if day == 3:
                assert res.lost == 1

        gone = session.get(CohortVideo, ("cal", "gone"))  # type: ignore[attr-defined]
        assert gone.status == "lost"
        assert gone.missed_checks == 3
        # Existing snapshot of lost video is preserved.
        assert session.query(VideoSnapshot).filter_by(video_id="gone").count() == 1  # type: ignore[attr-defined]

        # At day 16 (age > 14 -> every 2 days): 1 day after day 15 is NOT due.
        keep = session.get(CohortVideo, ("cal", "keep"))  # type: ignore[attr-defined]
        keep.last_tracked_at = t0 + timedelta(days=15)
        session.commit()  # type: ignore[attr-defined]
        assert cohort_stage.track(session, client, cfg, now=t0 + timedelta(days=16)).calls == 0  # type: ignore[arg-type]

        # At day 17 (2 days after day 15): due.
        responses.add(
            responses.GET,
            f"{API_ROOT}/videos",
            json={"items": [_video_item("keep", "Fortnite", t0, views=500)]},
        )
        assert cohort_stage.track(session, client, cfg, now=t0 + timedelta(days=17)).tracked == 1  # type: ignore[arg-type]

        # At day 30 (age > 28 -> every 7 days): 5 days later is NOT due.
        keep.last_tracked_at = t0 + timedelta(days=30)
        session.commit()  # type: ignore[attr-defined]
        assert cohort_stage.track(session, client, cfg, now=t0 + timedelta(days=35)).calls == 0  # type: ignore[arg-type]

        # At day 56 (tracking_until): final snapshot taken and status becomes done.
        responses.add(
            responses.GET,
            f"{API_ROOT}/videos",
            json={"items": [_video_item("keep", "Fortnite", t0, views=1000)]},
        )
        final = cohort_stage.track(session, client, cfg, now=t0 + timedelta(days=56))  # type: ignore[arg-type]
        assert final.done == 1
        assert session.get(CohortVideo, ("cal", "keep")).status == "done"  # type: ignore[attr-defined]


class TestIncrementalComments:
    @responses.activate
    def test_stops_at_first_fully_known_page(self, session: object) -> None:
        client = _make_client(session)
        # Pre-seed known older comments (c3, c4).
        for cid, ts in (("c3", "2026-12-02T00:00:00Z"), ("c4", "2026-12-01T00:00:00Z")):
            session.add(  # type: ignore[attr-defined]
                Comment(
                    video_id="v1",
                    comment_id_hash=comments_stage.hash_comment_id(cid),
                    comment_published_at=datetime.fromisoformat(ts),
                )
            )
        session.commit()  # type: ignore[attr-defined]

        # Page 1 has 1 new (c1) + 1 known (c3) -> continue.
        responses.add(
            responses.GET,
            f"{API_ROOT}/commentThreads",
            json={
                "nextPageToken": "p2",
                "items": [
                    _comment_item("c1", "2026-12-04T00:00:00Z"),
                    _comment_item("c3", "2026-12-02T00:00:00Z"),
                ],
            },
        )
        # Page 2 has only known (c3, c4) -> stop even though nextPageToken=p3 exists!
        responses.add(
            responses.GET,
            f"{API_ROOT}/commentThreads",
            json={
                "nextPageToken": "p3",
                "items": [
                    _comment_item("c3", "2026-12-02T00:00:00Z"),
                    _comment_item("c4", "2026-12-01T00:00:00Z"),
                ],
            },
        )

        stored, token, outcome = comments_stage.collect_video(
            session, client, "v1", compact=False, incremental=True  # type: ignore[arg-type]
        )
        assert len(responses.calls) == 2
        assert stored == 1
        assert token is None
        assert outcome == "complete"
        state = session.get(VideoCommentState, "v1")  # type: ignore[attr-defined]
        assert state.complete is True
        assert state.n_stored == 1


class TestCohortIsolation:
    def test_cohort_videos_are_excluded_from_tables_attention_and_web_counts(
        self, client: TestClient
    ) -> None:
        import os

        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker

        engine = create_engine(os.environ["DATABASE_URL"], future=True)
        now = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
        with sessionmaker(bind=engine, future=True)() as session:
            session.add(
                GameVideo(
                    study="battle_royale",
                    game_id="fortnite",
                    video_id="coh1",
                    period_start="2026-12-01",
                    source="cohort",
                    title_match=True,
                )
            )
            session.add(
                VideoSnapshot(
                    video_id="coh1",
                    collected_at=now,
                    channel_id="UC_COH",
                    published_at=now,
                    view_count=5_000_000,
                    comment_count=100,
                )
            )
            session.add(
                CohortVideo(
                    cohort="calibration",
                    video_id="coh1",
                    game_id="fortnite",
                    enrolled_at=now,
                    tracking_until=now + timedelta(days=56),
                    status="tracking",
                )
            )
            session.commit()

            links = tables.game_video_links(session, "battle_royale")
            assert "coh1" not in set(links["video_id"])
            assert tables.build_game_month(session, "battle_royale")["views_sum"].sum() == 1000

            attention_module.build(session, "battle_royale")
            rows = session.query(GameMonth).filter_by(study="battle_royale").all()
            assert all((r.attention_raw or 0) < 5_000_000 for r in rows)

            pending, sampled = comments_stage.sampled_videos(session, "battle_royale", top_n_per_slice=10)
            assert "coh1" not in sampled
            assert all(vid != "coh1" for _, vid, _ in pending)

            # Active cohort video is also excluded from normal weekly refresh.
            stale_cohort = session.query(VideoSnapshot).filter_by(video_id="coh1").one()
            stale_cohort.collected_at = now - timedelta(days=30)
            session.commit()
            assert "coh1" not in daily_module.videos_due_for_refresh(session, "battle_royale")

        web.clear_state_cache()
        state = client.get("/api/state").json()
        # Only fixture video v1 counts, never cohort-only coh1.
        assert state["counts"]["videos"] == 1
        assert state["counts"]["matched"] == 1
        assert state["counts"]["links"] == 1


class TestDailyIntegration:
    @responses.activate
    def test_cohort_enroll_runs_before_main_search(
        self, session: object, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _seed_games(session, study="s", game_ids=("fortnite",))
        study = StudyConfig(
            study="s",
            title="S",
            months_before_first=0,
            months_after_last=0,
            games=[
                GameConfig(
                    game_id="fortnite",
                    game_name="Fortnite",
                    twitch_names=["Fortnite"],
                    yt_query='"Fortnite"',
                    match_terms=["Fortnite"],
                    role="leader",
                )
            ],
        )
        cfg = cohort_stage.CohortConfig(
            cohort="calibration",
            study="s",
            games=["fortnite"],
            search_calls_per_day=1,
            videos_per_game_per_day=1,
        )
        monkeypatch.setattr(cohort_stage, "load_cohort", lambda _name="calibration": cfg)
        call_order: list[str] = []
        orig_enroll = cohort_stage.enroll

        def wrapped_enroll(*args, **kwargs):  # type: ignore[no-untyped-def]
            call_order.append("cohort_enroll")
            return orig_enroll(*args, **kwargs)

        monkeypatch.setattr(cohort_stage, "enroll", wrapped_enroll)
        monkeypatch.setattr(
            daily_module.search_stage,
            "run",
            lambda *args, **kwargs: (call_order.append("main_search") or daily_module.search_stage.StageResult()),
        )

        responses.add(responses.GET, f"{API_ROOT}/search", json={"items": [{"id": {"videoId": "fn_c"}}]})
        responses.add(
            responses.GET,
            f"{API_ROOT}/videos",
            json={"items": [_video_item("fn_c", "Fortnite live", datetime.now(UTC))]},
        )
        client = _make_client(session)
        summary = daily_module.run(
            session,  # type: ignore[arg-type]
            client,
            study,
            {"search": {"slicing": "month", "pages_per_slice": 1}, "comments": {"min_comments": 30}},
        )
        assert call_order == ["cohort_enroll", "main_search"]
        assert summary.cohort_enrolled == 1
