"""The read-only web view (outside SPEC section 13, added on request).

The property that matters most: it must never write and never reach the API.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest
import responses
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from ytcollector import config
from ytcollector.quota import PACIFIC
from ytcollector.web import app as web


class TestEndpoints:
    def test_healthz_is_cheap_and_green(self, client: TestClient) -> None:
        assert client.get("/healthz").json() == {"status": "ok"}

    def test_the_page_renders_with_its_figures_already_in_the_html(
        self, client: TestClient
    ) -> None:
        body = client.get("/").text
        assert body.startswith("<!doctype html>")
        # Readable without JavaScript: every figure is already in the markup.
        head = body.split('<script id="state"')[0]
        assert "39" in head
        assert "1 600" in head  # the slice total, grouped the French way

        # The only placeholders left are the chart canvases, which a script draws.
        placeholders = re.findall(r"<([a-z]+)([^>]*)>—<", head)
        for tag, attrs in placeholders:
            assert 'class="canvas"' in attrs or "data-chart" in attrs, (tag, attrs)

    def test_state_reports_the_collection(self, client: TestClient) -> None:
        state = client.get("/api/state").json()
        assert state["counts"]["games"] == 39
        assert state["counts"]["gamesTotal"] == 43
        assert state["counts"]["videos"] == 1
        assert state["counts"]["matched"] == 1
        assert state["progress"]["totalSlices"] > 1000
        assert state["progress"]["daysRemaining"] >= 1

    def test_state_carries_the_twitch_series(self, client: TestClient) -> None:
        series = client.get("/api/state").json()["series"]
        fortnite = next(s for s in series if s["game_id"] == "fortnite")
        assert fortnite["leader"] is True
        assert len(fortnite["points"]) == 87

    def test_attention_is_empty_until_the_score_is_built(self, client: TestClient) -> None:
        assert client.get("/api/state").json()["attention"] == []

    def test_three_sources_before_youtube_collection(self, client: TestClient) -> None:
        tri = client.get("/api/state").json()["triSource"]
        assert tri["summary"]["totalGames"] == len(tri["games"]) == 39
        assert tri["summary"]["withGtAndTwitch"] > 0
        assert tri["summary"]["withAllThree"] == 0
        for game in tri["games"]:
            assert "rawSeries" not in game
            assert not game["series"]["youtube"]
            assert game["youtubeReliability"]["status"] == "indisponible"
            for points in game["series"].values():
                assert all(0 <= value <= 100 for _, value in points)
                assert all(game["window"]["start"] <= m <= "2024-09" for m, _ in points)
        games = {g["game_id"]: g for g in tri["games"]}
        assert games["call-of-duty-warzone"]["window"]["start"] == "2020-03"
        assert games["rumbleverse"]["peaks"]["gtWebGlobal"] == "2025-08"
        assert games["rumbleverse"]["peakOutsideWindow"]["gtWeb"]
        assert games["rumbleverse"]["lags"]["gtWebVsTwitch"] is None

    def test_trends_cache_tracks_missing_replaced_and_moved_csv(
        self, client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = tmp_path / "trends.csv"
        monkeypatch.setattr(config, "GOOGLE_TRENDS_CSV", path)
        assert web.trends_frame().empty
        assert client.get("/api/state").json()["triSource"]["summary"]["withGtAndTwitch"] == 0
        header = "game_id,year,month,year_month,gt_web,gt_youtube\n"
        path.write_text(header + "fortnite,2020,4,2020-04,10,0\n", encoding="utf-8")
        frame = web.trends_frame()
        assert frame is web.trends_frame() and frame.gt_web[0] == 10
        assert client.get("/api/state").json()["triSource"]["summary"]["withGtAndTwitch"] == 1
        replacement = tmp_path / "replacement.csv"
        replacement.write_text(header + "fortnite,2020,4,2020-04,20,0\n", encoding="utf-8")
        stamp = path.stat().st_mtime_ns + 2_000_000_000
        os.utime(replacement, ns=(stamp, stamp))
        replacement.replace(path)
        assert web.trends_frame().gt_web[0] == 20
        replacement.write_text(header + "fortnite,2020,4,2020-04,30,0\n", encoding="utf-8")
        os.utime(replacement, ns=(stamp, stamp))
        monkeypatch.setattr(config, "GOOGLE_TRENDS_CSV", replacement)
        assert web.trends_frame().gt_web[0] == 30
        replacement.unlink()
        assert web.trends_frame().empty


class TestItNeverSpends:
    @responses.activate
    def test_no_request_reaches_the_api(self, client: TestClient) -> None:
        # responses with no registered mock turns any outbound call into an error.
        client.get("/")
        client.get("/api/state")
        assert len(responses.calls) == 0

    def test_it_does_not_need_an_api_key(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("YOUTUBE_API_KEY", raising=False)
        assert client.get("/api/state").status_code == 200

    def test_nothing_is_written(self, client: TestClient) -> None:
        from sqlalchemy import event

        from ytcollector.db import get_engine

        web.clear_state_cache()
        engine = get_engine(os.environ["DATABASE_URL"])
        writes: list[str] = []

        def record(conn, cursor, statement, parameters, context, executemany):  # type: ignore[no-untyped-def]
            verb = statement.lstrip().split(None, 1)[0].upper() if statement.strip() else ""
            if verb in {"INSERT", "UPDATE", "DELETE", "CREATE", "ALTER", "DROP", "REPLACE"}:
                writes.append(statement)

        event.listen(engine, "before_cursor_execute", record)
        try:
            assert client.get("/").status_code == 200
            web.clear_state_cache()
            assert client.get("/api/state").status_code == 200
            assert client.get("/export/games.csv").status_code == 200
            assert client.get("/export/google_trends_game_month.csv").status_code == 200
            assert client.get("/export/tri_source_month.csv").status_code == 200
        finally:
            event.remove(engine, "before_cursor_execute", record)

        assert writes == []

    def test_quota_peek_does_not_create_a_ledger_row(self, session: object) -> None:
        from sqlalchemy import func, select

        from ytcollector.models import QuotaLedger
        from ytcollector.quota import QuotaLimits, QuotaTracker

        tracker = QuotaTracker(session, QuotaLimits(100, 10_000, 0.05))  # type: ignore[arg-type]
        snap = tracker.peek()
        assert snap["search_calls"] == 0
        assert snap["search_remaining"] == 95
        assert session.scalar(select(func.count()).select_from(QuotaLedger)) == 0  # type: ignore[attr-defined]


class TestQuotaReset:
    def test_the_reset_is_the_next_pacific_midnight(self) -> None:
        moment = datetime(2026, 1, 15, 9, 0, tzinfo=UTC)  # 01:00 Pacific
        reset = web.next_quota_reset(moment)
        local = reset.astimezone(PACIFIC)
        assert (local.hour, local.minute) == (0, 0)
        assert local.date().isoformat() == "2026-01-16"

    def test_it_is_always_in_the_future(self) -> None:
        assert web.next_quota_reset() > datetime.now(UTC)


class TestRuntimeDirectories:
    """Regression: the installed package must still find config/ and data/.

    In the container the package lives in site-packages while `config/` and
    `data/external/` are copied to the working directory. Resolving them against
    the package pointed at site-packages and crashed every command at runtime.
    """

    def test_the_config_directory_is_found_from_the_working_directory(
        self, tmp_path: object, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import importlib

        root = tmp_path  # type: ignore[assignment]
        (root / "config" / "studies").mkdir(parents=True)  # type: ignore[operator]
        (root / "config" / "settings.yml").write_text("quota: {}\n")  # type: ignore[operator]
        (root / "data" / "external").mkdir(parents=True)  # type: ignore[operator]
        monkeypatch.chdir(root)  # type: ignore[arg-type]

        import ytcollector.config as config_module

        reloaded = importlib.reload(config_module)
        try:
            assert reloaded.CONFIG_DIR == root / "config"  # type: ignore[operator]
            assert reloaded.DATA_DIR == root / "data" / "external"  # type: ignore[operator]
        finally:
            monkeypatch.undo()
            importlib.reload(config_module)

    def test_an_explicit_override_wins(
        self, tmp_path: object, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import importlib

        monkeypatch.setenv("YTC_CONFIG_DIR", str(tmp_path))
        import ytcollector.config as config_module

        reloaded = importlib.reload(config_module)
        try:
            assert reloaded.CONFIG_DIR == tmp_path
        finally:
            monkeypatch.undo()
            importlib.reload(config_module)


class TestExports:
    def test_every_export_downloads_as_csv(self, client: TestClient) -> None:
        for name in (
            "games", "twitch_game_month", "twitch_game_shape", "yt_game_month", "joined",
            "google_trends_game_month", "tri_source_month",
        ):
            response = client.get(f"/export/{name}.csv")
            assert response.status_code == 200, name
            assert response.headers["content-type"].startswith("text/csv")
            assert f"{name}.csv" in response.headers["content-disposition"]

    def test_raw_and_indexed_windows(self, client: TestClient) -> None:
        import csv

        raw = client.get("/export/google_trends_game_month.csv").text.splitlines()
        assert raw[0] == "game_id,year,month,year_month,gt_web,gt_youtube"
        assert raw[1].endswith(",")
        assert any("2026-11" in line for line in raw)
        body = client.get("/export/tri_source_month.csv").text
        rows = list(csv.DictReader(body.splitlines()))
        keys = [(r["game_id"], r["year_month"]) for r in rows]
        assert keys == sorted(set(keys))
        assert max(m for _, m in keys) == "2024-09"
        assert any(r["composite_index"] == "100.0" for r in rows)
        assert any(r["composite_sources"] == "2" for r in rows)
        assert all(bool(r["composite_index"]) == (int(r["composite_sources"]) > 0) for r in rows)
        assert all(r["youtube_index"] == "" for r in rows)

    def test_three_source_export_reuses_dashboard_snapshot(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("YTC_WEB_CACHE_TTL", "300")
        assert client.get("/api/state").status_code == 200
        monkeypatch.setattr(web, "collect_state", lambda *_: pytest.fail("unexpected recomputation"))
        assert client.get("/export/tri_source_month.csv").status_code == 200

    def test_shape_export_has_expected_columns(self, client: TestClient) -> None:
        body = client.get("/export/twitch_game_shape.csv").text
        header = body.splitlines()[0]
        assert header.startswith("game_id,game_name,role,enabled,")
        assert "rise_months" in header
        assert "half_life_months" in header
        assert "half_life_censored" in header

    def test_games_export_has_a_row_per_entry(self, client: TestClient) -> None:
        body = client.get("/export/games.csv").text
        lines = [line for line in body.splitlines() if line.strip()]
        assert len(lines) == 44  # 43 games plus the header
        assert lines[0].startswith("game_id,")

    def test_twitch_export_is_one_row_per_game_month(self, client: TestClient) -> None:
        import csv
        import io as _io

        rows = list(csv.DictReader(_io.StringIO(client.get("/export/twitch_game_month.csv").text)))
        keys = [(r["game_id"], r["year"], r["month"]) for r in rows]
        assert len(keys) == len(set(keys))

    def test_an_unknown_export_is_not_found(self, client: TestClient) -> None:
        assert client.get("/export/secrets.csv").status_code == 404

    def test_the_joined_export_keeps_the_twitch_side_when_youtube_is_empty(
        self, client: TestClient
    ) -> None:
        # Before any collection there is no attention; the join must not come back
        # empty, or the page would offer a file with nothing in it.
        body = client.get("/export/joined.csv").text
        assert len(body.splitlines()) > 100


class TestAssetVersioning:
    """A deploy must not leave an old script driving new markup.

    Without a version in the URL the browser keeps `app.js` for as long as its
    heuristics allow; the page then renders the tab markup with a script that
    has no tab code, and every panel shows at once.
    """

    def test_the_asset_urls_carry_a_version(self, client: TestClient) -> None:
        import re

        body = client.get("/").text
        assert re.search(r'/static/app\.css\?v=[0-9a-f]{10}"', body)
        assert re.search(r'/static/app\.js\?v=[0-9a-f]{10}"', body)

    def test_the_version_follows_the_file_contents(self, tmp_path: object) -> None:
        from ytcollector.web import app as web

        first = web.asset_version()
        script = web.HERE / "static" / "app.js"
        original = script.read_bytes()
        try:
            script.write_bytes(original + b"\n/* changed */\n")
            web.asset_version.cache_clear()
            assert web.asset_version() != first
        finally:
            script.write_bytes(original)
            web.asset_version.cache_clear()
        assert web.asset_version() == first

    def test_the_versioned_url_still_serves_the_file(self, client: TestClient) -> None:
        from ytcollector.web import app as web

        response = client.get(f"/static/app.js?v={web.asset_version()}")
        assert response.status_code == 200
        assert "Collecteur Procom" in response.text


class TestCoverageAndLiveness:
    def test_videos_with_comments_counts_only_complete_histories(
        self, client: TestClient
    ) -> None:
        from ytcollector.models import GameVideo, VideoCommentState, VideoSnapshot

        engine = create_engine(os.environ["DATABASE_URL"], future=True)
        now = datetime.now(UTC)
        with sessionmaker(bind=engine, future=True)() as session:
            for vid, complete, truncated, disabled in (
                ("c_ok", True, False, False),
                ("c_part", False, False, False),
                ("c_trunc", False, True, False),
                ("c_dis", False, False, True),
            ):
                session.add(GameVideo(
                    study="battle_royale", game_id="fortnite", video_id=vid,
                    period_start="2020-01-01", source="search", title_match=True,
                ))
                session.add(VideoSnapshot(
                    video_id=vid, collected_at=now, channel_id="UC1",
                    published_at=now, view_count=1000, comment_count=100,
                ))
                session.add(VideoCommentState(
                    video_id=vid, complete=complete, truncated=truncated,
                    disabled=disabled, n_stored=50,
                ))
            session.commit()

        web.clear_state_cache()
        state = client.get("/api/state").json()
        assert state["counts"]["videosWithComments"] == 1
        assert state["counts"]["videosPartial"] == 1
        assert state["counts"]["videosTruncated"] == 1
        assert state["counts"]["videosDisabled"] == 1
        assert state["counts"]["eligibleForComments"] == 4

    def test_collector_health_reports_stalled_after_36h(self, client: TestClient) -> None:
        from datetime import timedelta

        from ytcollector.models import QuotaLedger, Task

        engine = create_engine(os.environ["DATABASE_URL"], future=True)
        with sessionmaker(bind=engine, future=True)() as session:
            session.add(Task(
                study="battle_royale", kind="search", task_key="fortnite:2020-01-01",
                payload={}, priority=0, status="done",
            ))
            session.add(QuotaLedger(
                quota_date="2026-11-22", search_calls=95, units=9000,
                updated_at=datetime.now(UTC) - timedelta(hours=72),
            ))
            session.commit()

        web.clear_state_cache()
        resp = client.get("/healthz/collector")
        assert resp.status_code == 503
        assert resp.json()["stalled"] is True
        state = client.get("/api/state").json()
        assert "à l'arrêt" in state["stateLabel"]

    def test_collector_health_is_ok_when_not_started(self, client: TestClient) -> None:
        web.clear_state_cache()
        resp = client.get("/healthz/collector")
        assert resp.status_code == 200
        assert resp.json()["stalled"] is False

    def test_dockerfile_skips_migrations_for_web_role(self) -> None:
        from pathlib import Path

        text = Path("Dockerfile").read_text(encoding="utf-8")
        assert 'if [ \\"${YTC_ROLE:-daily}\\" = \\"serve\\" ]; then exec ytc serve;' in text

    def test_comments_count_stays_accurate_after_compaction(self, client: TestClient) -> None:
        from ytcollector.models import Comment, GameVideo, VideoCommentState, VideoSnapshot
        from ytcollector.stages import comments as comments_stage

        engine = create_engine(os.environ["DATABASE_URL"], future=True)
        now = datetime.now(UTC)
        with sessionmaker(bind=engine, future=True)() as session:
            session.add(GameVideo(
                study="battle_royale", game_id="fortnite", video_id="vc1",
                period_start="2020-01-01", source="search", title_match=True,
            ))
            session.add(VideoSnapshot(
                video_id="vc1", collected_at=now, channel_id="UC1",
                published_at=now, view_count=9_000, comment_count=50,
            ))
            session.add(VideoCommentState(
                video_id="vc1", complete=True, truncated=False, disabled=False, n_stored=3,
            ))
            for idx in range(3):
                session.add(Comment(
                    video_id="vc1", comment_id_hash=f"hh-{idx}", comment_published_at=now
                ))
            session.commit()
            comments_stage.compact_completed_videos(session)

        web.clear_state_cache()
        state = client.get("/api/state").json()
        assert state["counts"]["comments"] == 3
        assert state["counts"]["sampleForComments"] == 1
        assert state["counts"]["sampleComplete"] == 1
        # vc1 has 9000 views, fixture v1 has 1000 views -> 9000 / 10000 = 0.9.
        assert state["counts"]["viewCoverage"] == pytest.approx(0.9)

    def test_quota_warning_is_exposed_when_exhausted_early(self, client: TestClient) -> None:
        from ytcollector.models import QuotaLedger
        from ytcollector.quota import pacific_date

        engine = create_engine(os.environ["DATABASE_URL"], future=True)
        with sessionmaker(bind=engine, future=True)() as session:
            session.add(QuotaLedger(
                quota_date=pacific_date(), search_calls=10, units=6_655,
                units_exhausted=True, units_at_exhaustion=6_655,
            ))
            session.commit()

        web.clear_state_cache()
        state = client.get("/api/state").json()
        assert state["quota"]["warnings"]
        assert "6655" in state["quota"]["warnings"][0]

    def test_optional_basic_auth(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import base64

        monkeypatch.setenv("YTC_WEB_USER", "team")
        monkeypatch.setenv("YTC_WEB_PASSWORD", "s3cr3t")
        web.clear_state_cache()

        assert client.get("/healthz").status_code == 200
        assert client.get("/healthz/collector").status_code == 200
        assert client.get("/").status_code == 401
        assert client.get("/export/games.csv").status_code == 401

        token = base64.b64encode(b"team:s3cr3t").decode("ascii")
        headers = {"Authorization": f"Basic {token}"}
        assert client.get("/", headers=headers).status_code == 200
        assert client.get("/export/games.csv", headers=headers).status_code == 200

    def test_state_exposes_shape_reliability_cohort_and_status(self, client: TestClient) -> None:
        web.clear_state_cache()
        state = client.get("/api/state").json()
        assert state["collector"]["status"] == "idle"
        assert state["twitchWindow"]["first"] is not None
        assert state["twitchWindow"]["last"] is not None
        assert state["shape"]
        assert "halfLifeMonths" in state["shape"][0]
        assert "riseCensored" in state["shape"][0]
        assert "fortnite" in state["reliability"]
        assert state["reliability"]["fortnite"]["status"] == "provisoire"
        assert state["cohort"]["cohort"] == "calibration"
        assert state["cohort"]["configured"] is True
        assert state["cohort"]["total"] == 0


class TestDashboard:
    def test_sources_tab_and_downloads_render_server_side(self, client: TestClient) -> None:
        head = client.get("/").text.split('<script id="state"')[0]
        assert 'id="t-sources" aria-controls="p-sources">3 sources</button>' in head
        assert 'id="p-sources" role="tabpanel" aria-labelledby="t-sources"' in head
        assert "Jeux comparés</dt><dd><strong>39</strong>" in head
        assert "Écart médian GT Web / Twitch" in head
        games = client.get("/api/state").json()["triSource"]["games"]
        for key in ("gtWebVsTwitch", "gtYoutubeVsTwitch"):
            count = sum(g["lags"][key] is not None for g in games)
            cell = head.split(f'data-source-median="{key}">')[1].split("</dd>")[0]
            assert f"<small>n = {count}</small>" in cell
        assert 'href="/export/google_trends_game_month.csv"' in head
        assert 'href="/export/tri_source_month.csv"' in head
        assert head.count('href="/export/') == 7

    def test_three_source_median_typographic_minus(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        state = client.get("/api/state").json()
        state["triSource"]["summary"]["medianGtWebVsTwitch"] = -1.5
        monkeypatch.setattr(web, "get_cached_state", lambda study: state)
        assert "<strong>−1,5</strong> mois" in client.get("/").text

    def test_three_source_chart_captions_and_badges(self, client: TestClient) -> None:
        script = client.get("/static/app.js").text
        for caption in ("← après Twitch", "0 = pic Twitch", "avant Twitch →"):
            assert caption in script
        for status in ("YouTube fiable", "YouTube provisoire", "YouTube indisponible"):
            assert status in script
        assert "Pic hors fenêtre (" in script
        assert "GT Web / Twitch" in script and "GT Web → Twitch" not in script

    def test_collection_and_exports_are_readable_without_javascript(
        self, client: TestClient
    ) -> None:
        head = client.get("/").text.split('<script id="state"')[0]
        assert 'href="/export/twitch_game_shape.csv"' in head
        assert "Cohorte de calibration (C1)" in head
        assert head.count('data-quota="search"') == 2
        assert head.count('data-quota="units"') == 2
        assert head.count("data-units-left") == 2
        assert "Minuit, heure du Pacifique" in head

    def test_calendar_spacing_and_gaps(self) -> None:
        node = shutil.which("node")
        if node is None:
            pytest.skip("Node.js is unavailable")
        script = """
            const assert = require("node:assert/strict");
            const time = require(process.argv[1]);
            assert.equal(time, globalThis.YtcTime);
            const points = [["2020-01", 10], ["2020-07", 50]];
            const scale = time.buildMonthlyScale("2019-12", "2020-08", 12, 400);
            assert.equal(scale.months.length, 9);
            assert.equal(scale.step, 50);
            assert.equal(scale.x("2020-07") - scale.x("2020-01"), 6 * scale.step);
            assert.deepEqual(time.splitSegments(points), [[points[0]], [points[1]]]);
            const turn = [["2019-12", 0], ["2020-01", 1]];
            assert.deepEqual(time.splitSegments(turn), [turn]);
            assert.equal(time.buildMonthlyScale("2020-01", "2020-01", 10, 60).x("2020-01"), 40);
        """
        subprocess.run([node, "-e", script, str(web.HERE / "static" / "app.js")], check=True)
