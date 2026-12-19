"""Sparse observations, peak dates and export parity for the three-source view."""

from pathlib import Path

import pandas as pd
import pytest

from ytcollector import config
from ytcollector.trends import build_tri_source, load_google_trends, tri_source_export_frame

WINDOW = {"first": "2018-01", "last": "2024-09"}
WARZONE = {"game_id": "warzone", "game_name": "Warzone", "valid_from": "2020-03"}
SERIES = [{"game_id": "warzone", "points": [
    ["2020-05", 80], ["2020-02", 1000], ["2020-03", 40],
]}]
ATTENTION = [
    {"game_id": "warzone", "year": 2020, "month": 4, "raw": 60, "index": 2},
    {"game_id": "warzone", "year": 2020, "month": 5, "raw": None, "index": 30},
]
TRENDS = pd.DataFrame([
    ("warzone", "2025-08", 100, 0),
    ("warzone", "2020-02", 70, 10),
    ("warzone", "2020-05", 40, 0),
    ("warzone", "2020-04", 20, None),
    ("warzone", "2020-03", 40, 5),
    ("warzone", "2020-06", None, 50),
], columns=["game_id", "year_month", "gt_web", "gt_youtube"])


def test_google_trends_missing_and_nullable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "gt.csv"
    monkeypatch.setattr(config, "GOOGLE_TRENDS_CSV", path)
    empty = load_google_trends()
    assert empty.empty
    assert list(empty) == ["game_id", "year", "month", "year_month", "gt_web", "gt_youtube"]
    path.write_text(
        "game_id,year,month,year_month,gt_web,gt_youtube\n"
        "a,2007,12,2007-12,0,\na,2008,1,2008-01,,10\n",
        encoding="utf-8",
    )
    frame = load_google_trends()
    assert frame.year.dtype.kind == frame.month.dtype.kind == "i"
    assert frame.gt_web[0] == 0 and pd.isna(frame.gt_youtube[0])
    assert pd.isna(frame.gt_web[1]) and frame.gt_youtube[1] == 10


def test_window_peaks_gaps_and_signed_lags() -> None:
    info = {"status": "fiable", "viewCoverage": 1, "slicesDoneRatio": 1, "slicesDone": 3}
    result = build_tri_source([WARZONE], SERIES, ATTENTION, {"warzone": info}, TRENDS, WINDOW)
    game, = result["games"]
    assert game["window"] == {"start": "2020-03", "end": "2024-09"}
    assert game["hasAllThree"]
    assert "rawSeries" not in game
    assert game["series"]["twitch"] == [["2020-03", 50], ["2020-05", 100]]
    assert game["series"]["youtube"] == [["2020-04", 100]]
    assert game["peaks"] == {
        "gtWeb": "2020-03", "gtWebGlobal": "2025-08",
        "gtYoutube": "2020-06", "gtYoutubeGlobal": "2020-06",
        "youtube": "2020-04", "twitch": "2020-05", "composite": None,
    }
    assert game["peakOutsideWindow"] == {"gtWeb": True, "gtYoutube": False}
    assert game["lags"] == {
        "gtWebVsTwitch": None, "gtYoutubeVsTwitch": -1, "youtubeVsTwitch": 1,
        "gtWebVsYoutube": None, "gtYoutubeVsYoutube": -2,
    }
    assert game["firstPeaker"] == "youtube" and game["peakSpreadMonths"] == 1
    assert game["youtubeReliability"]["limitingReason"] == "0 % de méthode A au pic"
    assert "slicesDone" not in game["youtubeReliability"]
    assert game["series"]["composite"] == []


def test_summary_ties_and_lookback() -> None:
    roster = [WARZONE, {"game_id": "b", "game_name": "B"},
              {"game_id": "off", "game_name": "Mode", "enabled": False, "role": "mode"},
              {"game_id": "absent", "game_name": "Absent"}]
    series = SERIES + [{"game_id": "b", "points": [["2020-01", 1]]},
                       {"game_id": "off", "points": [["2020-01", 1]]}]
    attention = ATTENTION + [{"game_id": "b", "year": 2020, "month": 1, "raw": 5}]
    trends = pd.concat([TRENDS, pd.DataFrame([
        {"game_id": "b", "year_month": "2020-02", "gt_web": 10},
        {"game_id": "b", "year_month": "2018-12", "gt_web": 100},
    ])])
    result = build_tri_source(roster, series, attention, {}, trends, WINDOW)
    game = result["games"][1]
    assert game["window"]["start"] == "2019-01"
    assert game["firstPeaker"] == "simultaneous"
    assert game["lags"]["youtubeVsTwitch"] == 0
    assert result["summary"] == {
        "totalGames": 2, "withAllThree": 2, "withGtAndTwitch": 2,
        "medianGtWebVsTwitch": None, "medianGtYoutubeVsTwitch": -1,
        "medianYoutubeVsTwitch": 0.5, "medianGtYoutubeVsYoutube": -2,
        "lagCounts": {"gtWebVsTwitch": 0, "gtYoutubeVsTwitch": 1,
                      "youtubeVsTwitch": 2, "gtYoutubeVsYoutube": 1},
        "firstPeakerComparableCount": 2,
        "firstPeakerCounts": {"gt_web": 0, "twitch": 0, "youtube": 1, "simultaneous": 1},
    }


