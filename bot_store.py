"""Postgres and in-memory persistence for bot users and historical ChGK queries."""

from __future__ import annotations

import logging
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

BOT_ROOT = Path(__file__).resolve().parent
DEFAULT_CHGK_RESULTS_DIR = BOT_ROOT.parent / "chgk_results"
if str(DEFAULT_CHGK_RESULTS_DIR) not in sys.path:
    sys.path.insert(0, str(DEFAULT_CHGK_RESULTS_DIR))

from build import MAIN_ROUND, Bundle  # noqa: E402

from analytics import HistoryGameRow  # noqa: E402

log = logging.getLogger(__name__)


def _psycopg() -> Any:
    try:
        import psycopg
    except ImportError as exc:
        raise RuntimeError("Для работы с Postgres требуется пакет psycopg (pip install 'psycopg[binary]>=3.1')") from exc
    return psycopg


@dataclass(frozen=True)
class SavedUserTeam:
    telegram_user_id: int
    team_id: int
    team_name: str | None = None
    chat_id: int | None = None
    username: str | None = None


ENSURE_BOT_USERS_SQL = """
create table if not exists chgk.bot_users (
    telegram_user_id bigint primary key,
    chat_id bigint,
    username text,
    team_id integer not null,
    team_name text,
    updated_at timestamptz not null default now()
);
"""

TEAM_HISTORY_SQL = """
select
    twt.tournament_id,
    t.tournament_name,
    twt.team_played_date::text as team_played_date,
    coalesce(twt.current_team_name, twt.team_name) as team_name,
    twt.b,
    twt.d,
    twt.potential,
    twt.c_star
from chgk.tournaments_with_teams twt
join chgk.tournaments t using (tournament_id)
where twt.team_id = %s
  and twt.c_star is not null
  and twt.team_played_date is not null
  and twt.b > 0
  and coalesce(t.rating_systems, '') <> ''
order by twt.team_played_date desc, twt.tournament_id desc
limit %s
"""


class BotPostgresStore:
    def __init__(self, database_url: str, *, allow_write: bool = True) -> None:
        self.database_url = database_url
        self.allow_write = allow_write

    def _connect(self) -> Any:
        psycopg = _psycopg()
        return psycopg.connect(self.database_url)

    def ensure_bot_table(self) -> None:
        if not self.allow_write:
            return
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(ENSURE_BOT_USERS_SQL)
            conn.commit()

    def get_user_team(self, telegram_user_id: int) -> SavedUserTeam | None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    select telegram_user_id, team_id, team_name, chat_id, username
                    from chgk.bot_users
                    where telegram_user_id = %s
                    """,
                    (telegram_user_id,),
                )
                row = cur.fetchone()
        if row is None:
            return None
        return SavedUserTeam(
            telegram_user_id=int(row[0]),
            team_id=int(row[1]),
            team_name=row[2],
            chat_id=int(row[3]) if row[3] is not None else None,
            username=row[4],
        )

    def set_user_team(
        self,
        telegram_user_id: int,
        team_id: int,
        team_name: str | None = None,
        *,
        chat_id: int | None = None,
        username: str | None = None,
    ) -> SavedUserTeam:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    insert into chgk.bot_users (
                        telegram_user_id, chat_id, username, team_id, team_name, updated_at
                    )
                    values (%s, %s, %s, %s, %s, now())
                    on conflict (telegram_user_id) do update
                    set chat_id = coalesce(excluded.chat_id, chgk.bot_users.chat_id),
                        username = coalesce(excluded.username, chgk.bot_users.username),
                        team_id = excluded.team_id,
                        team_name = excluded.team_name,
                        updated_at = now()
                    returning telegram_user_id, team_id, team_name, chat_id, username
                    """,
                    (telegram_user_id, chat_id, username, team_id, team_name),
                )
                row = cur.fetchone()
            conn.commit()
        return SavedUserTeam(
            telegram_user_id=int(row[0]),
            team_id=int(row[1]),
            team_name=row[2],
            chat_id=int(row[3]) if row[3] is not None else None,
            username=row[4],
        )

    def lookup_team_name(self, team_id: int) -> str | None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    select coalesce(current_team_name, team_name)
                    from chgk.tournaments_with_teams
                    where team_id = %s
                    order by team_played_date desc nulls last, tournament_id desc
                    limit 1
                    """,
                    (team_id,),
                )
                row = cur.fetchone()
        return str(row[0]) if row and row[0] else None

    def fetch_team_history(self, team_id: int, limit: int = 30) -> list[HistoryGameRow]:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(TEAM_HISTORY_SQL, (team_id, limit))
                rows = cur.fetchall()
        return [
            HistoryGameRow(
                tournament_id=int(r[0]),
                tournament_name=r[1],
                team_played_date=r[2],
                team_name=r[3],
                b=float(r[4]),
                d=float(r[5]) if r[5] is not None else None,
                potential=float(r[6]) if r[6] is not None else None,
                c_star=float(r[7]),
            )
            for r in rows
        ]

    def fetch_stored_bundle(self, tournament_id: int) -> Bundle | None:
        """Reconstruct a Bundle from chgk.* tables when API masks are hidden or API is unreachable."""
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    select tournament_id, tournament_name, date_start::text, date_end::text,
                           rating_systems, has_chgk_rating, questions_total
                    from chgk.tournaments
                    where tournament_id = %s
                    """,
                    (tournament_id,),
                )
                t_row = cur.fetchone()
                if t_row is None:
                    return None

                cur.execute(
                    """
                    select tournament_id, team_id, team_name, current_team_name,
                           position, predicted_position, team_played_date::text,
                           in_rating, rg, b, d, potential, c_star
                    from chgk.tournaments_with_teams
                    where tournament_id = %s
                    order by team_id
                    """,
                    (tournament_id,),
                )
                team_rows = cur.fetchall()

                cur.execute(
                    """
                    select tournament_id, team_id, tiebreak_round, question_number,
                           mask_char, taken, difficulty, question_potential
                    from chgk.tournaments_with_questions
                    where tournament_id = %s
                    order by team_id, tiebreak_round, question_number
                    """,
                    (tournament_id,),
                )
                q_rows = cur.fetchall()

        tournament = {
            "tournament_id": int(t_row[0]),
            "tournament_name": t_row[1],
            "date_start": t_row[2],
            "date_end": t_row[3],
            "rating_systems": t_row[4],
            "has_chgk_rating": t_row[5],
            "questions_total": t_row[6],
        }
        teams = [
            {
                "tournament_id": int(r[0]),
                "team_id": int(r[1]),
                "team_name": r[2],
                "current_team_name": r[3],
                "position": float(r[4]) if r[4] is not None else None,
                "predicted_position": float(r[5]) if r[5] is not None else None,
                "team_played_date": r[6],
                "in_rating": r[7],
                "rg": float(r[8]) if r[8] is not None else None,
                "b": float(r[9]) if r[9] is not None else None,
                "d": float(r[10]) if r[10] is not None else None,
                "potential": float(r[11]) if r[11] is not None else None,
                "c_star": float(r[12]) if r[12] is not None else None,
            }
            for r in team_rows
        ]
        questions = [
            {
                "tournament_id": int(r[0]),
                "team_id": int(r[1]),
                "tiebreak_round": int(r[2]),
                "question_number": int(r[3]),
                "mask_char": r[4],
                "taken": int(r[5]) if r[5] is not None else None,
                "difficulty": float(r[6]) if r[6] is not None else None,
                "question_potential": float(r[7]) if r[7] is not None else None,
            }
            for r in q_rows
        ]
        active_questions = sorted(
            {
                q["question_number"]
                for q in questions
                if q["tiebreak_round"] == MAIN_ROUND and q["difficulty"] is not None
            }
        )
        return Bundle(
            tournament=tournament,
            teams=teams,
            players=[],
            questions=questions,
            hidden=len(active_questions) == 0,
            active_questions=active_questions,
        )


