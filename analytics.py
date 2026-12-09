"""Pure analytics: tournament metrics, epics/fails, and team style classification."""

from __future__ import annotations

import math
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

BOT_ROOT = Path(__file__).resolve().parent
DEFAULT_CHGK_RESULTS_DIR = BOT_ROOT.parent / "chgk_results"
if str(DEFAULT_CHGK_RESULTS_DIR) not in sys.path:
    sys.path.insert(0, str(DEFAULT_CHGK_RESULTS_DIR))

from build import MAIN_ROUND, Bundle  # noqa: E402

TECH_MAX = 0.16
CREAT_MIN = 0.20
DEFAULT_EPICS_THRESHOLD = 0.3
DEFAULT_HISTORY_LIMIT = 30

StyleCode = Literal["tech", "mid", "creat"]

STYLE_LABELS: dict[StyleCode, str] = {
    "tech": "техничная",
    "mid": "средняя",
    "creat": "креативная",
}

_DIGITS_RE = re.compile(r"^\s*(\d+)\s*$")
_TEAM_URL_RE = re.compile(r"(?:https?://)?(?:www\.)?rating\.chgk\.(?:info|net)/teams?/(\d+)(?:[/?#].*)?$", re.IGNORECASE)
_TOURN_URL_RE = re.compile(
    r"(?:https?://)?(?:www\.)?rating\.chgk\.(?:info|net)/tournaments?/(\d+)(?:[/?#].*)?$",
    re.IGNORECASE,
)


def parse_entity_id(text: str | None, kind: Literal["team", "tournament"]) -> int | None:
    """Extract a positive integer ID from plain digits or a rating.chgk.info URL."""
    if not text:
        return None
    stripped = text.strip()
    direct = _DIGITS_RE.match(stripped)
    if direct:
        value = int(direct.group(1))
        return value if value > 0 else None

    pattern = _TEAM_URL_RE if kind == "team" else _TOURN_URL_RE
    matched = pattern.match(stripped)
    if matched:
        value = int(matched.group(1))
        return value if value > 0 else None
    return None


def classify_style_code(c_star: float | None) -> StyleCode | None:
    """Classify style according to research thresholds:
    [0; 0.16] -> tech (техничная)
    (0.16; 0.20) -> mid (средняя)
    [0.20; 1] -> creat (креативная)
    """
    if c_star is None:
        return None
    value = float(c_star)
    if math.isnan(value) or value < -1e-9 or value > 1.0 + 1e-9:
        return None
    value = min(max(value, 0.0), 1.0)
    if value <= TECH_MAX:
        return "tech"
    if value >= CREAT_MIN:
        return "creat"
    return "mid"


def classify_style(c_star: float | None) -> str | None:
    code = classify_style_code(c_star)
    return STYLE_LABELS[code] if code is not None else None


@dataclass(frozen=True)
class QuestionAnomaly:
    question_number: int
    taken: int
    difficulty: float
    probability: float
    from_expected: float


@dataclass(frozen=True)
class TournamentTeamReport:
    tournament_id: int
    tournament_name: str
    team_id: int
    team_name: str
    current_team_name: str | None
    has_mask: bool
    active_questions_count: int
    taken_count: int | None
    position: float | None
    predicted_position: float | None
    rg: float | None
    b: float | None
    d: float | None
    potential: float | None
    c_star: float | None
    style: str | None
    epics: list[QuestionAnomaly]
    fails: list[QuestionAnomaly]
    used_rg_fallback: bool


@dataclass(frozen=True)
class HistoryGameRow:
    tournament_id: int
    tournament_name: str | None
    team_played_date: str | None
    team_name: str | None
    b: float
    d: float | None
    potential: float | None
    c_star: float


@dataclass(frozen=True)
class HistoryStyleReport:
    team_id: int
    team_name: str | None
    games_count: int
    requested_limit: int
    c_star_mean: float | None
    style: str | None
    potential_mean: float | None
    b_mean: float | None
    d_mean: float | None
    date_from: str | None
    date_to: str | None


def _clip_probability(raw_probability: float) -> float:
    if raw_probability >= 1.0:
        return 0.99
    if raw_probability <= 0.0:
        return 0.01
    return raw_probability


