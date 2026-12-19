"""Releases per genre, per month and per year — SPEC_GENRES section 8.

Supply is counted twice, because the two answers say different things:

* ``n_releases_weighted`` sums the membership shares, so a game that is a third
  of one genre and two thirds of another counts as a third and two thirds;
* ``n_releases_dominant`` counts whole games under their heaviest genre, which
  is what a reader expects from "how many games came out".

A game whose release date cannot be read is counted apart and never imputed: a
missing date is not a date in the middle of the dataset. A game whose date can
be read but lies after the ``as_of`` cutoff is counted apart too, separately:
it has been announced, it has not come out.
"""

from __future__ import annotations

import datetime
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ytcollector.genres.load import display

log = logging.getLogger(__name__)

SUPPLY_MONTH_FILE = "genre_supply_month.parquet"
SUPPLY_YEAR_FILE = "genre_supply_year.parquet"
# Steam dates arrive in several shapes: "2019-06-04", "Jun 4, 2019", "2019".
# Every pattern is anchored at both ends: a date followed by anything else
# ("2025-10x", "2020-01-01 extra") is not a date this module knows how to read.
_ISO = re.compile(r"^(\d{4})-(\d{2})(?:-(\d{2}))?$")
_YEAR_ONLY = re.compile(r"^(\d{4})$")
_TEXTUAL = re.compile(r"^([A-Za-z]{3,9})\s+(\d{1,2}),?\s+(\d{4})$")
_MONTH_YEAR = re.compile(r"^([A-Za-z]{3,9})\s+(\d{4})$")
# The export carries a date for every game, so "missing" is written as a
# sentinel: 9999 on 46,892 rows of the November 2026 export (22% of the
# catalogue, games with no announced date), and the Unix epoch on a handful.
# Treating either as a release would invent a supply spike out of nothing.
MIN_YEAR = 1971
MAX_YEAR = 2100
MONTHS = {
    m: i + 1
    for i, m in enumerate(
        ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
    )
}


