#!/usr/bin/env python3
"""
TSI Pipeline — daily runner.

Usage:
  python pipeline.py                      # 60-day backfill, all configured clubs
  python pipeline.py --days 30            # 30-day backfill
  python pipeline.py --clubs Arsenal,Bayern  # specific clubs only
  python pipeline.py --mock-news          # include sample news adjustments for demo

Outputs:
  tsi/output/tsi_daily.csv       — daily TSI table (T0 + T1) for all clubs
  tsi/output/tsi_changelog.csv   — human-readable changelog of every move
  tsi/output/tsi_latest.json     — latest snapshot (today) as JSON for API/UI
"""

import argparse
import csv
import json
import sys
from datetime import date, timedelta
from pathlib import Path

# Ensure tsi package is importable
sys.path.insert(0, str(Path(__file__).parent.parent))

from tsi.engine import (
    CFG,
    InjuryEvent,
    TransferEvent,
    ManagerChangeEvent,
    CongestionEvent,
    NewsAdjustment,
    TSISnapshot,
    build_daily_tsi,
    compute_injury_impact,
    compute_transfer_impact,
    compute_manager_change_impact,
    compute_congestion_impact,
    elo_to_tsi,
)
from tsi.fetcher import build_daily_elo_series

OUTPUT_DIR = Path(__file__).parent / "output"

# ---------------------------------------------------------------------------
# CSV Schema
# ---------------------------------------------------------------------------
DAILY_CSV_COLUMNS = [
    "date",           # YYYY-MM-DD
    "team",           # Club name
    "elo_t0",         # Match-engine Elo (pure results)
    "elo_t1",         # Elo after news adjustments
    "tsi_t0",         # Display-mapped T0 (10–1000)
    "tsi_t1",         # Display-mapped T1 — THE TSI score (10–1000)
    "tsi_delta_1d",   # Day-over-day TSI change (absolute)
    "tsi_delta_pct",  # Day-over-day TSI change (percentage)
    "changelog",      # Pipe-separated reasons for today's moves
]

CHANGELOG_CSV_COLUMNS = [
    "date",
    "team",
    "category",       # match | injury | transfer_in | transfer_out | manager | congestion
    "elo_impact",     # signed Elo delta
    "tsi_before",
    "tsi_after",
    "description",    # Human-readable explanation
]


# ---------------------------------------------------------------------------
# Sample news events (for --mock-news demo)
# ---------------------------------------------------------------------------
def generate_mock_news(start: date, end: date) -> dict[str, list[NewsAdjustment]]:
    """
    Generate sample news adjustments keyed by team.
    These illustrate how the T1 layer works; replace with real data feed in prod.
    """
    news: dict[str, list[NewsAdjustment]] = {}

    # Arsenal: key CB injury mid-period
    injury_date = start + timedelta(days=20)
    if injury_date <= end:
        adj = compute_injury_impact(InjuryEvent(
            date=injury_date,
            team="Arsenal",
            player_name="Saliba",
            minutes_share=0.85,
            player_rating_zscore=1.8,
            out_weeks=4,
        ))
        news.setdefault("Arsenal", []).append(adj)

    # Man United: new signing
    transfer_date = start + timedelta(days=10)
    if transfer_date <= end:
        adj = compute_transfer_impact(TransferEvent(
            date=transfer_date,
            team="Man United",
            player_name="New Signing",
            direction="in",
            expected_minutes_share=0.70,
            quality_proxy_millions=65.0,
            is_superstar=False,
        ))
        news.setdefault("Man United", []).append(adj)

    # Chelsea: manager change
    mgr_date = start + timedelta(days=30)
    if mgr_date <= end:
        adj = compute_manager_change_impact(ManagerChangeEvent(
            date=mgr_date,
            team="Chelsea",
            new_manager="New Manager",
        ))
        news.setdefault("Chelsea", []).append(adj)

    # Liverpool: fixture congestion
    cong_date = start + timedelta(days=15)
    if cong_date <= end:
        adj = compute_congestion_impact(CongestionEvent(
            date=cong_date,
            team="Liverpool",
            rest_days=2,
        ))
        news.setdefault("Liverpool", []).append(adj)

    return news


