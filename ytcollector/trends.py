"""Comparable monthly peaks for Google Trends, Twitch and YouTube."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from pathlib import Path
from statistics import median
from typing import Any

import pandas as pd

from ytcollector import config as config_module
from ytcollector.attention import months_between
from ytcollector.models import Game
from ytcollector.planning import shift_month

GT_COLUMNS = ["game_id", "year", "month", "year_month", "gt_web", "gt_youtube"]
EXPORT_COLUMNS = [
    "game_id", "year", "month", "year_month", "gt_web_raw", "gt_youtube_raw",
    "gt_web_index", "gt_youtube_index", "twitch_hours", "twitch_index",
    "youtube_raw", "youtube_index", "composite_index", "composite_sources",
]
SOURCES = {"gtWeb": "gt_web", "gtYoutube": "gt_youtube", "twitch": "twitch", "youtube": "youtube"}
CORE = ("gtWeb", "twitch", "youtube")
Monthly = dict[str, float]
Row = dict[str, Any]


def load_google_trends(path: Path | None = None) -> pd.DataFrame:
    """Read the canonical table, preserving unobserved months as missing values."""
    path = path or config_module.GOOGLE_TRENDS_CSV
    if not path.is_file():
        return pd.DataFrame(columns=GT_COLUMNS)
    return pd.read_csv(
        path, usecols=GT_COLUMNS,
        dtype={"year": int, "month": int, "gt_web": float, "gt_youtube": float},
    )[GT_COLUMNS]


def _observations(
    trends: pd.DataFrame, series: list[Row], attention: list[Row]
) -> dict[str, dict[str, Monthly]]:
    def empty_sources() -> dict[str, Monthly]:
        return {k: {} for k in (*SOURCES, "youtubeIndex", "shareA")}

    values: dict[str, dict[str, Monthly]] = defaultdict(empty_sources)
    # Filter nulls in bulk, keeping even games with no usable search observations.
    if not trends.empty:
        for game_id in trends["game_id"].unique():
            values[game_id] = empty_sources()
        for key in ("gtWeb", "gtYoutube"):
            column = SOURCES[key]
            observed = trends.loc[trends[column].notna(), ["game_id", "year_month", column]]
            for game_id, month, score in observed.itertuples(index=False, name=None):
                values[game_id][key][month] = float(score)
    for item in series:
        points = values[item["game_id"]]["twitch"]
        points.update((m, v) for m, v in item["points"] if pd.notna(v))
    for record in attention:
        points = values[record["game_id"]]
        month = f"{record['year']}-{record['month']:02d}"
        for key, field in (("youtube", "raw"), ("youtubeIndex", "index"), ("shareA", "share_a")):
            if pd.notna(record.get(field)):
                points[key][month] = float(record[field])
    return values


def _peak(points: Monthly) -> str | None:
    maximum = max(points.values(), default=0)
    if maximum <= 0:
        return None
    return min(m for m, value in points.items() if value == maximum)


def _index(points: Monthly) -> tuple[Monthly, str | None]:
    peak = _peak(points)
    return {m: 100.0 * (v / points[peak]) if peak else 0.0 for m, v in points.items()}, peak


def _youtube_reliability(
    peak: str | None, shares: Monthly, info: Row, thresholds: dict[str, float]
) -> Row:
    """Use collection coverage from F3, but evaluate method A at this window's peak."""
    coverage = info.get("viewCoverage")
    slices = info.get("slicesDoneRatio")
    result = {
        "viewCoverage": coverage, "slicesDoneRatio": slices, "shareAAtPeak": None,
        "status": "indisponible", "limitingReason": "aucune donnée YouTube dans la fenêtre",
    }
    if not peak:
        return result
    share = shares.get(peak, 0.0)
    checks = (
        (share, thresholds.get("min_share_a_at_peak", 0.5), "{:.0%} de méthode A au pic"),
        (coverage or 0, thresholds.get("min_view_coverage", 0.5), "{:.0%} des vues couvertes"),
        (slices or 0, thresholds.get("min_slices_done_ratio", 0.9), "collecte à {:.0%}"),
    )
    failures = [
        (value / minimum, message.format(value).replace("%", " %"))
        for value, minimum, message in checks if value < minimum and minimum > 0
    ]
    result.update(
        shareAAtPeak=round(share, 4),
        status="provisoire" if failures else "fiable",
        limitingReason=min(failures, key=lambda pair: pair[0])[1] if failures else None,
    )
    return result


def _comparison(peaks: dict[str, str | None]) -> Row:
    def lag(a: str, b: str) -> int | None:
        first, second = peaks[a], peaks[b]
        return months_between(first, second) if first and second else None

    core = {SOURCES[key]: peaks[key] for key in CORE if peaks[key]}
    earliest = min(core.values()) if len(core) >= 2 else None
    latest = max(core.values()) if len(core) >= 2 else None
    winners = [key for key, month in core.items() if month == earliest]
    return {
        "lags": {
            "gtWebVsTwitch": lag("gtWeb", "twitch"),
            "gtYoutubeVsTwitch": lag("gtYoutube", "twitch"),
            "youtubeVsTwitch": lag("youtube", "twitch"),
            "gtWebVsYoutube": lag("gtWeb", "youtube"),
            "gtYoutubeVsYoutube": lag("gtYoutube", "youtube"),
        },
        "peakSpreadMonths": months_between(earliest, latest) if earliest and latest else None,
        "firstPeaker": "simultaneous" if len(winners) > 1 else next(iter(winners), None),
    }