def parse_release(value: Any) -> tuple[int, int] | None:
    """``(year, month)`` from a Steam release date, or None when unreadable.

    A year with no month is not usable for a monthly series, so it is reported
    as unreadable rather than placed in January. So is a year outside
    ``MIN_YEAR..MAX_YEAR``, which is how the export spells "no date", and so is
    a day the calendar does not hold ("2099-02-31", "Feb 30, 2020").
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text or text.lower() in {"nan", "none", "nat", "tbа", "tba", "coming soon"}:
        return None

    match = _ISO.match(text)
    if match:
        day = int(match.group(3)) if match.group(3) is not None else None
        return _checked(int(match.group(1)), int(match.group(2)), day)
    match = _TEXTUAL.match(text)
    if match:
        month = MONTHS.get(match.group(1)[:3].lower(), 0)
        return _checked(int(match.group(3)), month, int(match.group(2)))
    match = _MONTH_YEAR.match(text)
    if match:
        month = MONTHS.get(match.group(1)[:3].lower(), 0)
        return _checked(int(match.group(2)), month)
    return None


def _checked(year: int, month: int, day: int | None = None) -> tuple[int, int] | None:
    """``(year, month)`` when the date exists and is in range, else None.

    A date given without a day is checked on its first: the month is what is
    kept, and every month has a first.
    """
    if not MIN_YEAR <= year <= MAX_YEAR:
        return None
    try:
        datetime.date(year, month, 1 if day is None else day)
    except ValueError:
        return None
    return year, month


@dataclass
class Supply:
    """The two tables, plus what could not be dated or has not come out yet."""

    by_month: Any
    by_year: Any
    games_dated: int
    games_undated: int
    undated_weight: float
    # Readable dates after the ``as_of`` cutoff: announced, not released. They
    # are neither in the tables nor in ``games_undated``.
    games_future: int = 0


def genre_supply(model: Any, *, as_of: tuple[int, int] | None = None) -> Supply:
    """Spread each game's release over the genres it belongs to.

    ``as_of`` is the last ``(year, month)`` that counts as history. A game whose
    readable date falls after it is an announcement, not a release: it is left
    out of both tables and counted in ``games_future``, apart from the games
    whose date cannot be read at all. Without ``as_of`` every readable date is
    kept, announced ones included.
    """
    import numpy as np
    import pandas as pd

    if as_of is not None and _checked(*as_of) is None:
        raise ValueError(
            f"as_of must be a (year, month) between {MIN_YEAR} and {MAX_YEAR}, got {as_of!r}"
        )

    shares = np.asarray(model.shares)
    parsed = [parse_release(v) for v in model.rows["release_date"]]
    readable = np.array([p is not None for p in parsed], dtype=bool)
    years = np.array([p[0] if p else 0 for p in parsed], dtype="int64")
    months = np.array([p[1] if p else 0 for p in parsed], dtype="int64")
    future = np.zeros(len(parsed), dtype=bool)
    if as_of is not None:
        future = readable & (years * 12 + months > as_of[0] * 12 + as_of[1])
    dated = readable & ~future

    carries = shares.sum(axis=1) > 0
    dominant = shares.argmax(axis=1)

    rows, genres = np.nonzero(shares > 0)
    keep = dated[rows]
    frame = pd.DataFrame(
        {
            "genre_id": genres[keep].astype("int32"),
            "year": years[rows[keep]],
            "month": months[rows[keep]],
            "weight": shares[rows[keep], genres[keep]],
        }
    )
    weighted = (
        frame.groupby(["genre_id", "year", "month"], as_index=False)["weight"].sum()
        .rename(columns={"weight": "n_releases_weighted"})
    )

    whole = pd.DataFrame(
        {
            "genre_id": dominant[dated & carries].astype("int32"),
            "year": years[dated & carries],
            "month": months[dated & carries],
            "n_releases_dominant": 1,
        }
    )
    counted = whole.groupby(["genre_id", "year", "month"], as_index=False)[
        "n_releases_dominant"
    ].sum()

    by_month = (
        weighted.merge(counted, on=["genre_id", "year", "month"], how="outer")
        .fillna({"n_releases_weighted": 0.0, "n_releases_dominant": 0})
        .astype({"n_releases_dominant": "int64"})
        .sort_values(["genre_id", "year", "month"])
        .reset_index(drop=True)
    )
    by_month["n_releases_weighted"] = by_month["n_releases_weighted"].round(6)

    by_year = (
        by_month.groupby(["genre_id", "year"], as_index=False)[
            ["n_releases_weighted", "n_releases_dominant"]
        ]
        .sum()
        .sort_values(["genre_id", "year"])
        .reset_index(drop=True)
    )
    by_year["n_releases_weighted"] = by_year["n_releases_weighted"].round(6)

    # "Undated" stays what it has always meant: a date that cannot be read. A
    # game left out for being after the cutoff has a date, and is counted apart.
    undated = int((~readable).sum())
    n_future = int(future.sum())
    log.info(
        "supply: %s game(s) dated, %s without a usable release date (never imputed)",
        f"{int(dated.sum()):,}", f"{undated:,}",
    )
    if as_of is not None:
        log.info(
            "supply: %s game(s) dated after %d-%02d are announced, not released, "
            "and are left out of the tables",
            f"{n_future:,}", as_of[0], as_of[1],
        )
    return Supply(
        by_month=by_month,
        by_year=by_year,
        games_dated=int(dated.sum()),
        games_undated=undated,
        undated_weight=float(shares[~readable].sum()),
        games_future=n_future,
    )


def write_supply(supply: Supply, output_dir: Path) -> dict[str, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    paths = {
        "month": output_dir / SUPPLY_MONTH_FILE,
        "year": output_dir / SUPPLY_YEAR_FILE,
    }
    supply.by_month.to_parquet(paths["month"], index=False)
    supply.by_year.to_parquet(paths["year"], index=False)
    log.info("written to %s: %s, %s", display(output_dir), SUPPLY_MONTH_FILE, SUPPLY_YEAR_FILE)
    return paths