def build_tournament_report(
    bundle: Bundle,
    team_id: int,
    *,
    epics_threshold: float = DEFAULT_EPICS_THRESHOLD,
) -> TournamentTeamReport | None:
    """Build per-team tournament report from a validated chgk_results Bundle.

    Returns None when ``team_id`` did not participate in this tournament.
    """
    team_row = next((row for row in bundle.teams if row["team_id"] == team_id), None)
    if team_row is None:
        return None

    tournament_id = int(bundle.tournament["tournament_id"])
    tournament_name = str(bundle.tournament.get("tournament_name") or f"Турнир {tournament_id}")
    team_name = str(team_row.get("team_name") or f"Команда {team_id}")
    current_name_raw = team_row.get("current_team_name")
    current_team_name = str(current_name_raw) if current_name_raw else None

    active_set = set(bundle.active_questions)
    team_questions = [
        row
        for row in bundle.questions
        if row["team_id"] == team_id
        and row["tiebreak_round"] == MAIN_ROUND
        and row["question_number"] in active_set
        and row["taken"] in (0, 1)
        and row["difficulty"] is not None
    ]

    if not active_set or not team_questions:
        return TournamentTeamReport(
            tournament_id=tournament_id,
            tournament_name=tournament_name,
            team_id=team_id,
            team_name=team_name,
            current_team_name=current_team_name,
            has_mask=False,
            active_questions_count=len(active_set),
            taken_count=None,
            position=team_row.get("position"),
            predicted_position=team_row.get("predicted_position"),
            rg=team_row.get("rg"),
            b=team_row.get("b"),
            d=team_row.get("d"),
            potential=team_row.get("potential"),
            c_star=team_row.get("c_star"),
            style=classify_style(team_row.get("c_star")),
            epics=[],
            fails=[],
            used_rg_fallback=False,
        )

    taken_count = sum(int(row["taken"]) for row in team_questions)
    potential = team_row.get("potential")
    c_star = team_row.get("c_star")

    teams_with_active_mask = {
        row["team_id"]
        for row in bundle.questions
        if row["tiebreak_round"] == MAIN_ROUND and row["question_number"] in active_set
    }
    rgs = [
        float(row["rg"])
        for row in bundle.teams
        if row["team_id"] in teams_with_active_mask and row.get("rg") is not None
    ]
    mean_rg = (sum(rgs) / len(rgs)) if rgs else None
    team_rg = team_row.get("rg")

    if team_rg is not None and float(team_rg) > 0 and mean_rg is not None and mean_rg > 0:
        norm_cf = float(team_rg) / mean_rg
        used_rg_fallback = False
    else:
        norm_cf = 1.0
        used_rg_fallback = True

    epics: list[QuestionAnomaly] = []
    fails: list[QuestionAnomaly] = []
    for q_row in team_questions:
        diff = float(q_row["difficulty"])
        taken = int(q_row["taken"])
        prob = _clip_probability(diff * norm_cf)
        from_expected = (prob - taken) ** 2
        if from_expected > epics_threshold:
            item = QuestionAnomaly(
                question_number=int(q_row["question_number"]),
                taken=taken,
                difficulty=diff,
                probability=prob,
                from_expected=from_expected,
            )
            if taken == 1:
                epics.append(item)
            else:
                fails.append(item)

    epics.sort(key=lambda x: (-x.from_expected, x.question_number))
    fails.sort(key=lambda x: (-x.from_expected, x.question_number))

    return TournamentTeamReport(
        tournament_id=tournament_id,
        tournament_name=tournament_name,
        team_id=team_id,
        team_name=team_name,
        current_team_name=current_team_name,
        has_mask=True,
        active_questions_count=len(active_set),
        taken_count=taken_count,
        position=team_row.get("position"),
        predicted_position=team_row.get("predicted_position"),
        rg=team_rg,
        b=team_row.get("b"),
        d=team_row.get("d"),
        potential=potential,
        c_star=c_star,
        style=classify_style(c_star),
        epics=epics,
        fails=fails,
        used_rg_fallback=used_rg_fallback,
    )


def build_history_report(
    team_id: int,
    rows: list[HistoryGameRow],
    *,
    requested_limit: int = DEFAULT_HISTORY_LIMIT,
    fallback_team_name: str | None = None,
) -> HistoryStyleReport:
    """Aggregate team style over the last N rated games from Postgres."""
    if not rows:
        return HistoryStyleReport(
            team_id=team_id,
            team_name=fallback_team_name,
            games_count=0,
            requested_limit=requested_limit,
            c_star_mean=None,
            style=None,
            potential_mean=None,
            b_mean=None,
            d_mean=None,
            date_from=None,
            date_to=None,
        )

    team_name = next((r.team_name for r in rows if r.team_name), fallback_team_name)
    c_stars = [float(r.c_star) for r in rows if r.c_star is not None]
    potentials = [float(r.potential) for r in rows if r.potential is not None]
    bs = [float(r.b) for r in rows if r.b is not None]
    ds = [float(r.d) for r in rows if r.d is not None]
    dates = sorted(r.team_played_date for r in rows if r.team_played_date)

    c_star_mean = (sum(c_stars) / len(c_stars)) if c_stars else None
    potential_mean = (sum(potentials) / len(potentials)) if potentials else None
    b_mean = (sum(bs) / len(bs)) if bs else None
    d_mean = (sum(ds) / len(ds)) if ds else None

    return HistoryStyleReport(
        team_id=team_id,
        team_name=team_name,
        games_count=len(rows),
        requested_limit=requested_limit,
        c_star_mean=c_star_mean,
        style=classify_style(c_star_mean),
        potential_mean=potential_mean,
        b_mean=b_mean,
        d_mean=d_mean,
        date_from=dates[0] if dates else None,
        date_to=dates[-1] if dates else None,
    )