def test_zero_and_missing_are_distinct() -> None:
    trends = pd.DataFrame([("a", "2018-01", 0, pd.NA)], columns=TRENDS.columns)
    result = build_tri_source([{"game_id": "a", "game_name": "A"}], [], [], {}, trends, WINDOW)
    game, = result["games"]
    assert game["window"]["start"] == WINDOW["first"]
    assert game["sourcesAvailable"] == []
    assert game["series"]["gtWeb"] == [["2018-01", 0]]
    assert game["series"]["composite"] == []
    assert not any(game["peaks"].values())
    assert game["firstPeaker"] is None
    assert result["summary"]["medianGtWebVsTwitch"] is None


def test_export_schema_and_sparse_union() -> None:
    result = build_tri_source([WARZONE], SERIES, ATTENTION, {}, TRENDS, WINDOW)
    frame = tri_source_export_frame(result, TRENDS, SERIES, ATTENTION)
    assert list(frame) == [
        "game_id", "year", "month", "year_month", "gt_web_raw", "gt_youtube_raw",
        "gt_web_index", "gt_youtube_index", "twitch_hours", "twitch_index",
        "youtube_raw", "youtube_index", "composite_index", "composite_sources",
    ]
    assert not frame.duplicated(["game_id", "year_month"]).any()
    assert frame.month.tolist() == [3, 4, 5, 6]
    assert pd.isna(frame.twitch_hours[1]) and pd.isna(frame.twitch_index[1])
    assert frame.youtube_raw[1] == 60 and frame.youtube_index[1] == 100
    assert pd.isna(frame.youtube_raw[2]) and pd.isna(frame.youtube_index[2])
    assert frame.composite_sources.tolist() == [0, 0, 0, 0]
    assert frame.gt_youtube_index[3] == 100 and pd.isna(frame.composite_index[3])


def test_composite_requires_all_positive_core_sources_each_month() -> None:
    trends = pd.DataFrame([
        ("warzone", "2021-01", 100, None),
        ("warzone", "2021-02", 90, 100),
        ("warzone", "2021-03", 0, None),
    ], columns=TRENDS.columns)
    series = [{"game_id": "warzone", "points": [["2021-01", 10], ["2021-03", 100]]}]
    result = build_tri_source([WARZONE], series, [], {}, trends, WINDOW)
    game, = result["games"]
    assert game["peaks"]["composite"] == "2021-01"
    assert game["series"]["composite"] == [["2021-01", 100], ["2021-03", 90.91]]
    frame = tri_source_export_frame(result, trends, series, [])
    assert frame.composite_sources.tolist() == [2, 0, 2]
    assert pd.isna(frame.composite_index[1])
    attention = [{"game_id": "warzone", "year": 2021, "month": 3, "raw": 1}]
    result = build_tri_source([WARZONE], series, attention, {}, trends, WINDOW)
    assert result["games"][0]["series"]["composite"] == [["2021-03", 100]]
    frame = tri_source_export_frame(result, trends, series, attention)
    assert frame.composite_sources.tolist() == [0, 0, 3]


def test_composite_rounds_only_after_peak_selection_and_normalization() -> None:
    trends = pd.DataFrame([
        ("warzone", "2020-03", 3, None), ("warzone", "2020-04", 3, None),
        ("warzone", "2020-05", 1, None),
    ], columns=TRENDS.columns)
    series = [{"game_id": "warzone", "points": [
        ["2020-03", 99999], ["2020-04", 100000], ["2020-05", 33334],
    ]}]
    result = build_tri_source([WARZONE], series, [], {}, trends, WINDOW)
    game, = result["games"]
    # Both months display as 100 but the unrounded April average is higher.
    assert game["peaks"]["composite"] == "2020-04"
    assert game["series"]["composite"] == [
        ["2020-03", 100], ["2020-04", 100], ["2020-05", 33.33],
    ]
    assert tri_source_export_frame(result, trends, series, []).composite_index[2] == 33.33


