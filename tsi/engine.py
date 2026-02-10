"""
TSI Engine — Team Strength Index computation.

Two layers:
  T0 (Core Strength)  — Elo-based match engine, ~90% of movement.
  T1 (Reality Adjust)  — News-driven adjustments (injuries, transfers, manager, congestion), ~10%.

Display mapping: internal Elo -> TSI 10–1000 (linear, clipped).
"""

import json
import math
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional

# ---------------------------------------------------------------------------
# Configuration loader
# ---------------------------------------------------------------------------
CONFIG_PATH = Path(__file__).parent / "config.json"


def load_config(path: Path = CONFIG_PATH) -> dict:
    with open(path) as f:
        return json.load(f)


CFG = load_config()

# ---------------------------------------------------------------------------
# Display mapping: Elo <-> TSI
# ---------------------------------------------------------------------------
_DISP = CFG["display"]
ELO_FLOOR = _DISP["elo_floor"]
ELO_CEIL = _DISP["elo_ceiling"]
TSI_MIN = _DISP["min_tsi"]
TSI_MAX = _DISP["max_tsi"]


def elo_to_tsi(elo: float) -> float:
    """Map internal Elo rating to the TSI display scale (10–1000), clipped."""
    ratio = (elo - ELO_FLOOR) / (ELO_CEIL - ELO_FLOOR)
    tsi = TSI_MIN + ratio * (TSI_MAX - TSI_MIN)
    return round(max(TSI_MIN, min(TSI_MAX, tsi)), 1)


def tsi_to_elo(tsi: float) -> float:
    """Inverse: TSI display value back to Elo."""
    ratio = (tsi - TSI_MIN) / (TSI_MAX - TSI_MIN)
    return ELO_FLOOR + ratio * (ELO_CEIL - ELO_FLOOR)


# ---------------------------------------------------------------------------
# T0 — Match Engine (Elo update)
# ---------------------------------------------------------------------------
_ME = CFG["match_engine"]
K_BASE = _ME["k_factor_base"]
K_RECENT_BOOST = _ME["k_factor_recent_boost"]
K_RECENT_WINDOW = _ME["k_recent_window_days"]
HOME_ADV = _ME["home_advantage_elo"]
MARGIN_CAP = _ME["margin_multiplier_cap"]
MARGIN_SLOPE = _ME["margin_multiplier_slope"]
COMP_WEIGHTS = _ME["competition_weights"]
RECENCY_HL = _ME["recency_half_life_days"]


def expected_score(rating_a: float, rating_b: float) -> float:
    """Standard Elo expected score for team A vs team B."""
    return 1.0 / (1.0 + 10 ** ((rating_b - rating_a) / 400.0))


def margin_multiplier(goal_diff: int) -> float:
    """
    Scoreline intensity factor.
    Saturates at MARGIN_CAP (default 2 goals worth of extra movement).
    A 0-goal diff still gets multiplier 1.0.
    """
    capped = min(abs(goal_diff), MARGIN_CAP)
    return 1.0 + MARGIN_SLOPE * capped


def competition_weight(competition: str) -> float:
    """Return K-scale factor for competition type."""
    return COMP_WEIGHTS.get(competition, 0.8)


def recency_weight(match_date: date, ref_date: date) -> float:
    """Exponential decay weight based on how old the match is."""
    days_ago = (ref_date - match_date).days
    if days_ago <= 0:
        return 1.0
    return math.exp(-math.log(2) * days_ago / RECENCY_HL)


@dataclass
class MatchResult:
    """One competitive match result."""
    date: date
    home_team: str
    away_team: str
    home_goals: int
    away_goals: int
    competition: str = "league"
    neutral_venue: bool = False


@dataclass
class EloUpdate:
    """The delta produced by one match for one team."""
    team: str
    match_date: date
    old_elo: float
    new_elo: float
    delta: float
    expected: float
    actual: float
    opponent: str
    competition: str
    description: str