# ---------------------------------------------------------------------------
# Main pipeline
# ---------------------------------------------------------------------------
def run_pipeline(
    days: int = 60,
    club_filter: list[str] | None = None,
    mock_news: bool = False,
) -> list[TSISnapshot]:
    """
    Run the full TSI pipeline:
      1. Fetch daily Elo history from ClubElo for each club.
      2. Apply news adjustments (T1).
      3. Compute TSI snapshots.
      4. Write CSV + JSON outputs.
    """
    clubs = CFG["clubs"]
    if club_filter:
        clubs = [c for c in clubs if c["name"] in club_filter]

    end_date = date.today()
    start_date = end_date - timedelta(days=days)

    print(f"[pipeline] TSI backfill: {start_date} → {end_date} ({days} days)")
    print(f"[pipeline] Clubs: {[c['name'] for c in clubs]}")

    # Fetch news adjustments
    news_by_team: dict[str, list[NewsAdjustment]] = {}
    if mock_news:
        news_by_team = generate_mock_news(start_date, end_date)
        print(f"[pipeline] Mock news loaded for: {list(news_by_team.keys())}")

    all_snapshots: list[TSISnapshot] = []

    for club in clubs:
        name = club["name"]
        slug = club["slug"]
        baseline = club["baseline_elo"]

        print(f"[pipeline] Fetching Elo history for {name} ({slug})...")
        daily_elo = build_daily_elo_series(slug, start_date, end_date, fallback_elo=baseline)

        # Get news for this team
        team_news = news_by_team.get(name, [])

        prev_tsi_t1 = None
        sorted_dates = sorted(daily_elo.keys())

        for d in sorted_dates:
            elo_t0 = daily_elo[d]

            # Filter news active on this date
            active_news = [
                adj for adj in team_news
                if adj.date <= d
                # For ramped adjustments (transfers), apply proportionally
            ]

            # Apply ramp logic for transfers
            ramped_news = []
            for adj in active_news:
                if adj.ramp_remaining > 0:
                    days_since = (d - adj.date).days
                    ramp_total = adj.ramp_remaining
                    if days_since < ramp_total:
                        fraction = (days_since + 1) / ramp_total
                        ramped = NewsAdjustment(
                            date=adj.date,
                            team=adj.team,
                            category=adj.category,
                            elo_impact=adj.elo_impact * fraction,
                            description=adj.description + f" [ramp {fraction:.0%}]",
                        )
                        ramped_news.append(ramped)
                    else:
                        ramped_news.append(adj)  # fully ramped
                else:
                    ramped_news.append(adj)

            # Detect Elo changes (match days) for changelog
            match_changelogs = []
            if len(sorted_dates) > 0:
                idx = sorted_dates.index(d)
                if idx > 0:
                    prev_elo = daily_elo[sorted_dates[idx - 1]]
                    elo_diff = elo_t0 - prev_elo
                    if abs(elo_diff) > 0.1:
                        match_changelogs.append(
                            f"Match engine: {elo_diff:+.1f} Elo"
                        )

            snap = build_daily_tsi(
                team=name,
                elo_t0=elo_t0,
                news_adjustments=ramped_news,
                prev_tsi_t1=prev_tsi_t1,
                snap_date=d,
                match_changelogs=match_changelogs,
            )
            all_snapshots.append(snap)
            prev_tsi_t1 = snap.tsi_t1

    # Sort by date, then by tsi_t1 descending
    all_snapshots.sort(key=lambda s: (s.date, -s.tsi_t1))

    # Write outputs
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    _write_daily_csv(all_snapshots)
    _write_changelog_csv(all_snapshots)
    _write_latest_json(all_snapshots, end_date)

    print(f"[pipeline] Done. {len(all_snapshots)} snapshots written.")
    print(f"[pipeline] Outputs in: {OUTPUT_DIR}")
    return all_snapshots


def _write_daily_csv(snapshots: list[TSISnapshot]):
    path = OUTPUT_DIR / "tsi_daily.csv"
    with open(path, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=DAILY_CSV_COLUMNS)
        writer.writeheader()
        for snap in snapshots:
            writer.writerow(snap.to_dict())
    print(f"[pipeline] Wrote {path} ({len(snapshots)} rows)")


def _write_changelog_csv(snapshots: list[TSISnapshot]):
    path = OUTPUT_DIR / "tsi_changelog.csv"
    with open(path, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CHANGELOG_CSV_COLUMNS)
        writer.writeheader()
        for snap in snapshots:
            for entry in snap.changelog:
                # Parse category from description
                cat = "match"
                for c in ["Injury", "Transfer", "Manager", "Congestion"]:
                    if c.lower() in entry.lower():
                        cat = c.lower()
                        break

                writer.writerow({
                    "date": snap.date.isoformat(),
                    "team": snap.team,
                    "category": cat,
                    "elo_impact": "",
                    "tsi_before": "",
                    "tsi_after": snap.tsi_t1,
                    "description": entry,
                })
    print(f"[pipeline] Wrote {path}")


def _write_latest_json(snapshots: list[TSISnapshot], ref_date: date):
    latest = [s for s in snapshots if s.date == ref_date]
    latest.sort(key=lambda s: -s.tsi_t1)

    data = {
        "generated_at": ref_date.isoformat(),
        "display_range": {"min": 10, "max": 1000},
        "rankings": [
            {
                "rank": i + 1,
                "team": s.team,
                "tsi": s.tsi_t1,
                "tsi_t0": s.tsi_t0,
                "elo_t0": round(s.elo_t0, 1),
                "elo_t1": round(s.elo_t1, 1),
                "delta_1d": round(s.tsi_delta_1d, 1),
                "delta_pct": round(s.tsi_delta_pct, 3),
                "changelog": s.changelog,
            }
            for i, s in enumerate(latest)
        ],
    }

    path = OUTPUT_DIR / "tsi_latest.json"
    with open(path, "w") as f:
        json.dump(data, f, indent=2)
    print(f"[pipeline] Wrote {path}")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(description="TSI Pipeline — Team Strength Index")
    parser.add_argument("--days", type=int, default=60, help="Backfill window in days (default: 60)")
    parser.add_argument("--clubs", type=str, default=None, help="Comma-separated club names to process")
    parser.add_argument("--mock-news", action="store_true", help="Include sample news adjustments for demo")
    args = parser.parse_args()

    club_filter = args.clubs.split(",") if args.clubs else None
    run_pipeline(days=args.days, club_filter=club_filter, mock_news=args.mock_news)


if __name__ == "__main__":
    main()