@pytest.mark.parametrize("outside", [False, True])
def test_censor_only_strictly_higher_global_peak(outside: bool) -> None:
    trends = pd.DataFrame([
        ("warzone", "2020-02", 40 + outside, 50 + outside),
        ("warzone", "2020-03", 40, 50),
    ], columns=TRENDS.columns)
    result = build_tri_source([WARZONE], SERIES, ATTENTION, {}, trends, WINDOW)
    game, = result["games"]
    assert game["gtWebCensored"] is game["gtYoutubeCensored"] is outside
    assert game["peakOutsideWindow"] == {"gtWeb": outside, "gtYoutube": outside}
    for key in ("gtWeb", "gtYoutube"):
        assert game["peaks"][key + "Global"] == "2020-02"
        assert game["peaks"][key] == "2020-03"
        assert game["lags"][key + "VsTwitch"] == (None if outside else 2)
        assert game["lags"][key + "VsYoutube"] == (None if outside else 1)
    assert result["summary"]["medianGtWebVsTwitch"] == (None if outside else 2)
    assert result["summary"]["medianGtYoutubeVsTwitch"] == (None if outside else 2)
    assert result["summary"]["medianGtYoutubeVsYoutube"] == (None if outside else 1)
    assert game["firstPeaker"] == ("youtube" if outside else "gt_web")
    assert game["peakSpreadMonths"] == (1 if outside else 2)


def test_valid_from_is_intersected_with_twitch_window() -> None:
    series = [{"game_id": "warzone", "points": [["2024-09", 100]]}]
    late = dict(WARZONE, valid_from="2024-10")
    result = build_tri_source([late], series, ATTENTION, {}, TRENDS, WINDOW)
    game, = result["games"]
    assert game["window"] == {"start": None, "end": None}
    assert not any(game["series"].values()) and not game["hasAllThree"]
    assert all(v is None for v in (*game["peaks"].values(), *game["lags"].values()))
    assert tri_source_export_frame(result, TRENDS, series, ATTENTION).empty
    early = dict(WARZONE, valid_from="2017-01")
    result = build_tri_source([early], series, ATTENTION, {}, TRENDS, WINDOW)
    assert result["games"][0]["window"]["start"] == WINDOW["first"]


def test_index_only_fallback_is_local_to_window_and_never_exported_as_raw() -> None:
    attention = [
        dict(ATTENTION[0], month=2), dict(ATTENTION[0], raw=None, index=15), ATTENTION[1],
    ]
    result = build_tri_source([WARZONE], SERIES, attention, {}, TRENDS, WINDOW)
    assert result["games"][0]["series"]["youtube"] == [["2020-04", 50], ["2020-05", 100]]
    frame = tri_source_export_frame(result, TRENDS, SERIES, attention)
    assert frame.youtube_raw.isna().all()
    assert frame.youtube_index.dropna().tolist() == [50, 100]


def test_reliability_uses_actual_lookback_peak_and_configured_thresholds() -> None:
    roster = [{"game_id": "warzone", "game_name": "Warzone"}]
    series = [{"game_id": "warzone", "points": [["2020-05", 100]]}]
    attention = [dict(ATTENTION[0], share_a=0.6), dict(ATTENTION[1], raw=10, share_a=1)]
    info = {"warzone": {"status": "fiable", "youtubePeak": "2020-05", "shareAAtPeak": 1,
                        "viewCoverage": 0.8, "slicesDoneRatio": 0.95}}
    for key, threshold, reason in [
        ("min_share_a_at_peak", 0.7, "60 % de méthode A au pic"),
        ("min_view_coverage", 0.9, "80 % des vues couvertes"),
        ("min_slices_done_ratio", 1, "collecte à 95 %"),
        ("min_share_a_at_peak", 0.6, None),
    ]:
        result = build_tri_source(roster, series, attention, info, TRENDS, WINDOW,
                                  reliability_thresholds={key: threshold})
        game, = result["games"]
        assert game["peaks"]["youtube"] == "2020-04"
        assert game["youtubeReliability"] == {
            "status": "provisoire" if reason else "fiable", "limitingReason": reason,
            "shareAAtPeak": 0.6, "viewCoverage": 0.8, "slicesDoneRatio": 0.95,
        }


def test_single_positive_source_has_no_winner_and_zero_youtube_is_unavailable() -> None:
    trends = pd.DataFrame([("warzone", "2020-03", 0, 0)], columns=TRENDS.columns)
    attention = [dict(ATTENTION[0], raw=0)]
    info = {"warzone": {"viewCoverage": 0.8, "slicesDoneRatio": 1}}
    result = build_tri_source([WARZONE], SERIES, attention, info, trends, WINDOW)
    game, = result["games"]
    assert game["sourcesAvailable"] == ["twitch"]
    assert not game["hasAllThree"] and result["summary"]["withAllThree"] == 0
    assert game["firstPeaker"] is game["peakSpreadMonths"] is None
    assert result["summary"]["firstPeakerComparableCount"] == 0
    assert game["youtubeReliability"] == {
        "status": "indisponible", "limitingReason": "aucune donnée YouTube dans la fenêtre",
        "shareAAtPeak": None, "viewCoverage": 0.8, "slicesDoneRatio": 1,
    }
