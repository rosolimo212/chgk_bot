from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

BOT_ROOT = Path(__file__).resolve().parents[1]
CHGK_RESULTS_DIR = BOT_ROOT.parent / "chgk_results"
for p in (BOT_ROOT, CHGK_RESULTS_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from client import ApiError  # noqa: E402
from config_load import Settings  # noqa: E402
from store import MemoryStore  # noqa: E402

from analytics import (  # noqa: E402
    HistoryGameRow,
    build_history_report,
    classify_style,
    parse_entity_id,
)
from bot_config import BotSettings, load_bot_settings  # noqa: E402
from bot_store import MemoryBotStore  # noqa: E402
from formatting import format_history_report, format_tournament_analysis  # noqa: E402
from service import ChgkBotService, ServiceDataError, UserInputError  # noqa: E402


class FakeApiClient:
    def __init__(
        self,
        *,
        teams: dict[int, dict] | None = None,
        tournaments: dict[int, tuple[dict, list[dict], list[dict] | None]] | None = None,
        fail_tournament_ids: dict[int, ApiError] | None = None,
    ) -> None:
        self.teams = dict(teams or {})
        self.tournaments = dict(tournaments or {})
        self.fail_tournament_ids = dict(fail_tournament_ids or {})
        self.fetch_calls: list[int] = []

    def fetch_team(self, team_id: int) -> dict:
        if team_id not in self.teams:
            raise ApiError(f"teams/{team_id}.json status 404", status_code=404)
        return self.teams[team_id]

    def fetch(self, tournament_id: int) -> tuple[dict, list[dict], list[dict] | None]:
        self.fetch_calls.append(tournament_id)
        if tournament_id in self.fail_tournament_ids:
            raise self.fail_tournament_ids[tournament_id]
        if tournament_id not in self.tournaments:
            raise ApiError(f"tournaments/{tournament_id}.json status 404", status_code=404)
        return self.tournaments[tournament_id]


def _make_sample_tournament(
    tournament_id: int = 12770,
    *,
    hidden_masks: bool = False,
) -> tuple[dict, list[dict], list[dict]]:
    tournament_payload = {
        "id": tournament_id,
        "name": "Кубок Котелка",
        "dateStart": "2026-11-01T12:00:00+03:00",
        "dateEnd": "2026-11-02T20:00:00+03:00",
        "type": {"id": 3, "name": "Синхрон"},
        "ratingSystems": ["chgkgg"],
        "questionQty": {"1": 5},
    }
    # 5 questions; question 3 is canceled ('X') so 4 active questions: 1, 2, 4, 5.
    # Team 100 (target): takes Q1 (easy, 4/4) and Q5 (hard, 1/4 -> epic), misses Q2 (easy, 3/4 -> fail).
    masks = {
        100: None if hidden_masks else "10X01",
        101: None if hidden_masks else "11X10",
        102: None if hidden_masks else "11X00",
        103: None if hidden_masks else "11X00",
    }
    names = {
        100: "Котелок",
        101: "Соперник А",
        102: "Соперник Б",
        103: "Соперник В",
    }
    rgs = {100: 5000, 101: 5000, 102: 5000, 103: 5000}
    bs = {100: 420, 101: 600, 102: 400, 103: 400}
    ds = {100: -15, 101: 45, 102: -15, 103: -15}
    positions = {100: 2.5, 101: 1.0, 102: 2.5, 103: 2.5}

    results_payload = []
    requests_payload = []
    for tid in (100, 101, 102, 103):
        req_id = tid * 10
        requests_payload.append(
            {
                "id": req_id,
                "status": "A",
                "dateStart": "2026-11-01T15:00:00+03:00",
                "narrators": [],
            }
        )
        row: dict = {
            "team": {"id": tid, "name": names[tid], "town": {"id": 1, "name": "Москва"}},
            "current": {"name": names[tid], "town": {"id": 1, "name": "Москва"}},
            "questionsTotal": None if hidden_masks else (2 if tid != 101 else 3),
            "position": None if hidden_masks else positions[tid],
            "synchRequest": {"id": req_id, "dateStart": "2026-11-01T15:00:00+03:00"},
            "rating": {
                "inRating": True,
                "b": bs[tid],
                "d": ds[tid],
                "rg": rgs[tid],
                "rb": rgs[tid],
                "r": rgs[tid],
                "predictedPosition": 2.0,
            },
            "teamMembers": [],
        }
        if masks[tid] is not None:
            row["mask"] = masks[tid]
        results_payload.append(row)
    return tournament_payload, results_payload, requests_payload


def _make_bot_settings(*, write_sql: bool = True) -> BotSettings:
    return BotSettings(
        telegram_token="123:TEST",
        admin_chat_id=None,
        chgk_settings=Settings(
            write_sql=write_sql,
            window_days=90,
            workers=1,
            request_delay_seconds=0.0,
            items_per_page=500,
            api_base="https://api.rating.chgk.info",
            api_token="rt_dummy",
            database_url="postgresql://dummy/chgk" if write_sql else None,
            config_path=Path("/tmp/config.yaml"),
        ),
        epics_threshold=0.3,
        history_games_limit=30,
    )


class ParseAndStyleTests(unittest.TestCase):
    def test_parse_entity_id_digits_and_urls(self) -> None:
        self.assertEqual(parse_entity_id(" 78030 ", "team"), 78030)
        self.assertEqual(parse_entity_id("https://rating.chgk.info/teams/78030", "team"), 78030)
        self.assertEqual(parse_entity_id("https://rating.chgk.info/team/78030/", "team"), 78030)
        self.assertIsNone(parse_entity_id("https://rating.chgk.info/tournament/12770", "team"))

        self.assertEqual(parse_entity_id("12770", "tournament"), 12770)
        self.assertEqual(
            parse_entity_id("https://rating.chgk.info/tournament/12770?tab=results", "tournament"),
            12770,
        )
        self.assertEqual(
            parse_entity_id("https://rating.chgk.net/tournaments/9999/", "tournament"),
            9999,
        )
        self.assertIsNone(parse_entity_id("0", "tournament"))
        self.assertIsNone(parse_entity_id("Разобрать турнир", "tournament"))

    def test_classify_style_exact_boundaries(self) -> None:
        self.assertIsNone(classify_style(None))
        self.assertEqual(classify_style(0.0), "техничная")
        self.assertEqual(classify_style(0.16), "техничная")
        self.assertEqual(classify_style(0.1601), "средняя")
        self.assertEqual(classify_style(0.1999), "средняя")
        self.assertEqual(classify_style(0.20), "креативная")
        self.assertEqual(classify_style(1.0), "креативная")


class ConfigLoadTests(unittest.TestCase):
    def test_supports_legacy_telgram_section_and_chgk_results_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            results_dir = root / "chgk_results"
            results_dir.mkdir()
            (results_dir / "config.json").write_text(
                '{"write_sql": true, "window_days": 90, "workers": 1, '
                '"request_delay_seconds": 0.1, "items_per_page": 500, '
                '"api_base": "https://api.rating.chgk.info"}',
                encoding="utf-8",
            )
            (results_dir / "secrets.yaml").write_text(
                'api_token: "rt_test_secret"\n'
                'database_url: "postgresql://u:p@127.0.0.1:5434/chgk"\n',
                encoding="utf-8",
            )
            bot_cfg = root / "config.yaml"
            bot_cfg.write_text(
                'telgram_test_bot:\n  token: "999:LEGACY_TOKEN"\n',
                encoding="utf-8",
            )

            loaded = load_bot_settings(bot_cfg, chgk_results_dir=results_dir)
            self.assertEqual(loaded.telegram_token, "999:LEGACY_TOKEN")
            self.assertEqual(loaded.chgk_settings.api_token, "rt_test_secret")
            self.assertEqual(loaded.chgk_settings.database_url, "postgresql://u:p@127.0.0.1:5434/chgk")
            self.assertTrue(loaded.chgk_settings.write_sql)


class ServiceAndAnalyticsTests(unittest.TestCase):
    def test_save_user_team_and_handle_404(self) -> None:
        api = FakeApiClient(teams={100: {"id": 100, "name": "Котелок"}})
        etl_store = MemoryStore()
        bot_store = MemoryBotStore()
        svc = ChgkBotService(_make_bot_settings(), api_client=api, etl_store=etl_store, bot_store=bot_store)

        saved = svc.resolve_and_save_team(42, "https://rating.chgk.info/teams/100", username="roman")
        self.assertEqual(saved.team_id, 100)
        self.assertEqual(saved.team_name, "Котелок")
        self.assertEqual(svc.get_saved_team(42), saved)

        with self.assertRaises(UserInputError):
            svc.resolve_and_save_team(42, "999999")

    def test_analyze_tournament_updates_sql_computes_c_star_epics_fails_and_history(self) -> None:
        sample = _make_sample_tournament(12770)
        api = FakeApiClient(
            teams={100: {"id": 100, "name": "Котелок"}},
            tournaments={12770: sample},
        )
        etl_store = MemoryStore()
        history_rows = [
            HistoryGameRow(
                tournament_id=12000 + i,
                tournament_name=f"Игра {i}",
                team_played_date=f"2026-10-{i + 1:02d}",
                team_name="Котелок",
                b=500.0,
                d=10.0,
                potential=0.55,
                c_star=0.22,
            )
            for i in range(5)
        ]
        bot_store = MemoryBotStore(history_by_team={100: history_rows})
        svc = ChgkBotService(_make_bot_settings(write_sql=True), api_client=api, etl_store=etl_store, bot_store=bot_store)

        analysis = svc.analyze_tournament("https://rating.chgk.info/tournament/12770", 100)
        self.assertTrue(analysis.sql_updated)
        # Immediate SQL update happened via chgk_results store:
        self.assertIn(12770, etl_store.loaded)
        self.assertEqual(len(etl_store.writes), 1)

        self.assertTrue(analysis.team_participated)
        report = analysis.report
        assert report is not None
        self.assertTrue(report.has_mask)
        self.assertEqual(report.active_questions_count, 4)
        self.assertEqual(report.taken_count, 2)
        self.assertEqual(report.b, 420)
        self.assertEqual(report.d, -15)
        # Q1 difficulty = 1.0 (4/4), Q2 = 0.75 (3/4), Q4 = 0.25 (1/4), Q5 = 0.25 (1/4).
        # Team 100 took Q1 (1.0) and Q5 (0.25): potential = (1.0 + 0.25)/2 = 0.625.
        # Easiest 2 sum = 1.0 + 0.75 = 1.75; hardest 2 sum = 0.25 + 0.25 = 0.50; actual sum = 1.25.
        # c_star = (1.75 - 1.25) / (1.75 - 0.50) = 0.50 / 1.25 = 0.4 -> креативная!
        self.assertAlmostEqual(report.potential or 0.0, 0.625)
        self.assertAlmostEqual(report.c_star or 0.0, 0.4)
        self.assertEqual(report.style, "креативная")

        # Q5: diff=0.25, norm_cf=1.0, taken=1 -> (0.25 - 1)^2 = 0.5625 > 0.3 -> epic!
        # Q2: diff=0.75, norm_cf=1.0, taken=0 -> (0.75 - 0)^2 = 0.5625 > 0.3 -> fail!
        # Q3 was canceled ('X') and MUST NOT appear in fails!
        self.assertEqual([e.question_number for e in report.epics], [5])
        self.assertEqual([f.question_number for f in report.fails], [2])

        assert analysis.history is not None
        self.assertEqual(analysis.history.games_count, 5)
        self.assertAlmostEqual(analysis.history.c_star_mean or 0.0, 0.22)
        self.assertEqual(analysis.history.style, "креативная")

        rendered = format_tournament_analysis(report, analysis.history)
        self.assertIn("Кубок Котелка", rendered)
        self.assertIn("0.625", rendered)
        self.assertIn("0.400", rendered)
        self.assertIn("креативная", rendered)
        self.assertIn("№5", rendered)
        self.assertIn("№2", rendered)

    def test_skipped_hidden_uses_stored_bundle_without_overwriting_masks(self) -> None:
        pub_sample = _make_sample_tournament(12770, hidden_masks=False)
        api_pub = FakeApiClient(tournaments={12770: pub_sample})
        etl_store = MemoryStore()
        bot_store = MemoryBotStore()
        svc_pub = ChgkBotService(_make_bot_settings(write_sql=True), api_client=api_pub, etl_store=etl_store, bot_store=bot_store)
        first = svc_pub.analyze_tournament(12770, 100)
        assert first.report is not None and first.report.has_mask
        bot_store.bundles[12770] = etl_store.writes[-1]

        hid_sample = _make_sample_tournament(12770, hidden_masks=True)
        api_hid = FakeApiClient(tournaments={12770: hid_sample})
        svc_hid = ChgkBotService(_make_bot_settings(write_sql=True), api_client=api_hid, etl_store=etl_store, bot_store=bot_store)
        second = svc_hid.analyze_tournament(12770, 100)

        self.assertFalse(second.sql_updated)
        self.assertTrue(second.used_cached_sql_masks)
        assert second.report is not None
        self.assertTrue(second.report.has_mask)
        self.assertAlmostEqual(second.report.c_star or 0.0, 0.4)

    def test_sql_write_failure_still_returns_api_report(self) -> None:
        class FailingWriteStore(MemoryStore):
            def replace_tournament(self, bundle) -> None:
                raise RuntimeError("read-only transaction")

        sample = _make_sample_tournament(12770)
        api = FakeApiClient(tournaments={12770: sample})
        svc = ChgkBotService(
            _make_bot_settings(write_sql=True),
            api_client=api,
            etl_store=FailingWriteStore(),
            bot_store=MemoryBotStore(),
        )
        analysis = svc.analyze_tournament(12770, 100)
        self.assertFalse(analysis.sql_updated)
        self.assertTrue(analysis.team_participated)
        assert analysis.report is not None
        self.assertAlmostEqual(analysis.report.c_star or 0.0, 0.4)

    def test_tournament_404_raises_user_input_error(self) -> None:
        api = FakeApiClient(tournaments={})
        svc = ChgkBotService(
            _make_bot_settings(write_sql=False),
            api_client=api,
            etl_store=MemoryStore(),
            bot_store=MemoryBotStore(),
        )
        with self.assertRaises(UserInputError):
            svc.analyze_tournament(888888, 100)

    def test_non_participating_team_and_empty_history(self) -> None:
        sample = _make_sample_tournament(12770)
        api = FakeApiClient(tournaments={12770: sample})
        svc = ChgkBotService(
            _make_bot_settings(write_sql=True),
            api_client=api,
            etl_store=MemoryStore(),
            bot_store=MemoryBotStore(),
        )
        analysis = svc.analyze_tournament(12770, 999)
        self.assertFalse(analysis.team_participated)
        self.assertIsNone(analysis.report)

        empty_hist = build_history_report(999, [], fallback_team_name="Тест")
        text = format_history_report(empty_hist)
        self.assertIn("нет рейтингуемых игр", text)


if __name__ == "__main__":
    unittest.main()
