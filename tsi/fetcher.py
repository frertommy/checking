"""
ClubElo data fetcher.

Primary source: http://api.clubelo.com
Endpoints used:
  - /{YYYY-MM-DD}          → all club ratings on that date
  - /{club_slug}           → full rating history for one club

Fallback: if the API is unreachable, uses the baseline Elo from config.json
and forward-fills.
"""

import csv
import io
import time
from datetime import date, timedelta
from typing import Optional

import requests

API_BASE = "http://api.clubelo.com"
TIMEOUT = 15
MAX_RETRIES = 2
RETRY_BACKOFF = 1  # seconds, doubles each retry


def _get(url: str) -> Optional[str]:
    """GET with retries and exponential backoff."""
    for attempt in range(MAX_RETRIES):
        try:
            resp = requests.get(url, timeout=TIMEOUT)
            if resp.status_code == 200:
                return resp.text
            print(f"[fetcher] {url} returned {resp.status_code}")
        except requests.RequestException as e:
            print(f"[fetcher] attempt {attempt+1}/{MAX_RETRIES} failed for {url}: {e}")
        if attempt < MAX_RETRIES - 1:
            time.sleep(RETRY_BACKOFF * (2 ** attempt))
    return None


def fetch_all_ratings_on_date(dt: date) -> dict[str, float]:
    """
    Fetch all club Elo ratings for a given date.
    Returns {club_slug: elo_rating}.
    """
    url = f"{API_BASE}/{dt.isoformat()}"
    text = _get(url)
    if text is None:
        return {}

    ratings = {}
    reader = csv.DictReader(io.StringIO(text))
    for row in reader:
        try:
            slug = row.get("Club", "").strip()
            elo = float(row.get("Elo", 0))
            if slug and elo > 0:
                ratings[slug] = elo
        except (ValueError, KeyError):
            continue
    return ratings


def fetch_club_history(slug: str) -> list[dict]:
    """
    Fetch full rating history for one club.
    Returns list of {date, elo, from_match, to_match} dicts sorted by date.
    """
    url = f"{API_BASE}/{slug}"
    text = _get(url)
    if text is None:
        return []

    history = []
    reader = csv.DictReader(io.StringIO(text))
    for row in reader:
        try:
            dt = date.fromisoformat(row.get("From", "").strip())
            elo = float(row.get("Elo", 0))
            history.append({
                "date": dt,
                "elo": elo,
                "from_date": dt,
                "to_date": row.get("To", "").strip(),
            })
        except (ValueError, KeyError):
            continue

    history.sort(key=lambda x: x["date"])
    return history


def build_daily_elo_series(
    slug: str,
    start_date: date,
    end_date: date,
    fallback_elo: float = 1500.0,
) -> dict[date, float]:
    """
    Build a day-by-day Elo series for a club over [start_date, end_date].

    Strategy:
      1. Try fetching the club's full history from ClubElo.
      2. Forward-fill to create daily granularity.
      3. If API fails, use fallback_elo for all days.
    """
    history = fetch_club_history(slug)

    daily = {}

    if history:
        # Build a lookup: for each day, what's the Elo?
        # ClubElo gives "From" and "To" date ranges; Elo is constant within a range.
        # We iterate through history and forward-fill.
        idx = 0
        current_elo = fallback_elo

        # Find the starting Elo (last known before start_date)
        for entry in history:
            if entry["date"] <= start_date:
                current_elo = entry["elo"]
            else:
                break

        d = start_date
        while d <= end_date:
            # Advance history pointer to find any update on this day
            while idx < len(history) and history[idx]["date"] <= d:
                current_elo = history[idx]["elo"]
                idx += 1
            daily[d] = current_elo
            d += timedelta(days=1)
    else:
        # Fallback: try per-date endpoint for the first date only.
        # If that fails too, go straight to baseline fill.
        print(f"[fetcher] club history unavailable for {slug}, trying single-date probe")
        probe = fetch_all_ratings_on_date(start_date)
        base = probe.get(slug, fallback_elo)
        print(f"[fetcher] using base Elo {base} for {slug}")
        d = start_date
        while d <= end_date:
            daily[d] = base
            d += timedelta(days=1)

    # If still empty, pure fallback
    if not daily:
        print(f"[fetcher] all fetches failed for {slug}, using baseline {fallback_elo}")
        d = start_date
        while d <= end_date:
            daily[d] = fallback_elo
            d += timedelta(days=1)

    return daily
