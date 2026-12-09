"""Application service coordinating API fetches, SQL updates, and bot queries."""

from __future__ import annotations

import logging
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

BOT_ROOT = Path(__file__).resolve().parent
DEFAULT_CHGK_RESULTS_DIR = BOT_ROOT.parent / "chgk_results"
if str(DEFAULT_CHGK_RESULTS_DIR) not in sys.path:
    sys.path.insert(0, str(DEFAULT_CHGK_RESULTS_DIR))

from checks import check_bundle  # noqa: E402
from client import ApiError, HttpClient  # noqa: E402
from commands import load_tournament, utc_now  # noqa: E402
from store import MemoryStore, PostgresStore  # noqa: E402

from analytics import (  # noqa: E402
    HistoryStyleReport,
    TournamentTeamReport,
    build_history_report,
    build_tournament_report,
    parse_entity_id,
)
from bot_config import BotSettings  # noqa: E402
from bot_store import BotPostgresStore, MemoryBotStore, SavedUserTeam  # noqa: E402

log = logging.getLogger(__name__)


def _silent_echo(_msg: str) -> None:
    return None


class UserInputError(Exception):
    """Raised when user-supplied ID/URL is invalid or not found."""


class ServiceDataError(Exception):
    """Raised when external API or database could not fulfill the request."""


@dataclass(frozen=True)
class FullTournamentAnalysis:
    tournament_id: int
    tournament_name: str
    team_id: int
    team_participated: bool
    report: TournamentTeamReport | None
    history: HistoryStyleReport | None
    sql_updated: bool
    used_cached_sql_masks: bool