def _summary(games: list[Row]) -> Row:
    counts = {}

    def middle(key: str) -> float | None:
        values = [g["lags"][key] for g in games if g["lags"][key] is not None]
        counts[key] = len(values)
        return round(float(median(values)), 1) if values else None

    return {
        "totalGames": len(games),
        "withAllThree": sum(g["hasAllThree"] for g in games),
        "withGtAndTwitch": sum(
            {"gt_web", "twitch"}.issubset(g["sourcesAvailable"]) for g in games
        ),
        "medianGtWebVsTwitch": middle("gtWebVsTwitch"),
        "medianGtYoutubeVsTwitch": middle("gtYoutubeVsTwitch"),
        "medianYoutubeVsTwitch": middle("youtubeVsTwitch"),
        "medianGtYoutubeVsYoutube": middle("gtYoutubeVsYoutube"),
        "lagCounts": counts,
        "firstPeakerComparableCount": sum(g["firstPeaker"] is not None for g in games),
        "firstPeakerCounts": {
            key: sum(g["firstPeaker"] == key for g in games)
            for key in ("gt_web", "twitch", "youtube", "simultaneous")
        },
    }


def build_tri_source(
    roster: Iterable[Game | Row],
    series: list[Row],
    attention: list[Row],
    reliability: dict[str, Row],
    trends: pd.DataFrame,
    twitch_window: dict[str, str | None],
    months_before_first: int = 12,
    reliability_thresholds: dict[str, float] | None = None,
) -> Row:
    """Index observations only within each game's comparable calendar window.

    gtWebCensored and gtYoutubeCensored alias the respective peakOutsideWindow
    flags. A strictly higher global peak rules out timing comparisons, but the
    local maximum remains visible for inspecting the series.
    """
    raw = _observations(trends, series, attention)
    first, end = twitch_window["first"], twitch_window["last"]
    games = []
    for item in roster:
        game = item if isinstance(item, dict) else {
            field: getattr(item, field, None)
            for field in ("game_id", "game_name", "enabled", "role", "hours_watched_total", "valid_from")
        }
        game_id = game["game_id"]
        if not game.get("enabled", True) or game_id not in raw:
            continue
        points = raw[game_id]
        start = game.get("valid_from")
        if not start and points["twitch"]:
            start = shift_month(min(points["twitch"]), -months_before_first)
        start = max(first, start or first) if first else None
        valid = bool(start and end and start <= end)
        inside = {
            key: {m: v for m, v in observations.items() if valid and start <= m <= end}
            for key, observations in points.items() if key != "shareA"
        }
        # An index is a fallback for the whole window, never for individual gaps.
        if not inside["youtube"]:
            inside["youtube"] = inside["youtubeIndex"]

        indexed: dict[str, Monthly] = {}
        peaks: dict[str, str | None] = {}
        outside = {}
        for key in SOURCES:
            indexed[key], peaks[key] = _index(inside[key])
            if key in ("gtWeb", "gtYoutube"):
                peaks[key + "Global"] = _peak(points[key]) if valid else None
                outside[key] = valid and max(points[key].values(), default=0) > max(
                    inside[key].values(), default=0
                )

        # Keep the same voters throughout. GT YouTube is an alternative Trends measure.
        voters = [indexed[key] for key in CORE if peaks[key]]
        common = set.intersection(*(set(source) for source in voters)) if voters else set()
        means = {m: sum(source[m] for source in voters) / len(voters) for m in common}
        indexed["composite"], peaks["composite"] = _index(means)
        comparable = {k: None if outside.get(k) else peaks[k] for k in SOURCES}
        games.append({
            "game_id": game_id,
            "name": game["game_name"],
            "role": game.get("role"),
            "hours": game.get("hours_watched_total") or 0,
            "window": {"start": start, "end": end} if valid else {"start": None, "end": None},
            "validFrom": game.get("valid_from"),
            "sourcesAvailable": [name for key, name in SOURCES.items() if peaks[key]],
            "hasAllThree": len(voters) == len(CORE),
            "peaks": peaks,
            "peakOutsideWindow": outside,
            "gtWebCensored": outside["gtWeb"],
            "gtYoutubeCensored": outside["gtYoutube"],
            **_comparison(comparable),
            "youtubeReliability": _youtube_reliability(
                peaks["youtube"], points["shareA"], reliability.get(game_id, {}),
                reliability_thresholds or {},
            ),
            "series": {
                k: [[m, round(v, 2)] for m, v in sorted(values.items())]
                for k, values in indexed.items()
            },
        })
    return {"games": games, "summary": _summary(games), "monthsBeforeFirst": months_before_first}


def tri_source_export_frame(
    tri_source: Row, trends: pd.DataFrame, series: list[Row], attention: list[Row]
) -> pd.DataFrame:
    """Join the raw inputs to the exact sparse indices displayed on the dashboard."""
    raw = _observations(trends, series, attention)
    rows = []
    for game in sorted(tri_source["games"], key=lambda g: g["game_id"]):
        game_id = game["game_id"]
        values = raw[game_id]
        indices = {k: dict(points) for k, points in game["series"].items()}
        contributors = sum(game["peaks"][key] is not None for key in CORE)
        for m in sorted(set().union(*(indices[key] for key in SOURCES))):
            rows.append((
                game_id, int(m[:4]), int(m[5:]), m,
                values["gtWeb"].get(m), values["gtYoutube"].get(m),
                indices["gtWeb"].get(m), indices["gtYoutube"].get(m),
                values["twitch"].get(m), indices["twitch"].get(m),
                values["youtube"].get(m), indices["youtube"].get(m),
                indices["composite"].get(m), contributors if m in indices["composite"] else 0,
            ))
    return pd.DataFrame(rows, columns=EXPORT_COLUMNS)
