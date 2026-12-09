"""Telegram bot entrypoint and aiogram handlers for ChGK analytics."""

from __future__ import annotations

import asyncio
import html
import logging
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import KeyboardButton, Message, ReplyKeyboardMarkup

from analytics import parse_entity_id
from bot_config import load_bot_settings
from bot_store import SavedUserTeam
from formatting import (
    format_help_message,
    format_history_report,
    format_saved_team_badge,
    format_tournament_analysis,
)
from service import ChgkBotService, ServiceDataError, UserInputError

log = logging.getLogger(__name__)

BTN_ANALYZE_TOURNAMENT = "Разобрать турнир"
BTN_STYLE_HISTORY = "Стиль за 30 игр"
BTN_CHANGE_TEAM = "Сменить команду"
BTN_SET_TEAM = "Указать команду"
MENU_BUTTONS = {BTN_ANALYZE_TOURNAMENT, BTN_STYLE_HISTORY, BTN_CHANGE_TEAM, BTN_SET_TEAM}


class BotStates(StatesGroup):
    waiting_for_team = State()
    waiting_for_tournament = State()


def build_main_keyboard(*, has_team: bool) -> ReplyKeyboardMarkup:
    team_btn = BTN_CHANGE_TEAM if has_team else BTN_SET_TEAM
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_ANALYZE_TOURNAMENT), KeyboardButton(text=BTN_STYLE_HISTORY)],
            [KeyboardButton(text=team_btn)],
        ],
        resize_keyboard=True,
    )


