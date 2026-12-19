"""Tests for F3 server-side reliability and F4 cycle shape metrics."""

from __future__ import annotations

import pandas as pd

from ytcollector import tables
from ytcollector.models import Game
from ytcollector.textnorm import grouping_key
from ytcollector.web.app import build_reliability


def _seed_game(session: object, game_id: str, twitch_name: str, *, enabled: bool = True) -> None:
    session.add(  # type: ignore[attr-defined]
        Game(
            study="s",
            game_id=game_id,
            game_name=twitch_name,
            twitch_names=[twitch_name],
            yt_query=f'"{twitch_name}"',
            match_terms=[twitch_name],
            role="leader",
            enabled=enabled,
            hours_watched_total=1000,
        )
    )
    session.commit()  # type: ignore[attr-defined]


def _twitch_df(rows: list[tuple[str, str, int, int]]) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {"game": name, "key": grouping_key(name), "month": month, "hours_watched": hours, "rank": rank}
            for name, month, hours, rank in rows
        ]
    )


class TestCycleShapeF4:
    def test_rebound_prevents_premature_half_life(self, session: object) -> None:
        _seed_game(session, "rebound", "Rebound")
        # Dataset spans 2020-01..2020-12; floor_200 is small (10).
        rows = [
            ("Floor", f"2020-{m:02d}", 10, 200) for m in range(1, 13)
        ] + [
            ("Rebound", "2020-02", 500, 10),
            ("Rebound", "2020-03", 1000, 1),   # peak
            ("Rebound", "2020-08", 400, 20),   # month +5: dip to 40%
            ("Rebound", "2020-11", 600, 15),   # month +8: rebound to 60%!
            ("Rebound", "2020-12", 200, 30),   # month +9: durably < 50%
        ]
        shape = tables.twitch_game_shape(session, "s", _twitch_df(rows))  # type: ignore[arg-type]
        rec = shape.loc[shape["game_id"] == "rebound"].iloc[0]
        assert rec["peak_month"] == "2020-03"
        assert rec["rise_months"] == 1
        assert bool(rec["rise_censored"]) is False
        assert rec["half_life_months"] == 9
        assert bool(rec["half_life_censored"]) is False

    def test_still_above_half_at_dataset_end_is_censored(self, session: object) -> None:
        _seed_game(session, "steady", "Steady")
        rows = [
            ("Steady", "2020-01", 600, 1),
            ("Steady", "2020-02", 1000, 1),
            ("Steady", "2020-03", 700, 1),
            ("Steady", "2020-04", 700, 1),
        ]
        shape = tables.twitch_game_shape(session, "s", _twitch_df(rows))  # type: ignore[arg-type]
        rec = shape.loc[shape["game_id"] == "steady"].iloc[0]
        assert bool(rec["rise_censored"]) is True  # present in dataset first month 2020-01
        assert bool(rec["half_life_censored"]) is True
        assert rec["half_life_months"] == 2  # lower bound: 2020-02 -> 2020-04

    def test_absent_month_respects_rank_200_floor(self, session: object) -> None:
        _seed_game(session, "low_floor", "LowFloor")
        _seed_game(session, "high_floor", "HighFloor")
        # Both peak at 1000 in 2020-02, both absent in 2020-03 and 2020-04.
        # Floor is 600 (>= 500 = 50% of peak) in 2020-04 -> indeterminate -> censored!
        rows = [
            ("Other", "2020-01", 100, 200),
            ("Other", "2020-02", 100, 200),
            ("Other", "2020-03", 300, 200),
            ("Other", "2020-04", 600, 200),
            ("LowFloor", "2020-02", 1000, 1),
        ]
        shape_indet = tables.twitch_game_shape(session, "s", _twitch_df(rows))  # type: ignore[arg-type]
        rec_indet = shape_indet.loc[shape_indet["game_id"] == "low_floor"].iloc[0]
        assert bool(rec_indet["half_life_censored"]) is True

        # Now make floor 300 (< 500) in both 2020-03 and 2020-04 -> durable half-life = 1.
        rows_low = [
            ("Other", "2020-01", 100, 200),
            ("Other", "2020-02", 100, 200),
            ("Other", "2020-03", 300, 200),
            ("Other", "2020-04", 300, 200),
            ("HighFloor", "2020-02", 1000, 1),
        ]
        shape_def = tables.twitch_game_shape(session, "s", _twitch_df(rows_low))  # type: ignore[arg-type]
        rec_def = shape_def.loc[shape_def["game_id"] == "high_floor"].iloc[0]
        assert bool(rec_def["half_life_censored"]) is False
        assert rec_def["half_life_months"] == 1


class TestReliabilityF3:
    def test_low_share_a_is_provisional_with_limiting_reason(self) -> None:
        series = [
            {"game_id": "pubg", "points": [["2020-01", 100], ["2020-06", 1000]]},
        ]
        attention = [
            {"game_id": "pubg", "year": 2020, "month": 3, "raw": 500.0, "index": 100.0, "share_a": 0.19},
        ]
        rel = build_reliability(
            series=series,
            attention=attention,
            coverage_by_game={"pubg": {"viewCoverage": 0.8}},
            slices_by_game={"pubg": 10},
            slices_done_by_game={"pubg": 10},
            dataset_last_month="2020-12",
            thresholds={"min_share_a_at_peak": 0.5, "min_view_coverage": 0.5, "min_slices_done_ratio": 0.9},
        )["pubg"]
        assert rel["status"] == "provisoire"
        assert rel["limitingReason"] == "19 % de méthode A au pic"
        assert rel["leadMonths"] == 3

    def test_youtube_peak_after_twitch_end_is_ignored(self) -> None:
        series = [
            {"game_id": "apex", "points": [["2020-01", 100], ["2020-06", 500]]},
        ]
        attention = [
            {"game_id": "apex", "year": 2020, "month": 4, "raw": 200.0, "index": 20.0, "share_a": 0.7},
            {"game_id": "apex", "year": 2021, "month": 5, "raw": 1000.0, "index": 100.0, "share_a": 0.9},
        ]
        rel = build_reliability(
            series=series,
            attention=attention,
            coverage_by_game={"apex": {"viewCoverage": 0.75}},
            slices_by_game={"apex": 10},
            slices_done_by_game={"apex": 10},
            dataset_last_month="2020-12",
            thresholds={"min_share_a_at_peak": 0.5, "min_view_coverage": 0.5, "min_slices_done_ratio": 0.9},
        )["apex"]
        assert rel["status"] == "fiable"
        assert rel["limitingReason"] is None
        assert rel["youtubePeak"] == "2020-04"
        assert rel["leadMonths"] == 2