def compute_match_update(
    match: MatchResult,
    ratings: dict[str, float],
    ref_date: Optional[date] = None,
) -> list[EloUpdate]:
    """
    Given a match result and the current ratings dict, compute Elo updates
    for both teams.  Returns list of two EloUpdate objects.
    Mutates `ratings` in place.
    """
    if ref_date is None:
        ref_date = match.date

    home_r = ratings.get(match.home_team, 1500.0)
    away_r = ratings.get(match.away_team, 1500.0)

    # Home advantage adjustment (not applied for neutral venues)
    ha = 0 if match.neutral_venue else HOME_ADV
    adj_home = home_r + ha

    # Expected scores
    exp_h = expected_score(adj_home, away_r)
    exp_a = 1.0 - exp_h

    # Actual scores (1 = win, 0.5 = draw, 0 = loss)
    if match.home_goals > match.away_goals:
        act_h, act_a = 1.0, 0.0
    elif match.home_goals < match.away_goals:
        act_h, act_a = 0.0, 1.0
    else:
        act_h, act_a = 0.5, 0.5

    goal_diff = abs(match.home_goals - match.away_goals)
    mm = margin_multiplier(goal_diff)
    cw = competition_weight(match.competition)
    rw = recency_weight(match.date, ref_date)

    # Recency-boosted K
    days_old = (ref_date - match.date).days
    k = K_BASE * K_RECENT_BOOST if days_old <= K_RECENT_WINDOW else K_BASE

    k_eff = k * cw * mm * rw

    delta_h = k_eff * (act_h - exp_h)
    delta_a = k_eff * (act_a - exp_a)

    updates = []
    for team, old, delta, exp_s, act_s, opp in [
        (match.home_team, home_r, delta_h, exp_h, act_h, match.away_team),
        (match.away_team, away_r, delta_a, exp_a, act_a, match.home_team),
    ]:
        new_elo = old + delta
        ratings[team] = new_elo

        result_word = "Win" if act_s == 1.0 else ("Draw" if act_s == 0.5 else "Loss")
        score_str = (
            f"{match.home_goals}-{match.away_goals}"
            if team == match.home_team
            else f"{match.away_goals}-{match.home_goals}"
        )
        venue = "home" if team == match.home_team else "away"
        desc = (
            f"Match: {'+' if delta >= 0 else ''}{delta:.1f} "
            f"({result_word} {score_str} {venue} vs {opp}, "
            f"exp={exp_s:.2f}, {match.competition})"
        )
        updates.append(
            EloUpdate(
                team=team,
                match_date=match.date,
                old_elo=old,
                new_elo=new_elo,
                delta=delta,
                expected=exp_s,
                actual=act_s,
                opponent=opp,
                competition=match.competition,
                description=desc,
            )
        )
    return updates


# ---------------------------------------------------------------------------
# T1 — News / Reality Adjustments
# ---------------------------------------------------------------------------
_NE = CFG["news_engine"]


@dataclass
class NewsAdjustment:
    """A single T1 adjustment event."""
    date: date
    team: str
    category: str          # injury | transfer_in | transfer_out | manager | congestion
    elo_impact: float      # signed Elo delta
    description: str
    ramp_remaining: int = 0  # days left in ramp (for transfers)


@dataclass
class InjuryEvent:
    date: date
    team: str
    player_name: str
    minutes_share: float      # 0–1, share of team's total minutes this player typically plays
    player_rating_zscore: float  # z-score of player quality (e.g., 0 = avg, 2 = star)
    out_weeks: int


@dataclass
class TransferEvent:
    date: date
    team: str
    player_name: str
    direction: str           # "in" or "out"
    expected_minutes_share: float
    quality_proxy_millions: float  # market value in EUR millions
    is_superstar: bool = False


@dataclass
class ManagerChangeEvent:
    date: date
    team: str
    new_manager: str


@dataclass
class CongestionEvent:
    date: date
    team: str
    rest_days: int           # days since last competitive match


def compute_injury_impact(event: InjuryEvent) -> NewsAdjustment:
    """Compute Elo impact of an injury."""
    cfg = _NE["squad_availability"]
    max_impact = cfg["max_impact_elo"]
    # Higher minutes share + higher quality = bigger hit
    raw = event.minutes_share * event.player_rating_zscore * 15.0
    clamped = max(-max_impact, min(max_impact, -abs(raw)))
    desc = (
        f"Injury: {clamped:+.1f} ({event.player_name} out ~{event.out_weeks}wk, "
        f"mins_share={event.minutes_share:.0%}, quality_z={event.player_rating_zscore:+.1f})"
    )
    return NewsAdjustment(
        date=event.date,
        team=event.team,
        category="injury",
        elo_impact=clamped,
        description=desc,
    )


def compute_transfer_impact(event: TransferEvent) -> NewsAdjustment:
    """Compute Elo impact of a transfer (ramped over time)."""
    cfg = _NE["transfers"]
    max_impact = cfg["max_impact_elo"]
    ramp = cfg["superstar_ramp_days"] if event.is_superstar else cfg["ramp_days"]

    # Quality proxy: log-scaled market value * expected minutes share
    quality_factor = math.log1p(event.quality_proxy_millions) * event.expected_minutes_share
    raw = quality_factor * 5.0  # scale factor

    if event.direction == "out":
        raw = -raw
    clamped = max(-max_impact, min(max_impact, raw))

    desc = (
        f"Transfer {'in' if event.direction == 'in' else 'out'}: "
        f"{clamped:+.1f} ({event.player_name}, "
        f"val={event.quality_proxy_millions:.0f}M, "
        f"ramp={ramp}d)"
    )
    return NewsAdjustment(
        date=event.date,
        team=event.team,
        category=f"transfer_{event.direction}",
        elo_impact=clamped,
        description=desc,
        ramp_remaining=ramp,
    )