class MemoryBotStore:
    """In-memory store used in unit tests or when database_url is not configured."""

    def __init__(
        self,
        *,
        history_by_team: dict[int, list[HistoryGameRow]] | None = None,
        bundles: dict[int, Bundle] | None = None,
    ) -> None:
        self.users: dict[int, SavedUserTeam] = {}
        self.history_by_team: dict[int, list[HistoryGameRow]] = dict(history_by_team or {})
        self.bundles: dict[int, Bundle] = dict(bundles or {})

    def ensure_bot_table(self) -> None:
        return None

    def get_user_team(self, telegram_user_id: int) -> SavedUserTeam | None:
        return self.users.get(telegram_user_id)

    def set_user_team(
        self,
        telegram_user_id: int,
        team_id: int,
        team_name: str | None = None,
        *,
        chat_id: int | None = None,
        username: str | None = None,
    ) -> SavedUserTeam:
        existing = self.users.get(telegram_user_id)
        saved = SavedUserTeam(
            telegram_user_id=telegram_user_id,
            team_id=team_id,
            team_name=team_name,
            chat_id=chat_id if chat_id is not None else (existing.chat_id if existing else None),
            username=username if username is not None else (existing.username if existing else None),
        )
        self.users[telegram_user_id] = saved
        return saved

    def lookup_team_name(self, team_id: int) -> str | None:
        rows = self.history_by_team.get(team_id) or []
        for row in rows:
            if row.team_name:
                return row.team_name
        for bundle in self.bundles.values():
            for team in bundle.teams:
                if team["team_id"] == team_id:
                    return team.get("current_team_name") or team.get("team_name")
        return None

    def fetch_team_history(self, team_id: int, limit: int = 30) -> list[HistoryGameRow]:
        rows = list(self.history_by_team.get(team_id) or [])
        rows.sort(key=lambda r: (r.team_played_date or "", r.tournament_id), reverse=True)
        return rows[:limit]

    def fetch_stored_bundle(self, tournament_id: int) -> Bundle | None:
        return self.bundles.get(tournament_id)