def create_router(service: ChgkBotService) -> Router:
    router = Router()

    async def _fetch_saved_team(message: Message) -> SavedUserTeam | None:
        if message.from_user is None:
            return None
        return await asyncio.to_thread(service.get_saved_team, message.from_user.id)

    async def _run_and_reply_history(message: Message, saved: SavedUserTeam) -> None:
        kb = build_main_keyboard(has_team=True)
        try:
            history = await asyncio.to_thread(
                service.get_team_history_report,
                saved.team_id,
                fallback_team_name=saved.team_name,
            )
        except ServiceDataError as exc:
            await message.answer(html.escape(str(exc)), reply_markup=kb)
            return
        await message.answer(format_history_report(history), reply_markup=kb)

    async def _safe_delete(msg: Message) -> None:
        try:
            await msg.delete()
        except Exception:
            pass

    async def _run_and_reply_tournament(
        message: Message,
        raw_tournament: str,
        saved: SavedUserTeam,
        state: FSMContext,
    ) -> None:
        kb = build_main_keyboard(has_team=True)
        status_msg = await message.answer("Загружаю результаты турнира и считаю метрики…")
        try:
            result = await asyncio.to_thread(
                service.analyze_tournament,
                raw_tournament,
                saved.team_id,
                fallback_team_name=saved.team_name,
            )
        except UserInputError as exc:
            await _safe_delete(status_msg)
            await message.answer(str(exc), reply_markup=kb)
            return
        except ServiceDataError as exc:
            await _safe_delete(status_msg)
            await message.answer(html.escape(str(exc)), reply_markup=kb)
            return

        await _safe_delete(status_msg)
        await state.clear()

        if not result.team_participated or result.report is None:
            badge = format_saved_team_badge(saved.team_id, saved.team_name)
            await message.answer(
                f"Команда {badge} не принимала участия в турнире "
                f"«{html.escape(result.tournament_name)}» (ID {result.tournament_id}).\n\n"
                "Проверьте ID турнира или смените команду кнопкой «Сменить команду».",
                reply_markup=kb,
            )
            return

        text = format_tournament_analysis(
            result.report,
            result.history,
            used_cached_sql_masks=result.used_cached_sql_masks,
        )
        await message.answer(text, reply_markup=kb)

    @router.message(CommandStart())
    async def cmd_start(message: Message, state: FSMContext) -> None:
        await state.clear()
        saved = await _fetch_saved_team(message)
        kb = build_main_keyboard(has_team=saved is not None)
        if saved is not None:
            badge = format_saved_team_badge(saved.team_id, saved.team_name)
            await message.answer(
                f"Привет! Ваша сохранённая команда: <b>{badge}</b>.\n\n"
                "Выберите действие в меню или сразу пришлите ID / ссылку на турнир.",
                reply_markup=kb,
            )
        else:
            await state.set_state(BotStates.waiting_for_team)
            await message.answer(
                "Привет! Я анализирую результаты и игровой стиль команд ЧГК.\n\n"
                "Отправьте ID вашей команды или ссылку на неё на сайте рейтинга "
                "(например, <code>78030</code> или <code>https://rating.chgk.info/teams/78030</code>) — "
                "я запомню её, чтобы не спрашивать каждый раз.",
                reply_markup=kb,
            )

    @router.message(Command("help"))
    async def cmd_help(message: Message) -> None:
        saved = await _fetch_saved_team(message)
        await message.answer(
            format_help_message(),
            reply_markup=build_main_keyboard(has_team=saved is not None),
        )

    @router.message(Command("team"))
    async def cmd_team(message: Message, command: CommandObject, state: FSMContext) -> None:
        if command.args and message.from_user is not None:
            try:
                saved = await asyncio.to_thread(
                    service.resolve_and_save_team,
                    message.from_user.id,
                    command.args,
                    chat_id=message.chat.id,
                    username=message.from_user.username,
                )
            except (UserInputError, ServiceDataError) as exc:
                existing = await _fetch_saved_team(message)
                await message.answer(
                    str(exc),
                    reply_markup=build_main_keyboard(has_team=existing is not None),
                )
                return

            await state.clear()
            badge = format_saved_team_badge(saved.team_id, saved.team_name)
            await message.answer(
                f"Команда сохранена: <b>{badge}</b>.",
                reply_markup=build_main_keyboard(has_team=True),
            )
            return

        saved = await _fetch_saved_team(message)
        current_note = ""
        if saved is not None:
            badge = format_saved_team_badge(saved.team_id, saved.team_name)
            current_note = f"Сейчас выбрана команда: <b>{badge}</b>.\n"
        await state.set_state(BotStates.waiting_for_team)
        await state.update_data(pending_action=None)
        await message.answer(
            f"{current_note}Отправьте ID команды или ссылку с rating.chgk.info:",
            reply_markup=build_main_keyboard(has_team=saved is not None),
        )

    @router.message(F.text.in_({BTN_CHANGE_TEAM, BTN_SET_TEAM}))
    async def btn_change_team(message: Message, state: FSMContext) -> None:
        saved = await _fetch_saved_team(message)
        current_note = ""
        if saved is not None:
            badge = format_saved_team_badge(saved.team_id, saved.team_name)
            current_note = f"Текущая команда: <b>{badge}</b>.\n"
        await state.set_state(BotStates.waiting_for_team)
        await state.update_data(pending_action=None)
        await message.answer(
            f"{current_note}Введите новый ID команды или ссылку вида "
            "<code>https://rating.chgk.info/teams/78030</code>:",
            reply_markup=build_main_keyboard(has_team=saved is not None),
        )

    @router.message(F.text == BTN_ANALYZE_TOURNAMENT)
    async def btn_analyze_tournament(message: Message, state: FSMContext) -> None:
        saved = await _fetch_saved_team(message)
        if saved is None:
            await state.set_state(BotStates.waiting_for_team)
            await state.update_data(pending_action="tournament")
            await message.answer(
                "Сначала укажите вашу команду — я запомню её. "
                "Отправьте ID команды или ссылку с rating.chgk.info:",
                reply_markup=build_main_keyboard(has_team=False),
            )
            return

        badge = format_saved_team_badge(saved.team_id, saved.team_name)
        await state.set_state(BotStates.waiting_for_tournament)
        await message.answer(
            f"Команда: <b>{badge}</b>.\n"
            "Отправьте ID турнира или ссылку (например, <code>12770</code> или "
            "<code>https://rating.chgk.info/tournament/12770</code>):",
            reply_markup=build_main_keyboard(has_team=True),
        )

    @router.message(F.text == BTN_STYLE_HISTORY)
    async def btn_style_history(message: Message, state: FSMContext) -> None:
        await state.clear()
        saved = await _fetch_saved_team(message)
        if saved is None:
            await state.set_state(BotStates.waiting_for_team)
            await state.update_data(pending_action="history")
            await message.answer(
                "Сначала укажите вашу команду — я запомню её. "
                "Отправьте ID команды или ссылку с rating.chgk.info:",
                reply_markup=build_main_keyboard(has_team=False),
            )
            return
        await _run_and_reply_history(message, saved)

    @router.message(BotStates.waiting_for_team, F.text)
    async def process_team_input(message: Message, state: FSMContext) -> None:
        if message.from_user is None or message.text is None:
            return
        data = await state.get_data()
        pending_action = data.get("pending_action")

        try:
            saved = await asyncio.to_thread(
                service.resolve_and_save_team,
                message.from_user.id,
                message.text,
                chat_id=message.chat.id,
                username=message.from_user.username,
            )
        except (UserInputError, ServiceDataError) as exc:
            existing = await _fetch_saved_team(message)
            await message.answer(
                str(exc),
                reply_markup=build_main_keyboard(has_team=existing is not None),
            )
            return

        badge = format_saved_team_badge(saved.team_id, saved.team_name)
        kb = build_main_keyboard(has_team=True)

        if pending_action == "tournament":
            await state.set_state(BotStates.waiting_for_tournament)
            await state.update_data(pending_action=None)
            await message.answer(
                f"Команда сохранена: <b>{badge}</b>.\n"
                "Теперь отправьте ID турнира или ссылку на него:",
                reply_markup=kb,
            )
            return

        if pending_action == "history":
            await state.clear()
            await message.answer(f"Команда сохранена: <b>{badge}</b>.", reply_markup=kb)
            await _run_and_reply_history(message, saved)
            return

        await state.clear()
        await message.answer(
            f"Команда сохранена: <b>{badge}</b>.\n"
            "Теперь можно разобрать турнир (пришлите ID турнира или нажмите кнопку) "
            "или посмотреть стиль за 30 игр.",
            reply_markup=kb,
        )

    @router.message(BotStates.waiting_for_tournament, F.text)
    async def process_tournament_input(message: Message, state: FSMContext) -> None:
        if message.text is None:
            return
        saved = await _fetch_saved_team(message)
        if saved is None:
            await state.set_state(BotStates.waiting_for_team)
            await state.update_data(pending_action="tournament")
            await message.answer(
                "Сначала укажите ID вашей команды:",
                reply_markup=build_main_keyboard(has_team=False),
            )
            return
        await _run_and_reply_tournament(message, message.text, saved, state)

    @router.message(F.text)
    async def fallback_text_handler(message: Message, state: FSMContext) -> None:
        if message.text is None or message.from_user is None:
            return
        text = message.text.strip()

        # If user explicitly pasted a team URL outside state, update their saved team.
        if "rating.chgk." in text.lower() and "/team" in text.lower():
            if parse_entity_id(text, "team") is not None:
                await state.set_state(BotStates.waiting_for_team)
                await state.update_data(pending_action=None)
                await process_team_input(message, state)
                return

        saved = await _fetch_saved_team(message)
        # If user has a saved team and sent a tournament ID or URL directly, analyze it right away!
        if saved is not None and parse_entity_id(text, "tournament") is not None:
            await _run_and_reply_tournament(message, text, saved, state)
            return

        if saved is None and parse_entity_id(text, "team") is not None:
            await state.set_state(BotStates.waiting_for_team)
            await state.update_data(pending_action=None)
            await process_team_input(message, state)
            return

        await message.answer(
            "Выберите действие на клавиатуре ниже или используйте /help.",
            reply_markup=build_main_keyboard(has_team=saved is not None),
        )

    return router


async def run_bot(config_path: str | Path | None = None) -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    settings = load_bot_settings(config_path)
    service = ChgkBotService(settings)
    await asyncio.to_thread(service.init_storage)

    bot = Bot(
        token=settings.telegram_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(create_router(service))

    if settings.admin_chat_id is not None:
        try:
            await bot.send_message(settings.admin_chat_id, "Бот запущен.")
        except Exception as exc:
            log.warning("Не удалось отправить стартовое сообщение админу: %s", exc)

    try:
        await dp.start_polling(bot)
    finally:
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(run_bot())
