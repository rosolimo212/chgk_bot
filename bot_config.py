"""Load bot configuration from config.yaml with fallback to ../chgk_results."""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

import yaml

BOT_ROOT = Path(__file__).resolve().parent
DEFAULT_CHGK_RESULTS_DIR = BOT_ROOT.parent / "chgk_results"

if str(DEFAULT_CHGK_RESULTS_DIR) not in sys.path:
    sys.path.insert(0, str(DEFAULT_CHGK_RESULTS_DIR))

from config_load import Settings, load_settings  # noqa: E402


@dataclass(frozen=True)
class BotSettings:
    telegram_token: str
    admin_chat_id: int | None
    chgk_settings: Settings
    epics_threshold: float = 0.3
    history_games_limit: int = 30


def _build_db_url_from_dict(section: dict[str, Any]) -> str | None:
    host = section.get("host")
    user = section.get("user")
    database = section.get("database")
    if not (host and user and database):
        return None
    password = section.get("password") or ""
    port = section.get("port") or 5434
    sslmode = section.get("sslmode")
    auth = f"{quote_plus(str(user))}:{quote_plus(str(password))}" if password else quote_plus(str(user))
    url = f"postgresql://{auth}@{host}:{port}/{database}"
    if sslmode:
        url = f"{url}?sslmode={sslmode}"
    return url


def _default_chgk_settings(chgk_results_dir: Path) -> Settings | None:
    for filename in ("config.json", "config.example.json"):
        candidate = chgk_results_dir / filename
        if candidate.exists():
            try:
                return load_settings(candidate)
            except (OSError, ValueError):
                continue
    return None


def load_bot_settings(
    config_path: str | Path | None = None,
    *,
    chgk_results_dir: Path | None = None,
) -> BotSettings:
    resolved_config = Path(config_path) if config_path is not None else (BOT_ROOT / "config.yaml")
    if not resolved_config.exists():
        raise ValueError(f"Конфиг бота не найден: {resolved_config}")

    raw = yaml.safe_load(resolved_config.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("config.yaml должен содержать YAML-словарь")

    tg_section = raw.get("telegram_bot") or raw.get("telgram_test_bot") or {}
    if not isinstance(tg_section, dict):
        tg_section = {}
    telegram_token = str(tg_section.get("token") or raw.get("telegram_token") or "").strip()
    if not telegram_token:
        raise ValueError("В config.yaml не задан токен Telegram-бота (секция telegram_bot.token)")

    raw_admin = tg_section.get("admin_chat_id", raw.get("admin_chat_id"))
    admin_chat_id = int(raw_admin) if raw_admin is not None and str(raw_admin).strip() != "" else None

    results_dir = chgk_results_dir or DEFAULT_CHGK_RESULTS_DIR
    base = _default_chgk_settings(results_dir)

    chgk_section = raw.get("chgk") if isinstance(raw.get("chgk"), dict) else {}
    db_section = (
        raw.get("chgk_db")
        or raw.get("chgk_prod")
        or (chgk_section.get("postgres") if isinstance(chgk_section.get("postgres"), dict) else None)
    )
    dict_db_url = _build_db_url_from_dict(db_section) if isinstance(db_section, dict) else None

    api_base = str(
        chgk_section.get("api_base")
        or (base.api_base if base else "https://api.rating.chgk.info")
    ).rstrip("/")
    api_token = chgk_section.get("api_token") or (base.api_token if base else None)
    if isinstance(api_token, str):
        api_token = api_token.strip() or None

    database_url = (
        chgk_section.get("database_url")
        or raw.get("database_url")
        or dict_db_url
        or (base.database_url if base else None)
    )
    if isinstance(database_url, str):
        database_url = database_url.strip() or None

    if "write_sql" in chgk_section:
        write_sql = bool(chgk_section["write_sql"])
    elif base is not None and database_url is not None:
        write_sql = base.write_sql
    else:
        write_sql = False

    if write_sql and not database_url:
        raise ValueError("write_sql=true, но database_url не задан")

    delay = float(
        chgk_section.get(
            "request_delay_seconds",
            base.request_delay_seconds if base else 0.12,
        )
    )
    items_per_page = int(
        chgk_section.get(
            "items_per_page",
            base.items_per_page if base else 500,
        )
    )
    window_days = int(
        chgk_section.get(
            "window_days",
            base.window_days if base else 90,
        )
    )
    workers = int(
        chgk_section.get(
            "workers",
            base.workers if base else 1,
        )
    )

    epics_threshold = float(chgk_section.get("epics_threshold", 0.3))
    if not 0.0 < epics_threshold < 1.0:
        raise ValueError("epics_threshold должен быть в интервале (0; 1)")

    history_games_limit = int(chgk_section.get("history_games_limit", 30))
    if history_games_limit < 1:
        raise ValueError("history_games_limit должен быть >= 1")

    chgk_settings = Settings(
        write_sql=write_sql,
        window_days=window_days,
        workers=workers,
        request_delay_seconds=delay,
        items_per_page=items_per_page,
        api_base=api_base,
        api_token=api_token,
        database_url=database_url,
        config_path=resolved_config,
    )
    return BotSettings(
        telegram_token=telegram_token,
        admin_chat_id=admin_chat_id,
        chgk_settings=chgk_settings,
        epics_threshold=epics_threshold,
        history_games_limit=history_games_limit,
    )