def compute_manager_change_impact(event: ManagerChangeEvent) -> NewsAdjustment:
    """One-time uncertainty shock for manager change."""
    cfg = _NE["manager_change"]
    shock = cfg["uncertainty_shock_elo"]
    desc = (
        f"Manager change: {shock:+.1f} "
        f"(new: {event.new_manager}, recovers over {cfg['drift_recovery_matches']} matches)"
    )
    return NewsAdjustment(
        date=event.date,
        team=event.team,
        category="manager",
        elo_impact=shock,
        description=desc,
    )


def compute_congestion_impact(event: CongestionEvent) -> NewsAdjustment:
    """Fatigue penalty for fixture congestion."""
    cfg = _NE["congestion"]
    threshold = cfg["fatigue_threshold_days"]
    max_impact = cfg["max_impact_elo"]

    if event.rest_days >= threshold:
        impact = 0.0
    else:
        # Linearly scale: 0 rest days -> max impact, threshold-1 -> small impact
        severity = 1.0 - (event.rest_days / threshold)
        impact = -severity * max_impact

    impact = max(-max_impact, min(0, impact))
    desc = (
        f"Congestion: {impact:+.1f} "
        f"({event.rest_days}d rest, threshold={threshold}d)"
    )
    return NewsAdjustment(
        date=event.date,
        team=event.team,
        category="congestion",
        elo_impact=impact,
        description=desc,
    )


# ---------------------------------------------------------------------------
# Combined TSI snapshot for one team on one day
# ---------------------------------------------------------------------------
@dataclass
class TSISnapshot:
    """Full TSI state for one club on one date."""
    date: date
    team: str
    elo_t0: float          # match-engine Elo (pure results)
    elo_t1: float          # Elo after news adjustments
    tsi_t0: float          # display-mapped T0
    tsi_t1: float          # display-mapped T1 (this is "the TSI")
    tsi_delta_1d: float    # day-over-day change in tsi_t1
    tsi_delta_pct: float   # percentage change
    changelog: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "date": self.date.isoformat(),
            "team": self.team,
            "elo_t0": round(self.elo_t0, 1),
            "elo_t1": round(self.elo_t1, 1),
            "tsi_t0": self.tsi_t0,
            "tsi_t1": self.tsi_t1,
            "tsi_delta_1d": round(self.tsi_delta_1d, 1),
            "tsi_delta_pct": round(self.tsi_delta_pct, 3),
            "changelog": " | ".join(self.changelog) if self.changelog else "",
        }


def build_daily_tsi(
    team: str,
    elo_t0: float,
    news_adjustments: list[NewsAdjustment],
    prev_tsi_t1: Optional[float],
    snap_date: date,
    match_changelogs: list[str],
) -> TSISnapshot:
    """
    Build a single-day TSI snapshot for one team.

    elo_t0:             current match-engine Elo (after all matches up to snap_date).
    news_adjustments:   list of NewsAdjustment active on snap_date.
    prev_tsi_t1:        yesterday's tsi_t1 (for delta computation).
    match_changelogs:   description strings from today's match updates (if any).
    """
    # Sum news adjustments
    news_total = sum(adj.elo_impact for adj in news_adjustments)
    news_descs = [adj.description for adj in news_adjustments]

    # Cap total news impact
    max_news_elo = (_NE["max_news_impact_pct"] / 100.0) * elo_t0
    news_total = max(-max_news_elo, min(max_news_elo, news_total))

    elo_t1 = elo_t0 + news_total

    tsi_t0 = elo_to_tsi(elo_t0)
    tsi_t1 = elo_to_tsi(elo_t1)

    if prev_tsi_t1 is not None and prev_tsi_t1 != 0:
        delta = tsi_t1 - prev_tsi_t1
        delta_pct = delta / prev_tsi_t1 * 100.0
    else:
        delta = 0.0
        delta_pct = 0.0

    changelog = match_changelogs + news_descs

    return TSISnapshot(
        date=snap_date,
        team=team,
        elo_t0=elo_t0,
        elo_t1=elo_t1,
        tsi_t0=tsi_t0,
        tsi_t1=tsi_t1,
        tsi_delta_1d=delta,
        tsi_delta_pct=delta_pct,
        changelog=changelog,
    )
