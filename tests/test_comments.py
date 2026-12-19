"""Comment collection (SPEC section 5 step 4, milestone 4).

Privacy is a hard requirement here: no author, no author id, no text.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
import responses
from sqlalchemy import func, select

from ytcollector.client import API_ROOT, YouTubeClient
from ytcollector.models import (
    Comment,
    Game,
    GameVideo,
    VideoCommentState,
    VideoSnapshot,
)
from ytcollector.quota import QuotaLimits, QuotaTracker
from ytcollector.stages import comments as stage
from ytcollector.tasks import TaskQueue

NOW = datetime(2026, 1, 1, tzinfo=UTC)
KEY = "TEST-KEY"


@pytest.fixture
def tracker(session: object) -> QuotaTracker:
    return QuotaTracker(session, QuotaLimits(100, 10_000, 0.0))  # type: ignore[arg-type]


@pytest.fixture
def client(session: object, tracker: QuotaTracker) -> YouTubeClient:
    return YouTubeClient(session=session, tracker=tracker, api_key=KEY, backoff_factor=0.0)  # type: ignore[arg-type]


def add_video(session: object, video_id: str, game_id: str = "apex", comments: int = 100,
              views: int = 1000, match: bool = True) -> None:
    session.add(GameVideo(study="s", game_id=game_id, video_id=video_id,  # type: ignore[attr-defined]
                          period_start="2020-01-01", source="search",
                          title_match=match))
    session.add(VideoSnapshot(video_id=video_id, collected_at=NOW, channel_id="UC1",  # type: ignore[attr-defined]
                              comment_count=comments, view_count=views))


@pytest.fixture
def seeded(session: object) -> object:
    for game_id in ("apex", "pubg"):
        session.add(Game(study="s", game_id=game_id, game_name=game_id,  # type: ignore[attr-defined]
                         twitch_names=[game_id], yt_query=game_id, match_terms=[game_id],
                         role="leader", enabled=True))
    session.commit()  # type: ignore[attr-defined]
    return session


def thread(comment_id: str, published: str, likes: int = 1, replies: int = 0) -> dict:
    return {
        "id": comment_id,
        "snippet": {
            "totalReplyCount": replies,
            "topLevelComment": {
                "snippet": {
                    "publishedAt": published,
                    "likeCount": likes,
                    # Fields the collector must never keep:
                    "authorDisplayName": "Some Person",
                    "authorChannelId": {"value": "UCsecret"},
                    "textOriginal": "a comment body",
                },
            },
        },
    }


def page(items: list[dict], next_token: str | None = None) -> dict:
    body: dict = {"items": items}
    if next_token:
        body["nextPageToken"] = next_token
    return body


class TestDataMinimisation:
    def test_the_table_has_no_author_or_text_column(self) -> None:
        columns = {c.name for c in Comment.__table__.columns}
        assert columns == {
            "video_id", "comment_id_hash", "comment_published_at",
            "like_count", "reply_count", "collected_at",
        }

    @responses.activate
    def test_nothing_identifying_is_stored(
        self, seeded: object, client: YouTubeClient
    ) -> None:
        import gzip

        from ytcollector.models import RawResponse

        add_video(seeded, "v1")
        seeded.commit()  # type: ignore[attr-defined]
        responses.add(responses.GET, f"{API_ROOT}/commentThreads",
                      json=page([thread("c1", "2020-02-01T00:00:00Z")]))

        stage.run(seeded, client, "s")  # type: ignore[arg-type]

        row = seeded.scalar(select(Comment))  # type: ignore[attr-defined]
        stored = {c.name: getattr(row, c.name) for c in Comment.__table__.columns}
        blob = repr(stored)
        assert "Some Person" not in blob
        assert "UCsecret" not in blob
        assert "a comment body" not in blob

        raw_rows = list(seeded.scalars(select(RawResponse)))  # type: ignore[attr-defined]
        assert [r for r in raw_rows if r.endpoint == "commentThreads"] == []
        for raw in raw_rows:
            decoded = gzip.decompress(raw.body_gzip).decode()
            assert "Some Person" not in decoded
            assert "UCsecret" not in decoded
            assert "a comment body" not in decoded

    @responses.activate
    def test_comment_threads_requests_only_minimal_fields(
        self, seeded: object, client: YouTubeClient
    ) -> None:
        add_video(seeded, "v1")
        seeded.commit()  # type: ignore[attr-defined]
        responses.add(responses.GET, f"{API_ROOT}/commentThreads",
                      json=page([thread("c1", "2020-02-01T00:00:00Z")]))

        stage.run(seeded, client, "s")  # type: ignore[arg-type]

        assert "fields=" in responses.calls[0].request.url

    def test_the_comment_id_is_hashed_not_kept(self) -> None:
        digest = stage.hash_comment_id("UgzABC123")
        assert digest != "UgzABC123"
        assert len(digest) == 64
        assert stage.hash_comment_id("UgzABC123") == digest


class TestEligibility:
    def test_skips_videos_below_the_comment_threshold(self, seeded: object) -> None:
        add_video(seeded, "many", comments=100)
        add_video(seeded, "few", comments=5)
        seeded.commit()  # type: ignore[attr-defined]
        assert [v[1] for v in stage.eligible_videos(seeded, "s", min_comments=30)] == ["many"]  # type: ignore[arg-type]

    def test_skips_videos_that_do_not_match_the_game(self, seeded: object) -> None:
        add_video(seeded, "yes", match=True)
        add_video(seeded, "no", match=False)
        seeded.commit()  # type: ignore[attr-defined]
        assert [v[1] for v in stage.eligible_videos(seeded, "s")] == ["yes"]  # type: ignore[arg-type]

    def test_orders_by_views_inside_a_game(self, seeded: object) -> None:
        add_video(seeded, "small", views=10)
        add_video(seeded, "big", views=1_000_000)
        seeded.commit()  # type: ignore[attr-defined]
        assert [v[1] for v in stage.eligible_videos(seeded, "s")] == ["big", "small"]  # type: ignore[arg-type]

    def test_alternates_between_games(self, seeded: object) -> None:
        add_video(seeded, "a1", game_id="apex", views=100)
        add_video(seeded, "a2", game_id="apex", views=90)
        add_video(seeded, "p1", game_id="pubg", views=50)
        seeded.commit()  # type: ignore[attr-defined]
        # No game may monopolise the budget.
        assert [v[1] for v in stage.eligible_videos(seeded, "s")] == ["a1", "p1", "a2"]  # type: ignore[arg-type]

    def test_skips_videos_above_max_comments_cap(self, seeded: object) -> None:
        add_video(seeded, "ok", comments=1_000)
        add_video(seeded, "huge", comments=50_001)
        seeded.commit()  # type: ignore[attr-defined]
        assert [
            v[1] for v in stage.eligible_videos(seeded, "s", max_comments=50_000)  # type: ignore[arg-type]
        ] == ["ok"]

    def test_skips_complete_and_truncated_videos(self, seeded: object) -> None:
        add_video(seeded, "todo", comments=100)
        add_video(seeded, "done", comments=100)
        add_video(seeded, "trunc", comments=100)
        stage.mark_state(seeded, "done", complete=True)  # type: ignore[arg-type]
        stage.mark_state(seeded, "trunc", truncated=True)  # type: ignore[arg-type]
        seeded.commit()  # type: ignore[attr-defined]
        assert [v[1] for v in stage.eligible_videos(seeded, "s")] == ["todo"]  # type: ignore[arg-type]


class TestPagination:
    @responses.activate
    def test_follows_every_page(self, seeded: object, client: YouTubeClient) -> None:
        add_video(seeded, "v1")
        seeded.commit()  # type: ignore[attr-defined]
        responses.add(responses.GET, f"{API_ROOT}/commentThreads",
                      json=page([thread("c1", "2020-02-01T00:00:00Z")], "TOKEN2"))
        responses.add(responses.GET, f"{API_ROOT}/commentThreads",
                      json=page([thread("c2", "2020-01-01T00:00:00Z")]))

        result = stage.run(seeded, client, "s")  # type: ignore[arg-type]

        assert result.items == 2
        assert len(responses.calls) == 2

    @responses.activate
    def test_the_cap_marks_the_video_truncated(
        self, seeded: object, client: YouTubeClient
    ) -> None:
        add_video(seeded, "v1")
        seeded.commit()  # type: ignore[attr-defined]
        for _ in range(5):
            responses.add(responses.GET, f"{API_ROOT}/commentThreads",
                          json=page([thread("c", "2020-02-01T00:00:00Z")], "MORE"))

        # 200 threads = 2 pages, then stop.
        stage.run(seeded, client, "s", max_threads_per_video=200)  # type: ignore[arg-type]

        state = seeded.get(VideoCommentState, "v1")  # type: ignore[attr-defined]
        assert state.truncated is True
        assert len(responses.calls) == 2

    @responses.activate
    def test_a_resumed_video_sends_its_page_token(
        self, seeded: object, client: YouTubeClient
    ) -> None:
        add_video(seeded, "v1")
        seeded.commit()  # type: ignore[attr-defined]
        queue = TaskQueue(seeded, "s")  # type: ignore[arg-type]
        stage.enqueue(queue, stage.eligible_videos(seeded, "s"))  # type: ignore[arg-type]
        task = queue.claim(stage.KIND)
        queue.pause(task, cursor="RESUME_HERE")
        seeded.commit()  # type: ignore[attr-defined]
        responses.add(responses.GET, f"{API_ROOT}/commentThreads",
                      json=page([thread("c1", "2020-02-01T00:00:00Z")]))

        stage.run(seeded, client, "s")  # type: ignore[arg-type]

        assert "pageToken=RESUME_HERE" in responses.calls[0].request.url

    @responses.activate
    def test_quota_exhausted_mid_video_persists_cursor_for_next_run(
        self, seeded: object, client: YouTubeClient, tracker: QuotaTracker
    ) -> None:
        add_video(seeded, "v1")
        seeded.commit()  # type: ignore[attr-defined]
        responses.add(responses.GET, f"{API_ROOT}/commentThreads",
                      json=page([thread("c1", "2020-02-01T00:00:00Z")], "PAGE2"))
        responses.add(responses.GET, f"{API_ROOT}/commentThreads", status=403, json={
            "error": {"code": 403, "message": "quota",
                      "errors": [{"reason": "quotaExceeded"}]}})

        result = stage.run(seeded, client, "s", reserve=0)  # type: ignore[arg-type]

        assert result.stopped_on_quota is True
        task = TaskQueue(seeded, "s")._get(stage.KIND, "video:v1")  # type: ignore[arg-type]
        assert task is not None
        assert task.status == "pending"
        assert task.cursor == "PAGE2"
        assert task.payload["pages_fetched"] == 1
        assert seeded.get(VideoCommentState, "v1") is None  # type: ignore[attr-defined]

    @responses.activate
    def test_cumulative_cap_holds_across_resumed_runs(
        self, seeded: object, client: YouTubeClient
    ) -> None:
        add_video(seeded, "v1")
        seeded.commit()  # type: ignore[attr-defined]
        # Page 1 succeeds then hits quota; cap is 2 pages (200 threads).
        responses.add(responses.GET, f"{API_ROOT}/commentThreads",
                      json=page([thread("c1", "2020-02-01T00:00:00Z")], "PAGE2"))
        responses.add(responses.GET, f"{API_ROOT}/commentThreads", status=403, json={
            "error": {"code": 403, "message": "quota",
                      "errors": [{"reason": "quotaExceeded"}]}})

        stage.run(seeded, client, "s", max_threads_per_video=200, reserve=0)  # type: ignore[arg-type]

        # Next day: quota reset, only 1 page remains before hitting cumulative cap.
        from ytcollector.models import QuotaLedger
        from ytcollector.quota import pacific_date

        ledger = seeded.get(QuotaLedger, pacific_date())  # type: ignore[attr-defined]
        ledger.units_exhausted = False
        seeded.commit()  # type: ignore[attr-defined]
        responses.add(responses.GET, f"{API_ROOT}/commentThreads",
                      json=page([thread("c2", "2020-01-01T00:00:00Z")], "PAGE3"))

        stage.run(seeded, client, "s", max_threads_per_video=200, reserve=0)  # type: ignore[arg-type]

        state = seeded.get(VideoCommentState, "v1")  # type: ignore[attr-defined]
        assert state.truncated is True
        assert "pageToken=PAGE2" in responses.calls[2].request.url
        assert len(responses.calls) == 3


class TestFailureModes:
    @responses.activate
    def test_disabled_comments_mark_the_video_and_continue(
        self, seeded: object, client: YouTubeClient
    ) -> None:
        add_video(seeded, "v1", game_id="apex")
        add_video(seeded, "v2", game_id="pubg")
        seeded.commit()  # type: ignore[attr-defined]
        responses.add(responses.GET, f"{API_ROOT}/commentThreads", status=403, json={
            "error": {"code": 403, "message": "disabled",
                      "errors": [{"reason": "commentsDisabled"}]}})
        responses.add(responses.GET, f"{API_ROOT}/commentThreads",
                      json=page([thread("c1", "2020-02-01T00:00:00Z")]))

        result = stage.run(seeded, client, "s")  # type: ignore[arg-type]

        assert result.processed == 2
        assert result.errors == 0
        flagged = [  # type: ignore[attr-defined]
            st for st in seeded.scalars(select(VideoCommentState)) if st.disabled
        ]
        assert len(flagged) == 1

    @responses.activate
    def test_403_quota_exceeded_pauses_without_disabling(
        self, seeded: object, client: YouTubeClient
    ) -> None:
        add_video(seeded, "v1")
        seeded.commit()  # type: ignore[attr-defined]
        responses.add(responses.GET, f"{API_ROOT}/commentThreads", status=403, json={
            "error": {"code": 403, "message": "quota",
                      "errors": [{"reason": "quotaExceeded"}]}})

        result = stage.run(seeded, client, "s", reserve=0)  # type: ignore[arg-type]

        assert result.stopped_on_quota is True
        assert result.errors == 0
        state = seeded.get(VideoCommentState, "v1")  # type: ignore[attr-defined]
        assert state is None
        assert TaskQueue(seeded, "s").count(stage.KIND, status="pending") == 1  # type: ignore[arg-type]

    @responses.activate
    def test_403_unrelated_reason_does_not_disable_video(
        self, seeded: object, client: YouTubeClient
    ) -> None:
        add_video(seeded, "v1")
        seeded.commit()  # type: ignore[attr-defined]
        responses.add(responses.GET, f"{API_ROOT}/commentThreads", status=403, json={
            "error": {"code": 403, "message": "forbidden",
                      "errors": [{"reason": "forbidden"}]}})

        result = stage.run(seeded, client, "s", reserve=0)  # type: ignore[arg-type]

        assert result.errors == 5
        assert seeded.get(VideoCommentState, "v1") is None  # type: ignore[attr-defined]
        assert TaskQueue(seeded, "s").count(stage.KIND, status="failed") == 1  # type: ignore[arg-type]

    @responses.activate
    def test_the_unit_reserve_is_respected(
        self, seeded: object, client: YouTubeClient, tracker: QuotaTracker
    ) -> None:
        add_video(seeded, "v1")
        seeded.commit()  # type: ignore[attr-defined]
        responses.add(responses.GET, f"{API_ROOT}/commentThreads", json=page([]))
        # 9500 spent of 10000: the 1000-unit reserve is already breached.
        tracker.record_units(9_500)

        result = stage.run(seeded, client, "s", reserve=1_000)  # type: ignore[arg-type]

        assert result.stopped_on_quota
        assert len(responses.calls) == 0

    @responses.activate
    def test_dry_run_emits_no_request(self, seeded: object, client: YouTubeClient) -> None:
        add_video(seeded, "v1")
        seeded.commit()  # type: ignore[attr-defined]
        result = stage.run(seeded, client, "s", dry_run=True)  # type: ignore[arg-type]
        assert result.processed == 1
        assert len(responses.calls) == 0


class TestMonthlyCounts:
    @responses.activate
    def test_counts_comments_per_month(self, seeded: object, client: YouTubeClient) -> None:
        add_video(seeded, "v1")
        seeded.commit()  # type: ignore[attr-defined]
        responses.add(responses.GET, f"{API_ROOT}/commentThreads", json=page([
            thread("c1", "2020-01-05T00:00:00Z"),
            thread("c2", "2020-01-20T00:00:00Z"),
            thread("c3", "2020-02-02T00:00:00Z"),
        ]))

        stage.run(seeded, client, "s")  # type: ignore[arg-type]

        assert stage.monthly_counts(seeded, "v1") == {"2020-01": 2, "2020-02": 1}  # type: ignore[arg-type]

    @responses.activate
    def test_duplicate_comments_are_stored_once(
        self, seeded: object, client: YouTubeClient
    ) -> None:
        add_video(seeded, "v1")
        seeded.commit()  # type: ignore[attr-defined]
        responses.add(responses.GET, f"{API_ROOT}/commentThreads", json=page([
            thread("c1", "2020-01-05T00:00:00Z"),
            thread("c1", "2020-01-05T00:00:00Z"),
        ]))

        stage.run(seeded, client, "s")  # type: ignore[arg-type]

        assert len(list(seeded.scalars(select(Comment)))) == 1  # type: ignore[attr-defined]


class TestMemoryAndQueries:
    """Regression: the container was killed partway through a popular video.

    Storing each comment with `session.merge` issued one SELECT per row and kept
    every object in the identity map, so memory grew with the comment count until
    the process died. Pages are now bulk-inserted and released.
    """

    @responses.activate
    def test_the_session_does_not_grow_with_the_comment_count(
        self, seeded: object, client: YouTubeClient
    ) -> None:
        add_video(seeded, "v1")
        seeded.commit()  # type: ignore[attr-defined]
        for page_index in range(5):
            items = [
                thread(f"c{page_index}-{i}", "2020-02-01T00:00:00Z") for i in range(100)
            ]
            responses.add(responses.GET, f"{API_ROOT}/commentThreads",
                          json=page(items, "NEXT" if page_index < 4 else None))

        stage.run(seeded, client, "s")  # type: ignore[arg-type]

        assert seeded.scalar(  # type: ignore[attr-defined]
            select(func.count()).select_from(Comment)
        ) == 500
        # 500 rows stored, but nothing like 500 objects kept around.
        assert len(seeded.identity_map) < 50  # type: ignore[attr-defined]

    @responses.activate
    def test_a_page_is_one_statement_not_one_per_comment(
        self, seeded: object, client: YouTubeClient
    ) -> None:
        from sqlalchemy import event

        add_video(seeded, "v1")
        seeded.commit()  # type: ignore[attr-defined]
        responses.add(responses.GET, f"{API_ROOT}/commentThreads", json=page(
            [thread(f"c{i}", "2020-02-01T00:00:00Z") for i in range(100)]))

        statements: list[str] = []

        def record(conn, cursor, statement, parameters, context, executemany):  # type: ignore[no-untyped-def]
            if "comments" in statement.lower():
                statements.append(statement)

        engine = seeded.get_bind()  # type: ignore[attr-defined]
        event.listen(engine, "before_cursor_execute", record)
        try:
            stage.run(seeded, client, "s")  # type: ignore[arg-type]
        finally:
            event.remove(engine, "before_cursor_execute", record)

        inserts = [
            s for s in statements if s.lstrip().upper().startswith("INSERT INTO COMMENTS ")
        ]
        assert len(inserts) == 1, f"expected one bulk insert, got {len(inserts)}"

    @responses.activate
    def test_repeated_ids_inside_one_page_are_stored_once(
        self, seeded: object, client: YouTubeClient
    ) -> None:
        add_video(seeded, "v1")
        seeded.commit()  # type: ignore[attr-defined]
        responses.add(responses.GET, f"{API_ROOT}/commentThreads", json=page([
            thread("same", "2020-02-01T00:00:00Z"),
            thread("same", "2020-02-01T00:00:00Z"),
            thread("other", "2020-03-01T00:00:00Z"),
        ]))

        stage.run(seeded, client, "s")  # type: ignore[arg-type]

        assert seeded.scalar(  # type: ignore[attr-defined]
            select(func.count()).select_from(Comment)
        ) == 2


class TestSessionStaysUsable:
    """Regression: committing each page must not detach the task being worked on.

    An `expunge_all` added with the memory fix detached the Task the loop still
    held, so the comments stage died partway through with a
    DetachedInstanceError — and `build-tables` never ran.
    """

    @responses.activate
    def test_the_task_survives_a_multi_page_video(
        self, seeded: object, client: YouTubeClient
    ) -> None:
        add_video(seeded, "v1")
        seeded.commit()  # type: ignore[attr-defined]
        for index in range(4):
            items = [thread(f"c{index}-{i}", "2020-02-01T00:00:00Z") for i in range(100)]
            responses.add(responses.GET, f"{API_ROOT}/commentThreads",
                          json=page(items, "NEXT" if index < 3 else None))

        result = stage.run(seeded, client, "s")  # type: ignore[arg-type]

        assert result.errors == 0
        assert result.processed == 1
        assert TaskQueue(seeded, "s").count("comments", status="done") == 1  # type: ignore[arg-type]

    @responses.activate
    def test_several_videos_in_a_row_still_work(
        self, seeded: object, client: YouTubeClient
    ) -> None:
        for video_id in ("v1", "v2", "v3"):
            add_video(seeded, video_id)
        seeded.commit()  # type: ignore[attr-defined]
        for _ in range(3):
            responses.add(responses.GET, f"{API_ROOT}/commentThreads", json=page(
                [thread(f"c{_}", "2020-02-01T00:00:00Z")]))

        result = stage.run(seeded, client, "s")  # type: ignore[arg-type]

        assert result.processed == 3
        assert result.errors == 0


class TestDailyRollupAndCompaction:
    @responses.activate
    def test_compact_on_complete_rolls_up_and_empties_raw_comments(
        self, seeded: object, client: YouTubeClient
    ) -> None:
        from ytcollector.models import VideoCommentDay

        add_video(seeded, "v1")
        seeded.commit()  # type: ignore[attr-defined]
        responses.add(responses.GET, f"{API_ROOT}/commentThreads", json=page([
            thread("c1", "2020-01-05T10:00:00Z", likes=3, replies=1),
            thread("c2", "2020-01-05T14:00:00Z", likes=2, replies=0),
            thread("c3", "2020-02-02T09:00:00Z", likes=4, replies=2),
        ]))

        stage.run(seeded, client, "s", compact=True)  # type: ignore[arg-type]

        assert seeded.scalar(select(func.count()).select_from(Comment)) == 0  # type: ignore[attr-defined]
        days = list(seeded.scalars(select(VideoCommentDay).order_by(VideoCommentDay.day)))  # type: ignore[attr-defined]
        assert [(d.day, d.n_comments, d.likes_sum, d.replies_sum) for d in days] == [
            ("2020-01-05", 2, 5, 1),
            ("2020-02-02", 1, 4, 2),
        ]
        assert stage.monthly_counts(seeded, "v1") == {"2020-01": 2, "2020-02": 1}  # type: ignore[arg-type]
        state = seeded.get(VideoCommentState, "v1")  # type: ignore[attr-defined]
        assert state.oldest_comment_at is not None
        assert state.newest_comment_at is not None

    def test_compact_completed_videos_skips_incomplete_and_cohort(
        self, seeded: object
    ) -> None:
        for vid, source, complete, truncated in (
            ("done", "search", True, False),
            ("trunc", "search", False, True),
            ("part", "search", False, False),
            ("coh", "cohort", True, False),
        ):
            seeded.add(GameVideo(  # type: ignore[attr-defined]
                study="s", game_id="apex", video_id=vid,
                period_start="2020-01-01", source=source, title_match=True,
            ))
            seeded.add(Comment(  # type: ignore[attr-defined]
                video_id=vid, comment_id_hash=f"h-{vid}",
                comment_published_at=datetime(2020, 1, 10, tzinfo=UTC),
            ))
            seeded.add(VideoCommentState(  # type: ignore[attr-defined]
                video_id=vid, complete=complete, truncated=truncated, disabled=False, n_stored=1,
            ))
        seeded.commit()  # type: ignore[attr-defined]

        dry_videos, dry_rows = stage.compact_completed_videos(seeded, dry_run=True)  # type: ignore[arg-type]
        assert (dry_videos, dry_rows) == (2, 2)
        assert seeded.scalar(select(func.count()).select_from(Comment)) == 4  # type: ignore[attr-defined]

        videos_done, rows_done = stage.compact_completed_videos(seeded)  # type: ignore[arg-type]
        assert (videos_done, rows_done) == (2, 2)
        remaining = set(seeded.scalars(select(Comment.video_id)))  # type: ignore[attr-defined]
        assert remaining == {"part", "coh"}