class ChgkBotService:
    def __init__(
        self,
        settings: BotSettings,
        *,
        api_client: Any | None = None,
        etl_store: Any | None = None,
        bot_store: BotPostgresStore | MemoryBotStore | None = None,
    ) -> None:
        self.settings = settings
        chgk_cfg = settings.chgk_settings

        self.client = api_client if api_client is not None else HttpClient(chgk_cfg)
        if etl_store is not None:
            self.etl_store = etl_store
        elif chgk_cfg.database_url:
            self.etl_store = PostgresStore(chgk_cfg.database_url, allow_write=chgk_cfg.write_sql)
        else:
            self.etl_store = MemoryStore()

        if bot_store is not None:
            self.bot_store = bot_store
        elif chgk_cfg.database_url:
            self.bot_store = BotPostgresStore(chgk_cfg.database_url, allow_write=True)
        else:
            self.bot_store = MemoryBotStore()

        self._locks_guard = threading.Lock()
        self._tournament_locks: dict[int, threading.Lock] = {}

    def _lock_for_tournament(self, tournament_id: int) -> threading.Lock:
        with self._locks_guard:
            lock = self._tournament_locks.get(tournament_id)
            if lock is None:
                lock = threading.Lock()
                self._tournament_locks[tournament_id] = lock
            return lock

    def init_storage(self) -> None:
        try:
            self.bot_store.ensure_bot_table()
        except Exception as exc:
            log.warning("Не удалось инициализировать таблицу chgk.bot_users: %s", exc)

    def get_saved_team(self, telegram_user_id: int) -> SavedUserTeam | None:
        try:
            return self.bot_store.get_user_team(telegram_user_id)
        except Exception as exc:
            log.warning("Ошибка чтения команды пользователя %s из БД: %s", telegram_user_id, exc)
            return None

    def resolve_and_save_team(
        self,
        telegram_user_id: int,
        raw_input: str,
        *,
        chat_id: int | None = None,
        username: str | None = None,
    ) -> SavedUserTeam:
        team_id = parse_entity_id(raw_input, "team")
        if team_id is None:
            raise UserInputError(
                "Не удалось распознать ID команды. Отправьте положительное число "
                "(например, <code>78030</code>) или ссылку вида "
                "<code>https://rating.chgk.info/teams/78030</code>."
            )

        team_name: str | None = None
        if hasattr(self.client, "fetch_team"):
            try:
                payload = self.client.fetch_team(team_id)
                raw_name = payload.get("name")
                if raw_name:
                    team_name = str(raw_name).strip()
            except ApiError as exc:
                if exc.status_code == 404 or "status 404" in str(exc):
                    raise UserInputError(f"Команда с ID {team_id} не найдена на сайте рейтинга.") from exc
                log.warning("Не удалось проверить команду %s по API: %s", team_id, exc)
            except Exception as exc:
                log.warning("Ошибка обращения к API при проверке команды %s: %s", team_id, exc)

        if not team_name:
            try:
                team_name = self.bot_store.lookup_team_name(team_id)
            except Exception as exc:
                log.warning("Не удалось найти имя команды %s в БД: %s", team_id, exc)

        try:
            return self.bot_store.set_user_team(
                telegram_user_id,
                team_id,
                team_name,
                chat_id=chat_id,
                username=username,
            )
        except Exception as exc:
            log.error("Не удалось сохранить команду пользователя %s в БД: %s", telegram_user_id, exc)
            raise ServiceDataError("Не удалось сохранить команду в базу данных. Попробуйте позже.") from exc

    def get_team_history_report(
        self,
        team_id: int,
        *,
        fallback_team_name: str | None = None,
    ) -> HistoryStyleReport:
        try:
            rows = self.bot_store.fetch_team_history(
                team_id,
                limit=self.settings.history_games_limit,
            )
            name = fallback_team_name or (
                None if rows else self.bot_store.lookup_team_name(team_id)
            )
        except Exception as exc:
            log.error("Ошибка загрузки истории 30 игр для команды %s: %s", team_id, exc)
            raise ServiceDataError("Не удалось получить историю игр из базы данных.") from exc

        return build_history_report(
            team_id,
            rows,
            requested_limit=self.settings.history_games_limit,
            fallback_team_name=name,
        )

    def analyze_tournament(
        self,
        raw_tournament_input: str | int,
        team_id: int,
        *,
        fallback_team_name: str | None = None,
    ) -> FullTournamentAnalysis:
        if isinstance(raw_tournament_input, int):
            tournament_id = raw_tournament_input if raw_tournament_input > 0 else None
        else:
            tournament_id = parse_entity_id(raw_tournament_input, "tournament")

        if tournament_id is None:
            raise UserInputError(
                "Не удалось распознать ID турнира. Отправьте положительное число "
                "(например, <code>12770</code>) или ссылку вида "
                "<code>https://rating.chgk.info/tournament/12770</code>."
            )

        write_sql = self.settings.chgk_settings.write_sql
        used_cached_sql_masks = False
        sql_updated = False

        with self._lock_for_tournament(tournament_id):
            outcome = load_tournament(
                self.client,
                self.etl_store,
                tournament_id,
                write_sql=write_sql,
                inserted_at=utc_now(),
                echo=_silent_echo,
            )

        bundle = outcome.bundle
        if outcome.action == "wrote":
            sql_updated = True
        elif outcome.action == "skipped_hidden":
            try:
                stored = self.bot_store.fetch_stored_bundle(tournament_id)
                if stored is not None:
                    bundle = stored
                    used_cached_sql_masks = True
            except Exception as exc:
                log.warning("Не удалось прочитать сохранённый турнир %s из БД: %s", tournament_id, exc)
        elif outcome.action == "failed":
            # Only keep outcome.bundle if bundle checks themselves passed (i.e. failure was in SQL write).
            if bundle is not None and not check_bundle(bundle):
                log.warning(
                    "Турнир %s рассчитан по API, но запись в БД не удалась: %s",
                    tournament_id,
                    "; ".join(outcome.errors),
                )
            else:
                bundle = None
                if any("status 404" in msg for msg in outcome.errors):
                    raise UserInputError(f"Турнир с ID {tournament_id} не найден на сайте рейтинга.")
                try:
                    bundle = self.bot_store.fetch_stored_bundle(tournament_id)
                    if bundle is not None:
                        used_cached_sql_masks = True
                except Exception as exc:
                    log.warning("Резервное чтение турнира %s из БД не удалось: %s", tournament_id, exc)
                if bundle is None:
                    details = "; ".join(outcome.errors) if outcome.errors else "неизвестная ошибка"
                    log.error("Не удалось загрузить турнир %s: %s", tournament_id, details)
                    raise ServiceDataError(
                        f"Не удалось получить данные турнира {tournament_id} с сайта рейтинга."
                    )

        if bundle is None:
            raise ServiceDataError(f"Пустой ответ при загрузке турнира {tournament_id}.")

        tournament_name = str(bundle.tournament.get("tournament_name") or f"Турнир {tournament_id}")
        report = build_tournament_report(
            bundle,
            team_id,
            epics_threshold=self.settings.epics_threshold,
        )
        if report is None:
            return FullTournamentAnalysis(
                tournament_id=tournament_id,
                tournament_name=tournament_name,
                team_id=team_id,
                team_participated=False,
                report=None,
                history=None,
                sql_updated=sql_updated,
                used_cached_sql_masks=used_cached_sql_masks,
            )

        history: HistoryStyleReport | None = None
        try:
            history = self.get_team_history_report(
                team_id,
                fallback_team_name=report.current_team_name or report.team_name or fallback_team_name,
            )
        except ServiceDataError:
            history = None

        return FullTournamentAnalysis(
            tournament_id=tournament_id,
            tournament_name=tournament_name,
            team_id=team_id,
            team_participated=True,
            report=report,
            history=history,
            sql_updated=sql_updated,
            used_cached_sql_masks=used_cached_sql_masks,
        )
