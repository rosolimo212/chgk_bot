"""Telegram HTML message formatting for tournament reports and style summaries."""

from __future__ import annotations

import html

from analytics import HistoryStyleReport, QuestionAnomaly, TournamentTeamReport

MAX_ANOMALIES_SHOWN = 20


def _esc(value: object) -> str:
    return html.escape(str(value))


def _fmt_place(value: float | None) -> str:
    if value is None:
        return "н/д"
    if abs(value - round(value)) < 1e-6:
        return str(int(round(value)))
    return f"{value:.1f}"


def _fmt_float(value: float | None, digits: int = 3, *, signed: bool = False) -> str:
    if value is None:
        return "н/д"
    fmt = f"{'+' if signed else ''}.{digits}f"
    return format(value, fmt)


def _format_team_label(team_name: str | None, team_id: int, current_team_name: str | None = None) -> str:
    if team_name:
        base = f"«{_esc(team_name)}» (ID {team_id})"
        if current_team_name and current_team_name != team_name:
            base += f" [сейчас: «{_esc(current_team_name)}»]"
        return base
    return f"ID {team_id}"


def _format_anomalies(title: str, items: list[QuestionAnomaly]) -> list[str]:
    if not items:
        return [f"<b>{title}:</b> нет ярких аномалий"]
    lines = [f"<b>{title} ({len(items)}):</b>"]
    shown = items[:MAX_ANOMALIES_SHOWN]
    for item in shown:
        diff_pct = item.difficulty * 100.0
        prob_pct = item.probability * 100.0
        lines.append(f"• №{item.question_number} — взятие залом {diff_pct:.1f}%, ожидание {prob_pct:.1f}%")
    rest = len(items) - len(shown)
    if rest > 0:
        lines.append(f"<i>…и ещё {rest}</i>")
    return lines


def format_saved_team_badge(team_id: int, team_name: str | None) -> str:
    if team_name:
        return f"«{_esc(team_name)}» (ID {team_id})"
    return f"ID {team_id}"


def format_history_summary_line(history: HistoryStyleReport) -> str:
    if history.games_count == 0 or history.c_star_mean is None or history.style is None:
        return (
            f"<b>Стиль за последние {history.requested_limit} игр:</b> "
            "нет рейтингуемых игр с расчётом c* в базе"
        )
    return (
        f"<b>Стиль за последние {history.games_count} игр:</b> "
        f"<b>{_esc(history.style)}</b> "
        f"(средний c* = {history.c_star_mean:.3f})"
    )


def format_tournament_analysis(
    report: TournamentTeamReport,
    history: HistoryStyleReport | None = None,
    *,
    used_cached_sql_masks: bool = False,
) -> str:
    lines: list[str] = [
        f"<b>Турнир:</b> «{_esc(report.tournament_name)}» (ID {report.tournament_id})",
        f"<b>Команда:</b> {_format_team_label(report.team_name, report.team_id, report.current_team_name)}",
        "",
    ]

    if used_cached_sql_masks:
        lines.append("<i>Примечание: API скрывает маски, использованы сохранённые данные из БД.</i>")

    pos_str = _fmt_place(report.position)
    if report.predicted_position is not None:
        pos_str += f" (прогноз: {_fmt_place(report.predicted_position)})"
    lines.append(f"<b>Место:</b> {pos_str}")

    if report.has_mask and report.taken_count is not None:
        lines.append(f"<b>Взято вопросов:</b> {report.taken_count} из {report.active_questions_count}")

    if report.potential is not None:
        lines.append(
            f"<b>Средняя сложность взятых (potential):</b> "
            f"{report.potential:.3f} ({report.potential * 100.0:.1f}%)"
        )
    else:
        lines.append("<b>Средняя сложность взятых (potential):</b> н/д")

    lines.append(
        f"<b>Базовый балл (b):</b> {_fmt_float(report.b, 1)} | "
        f"<b>Бонус (d):</b> {_fmt_float(report.d, 1, signed=True)}"
    )

    if report.c_star is not None and report.style is not None:
        lines.append(f"<b>Метрика c*:</b> {report.c_star:.3f}")
        lines.append(f"<b>Стиль на турнире:</b> <b>{_esc(report.style)}</b>")
    else:
        lines.append("<b>Метрика c*:</b> н/д")
        lines.append("<b>Стиль на турнире:</b> не определён (нет разброса или масок)")

    if history is not None:
        lines.append(format_history_summary_line(history))

    lines.append("")
    if not report.has_mask:
        lines.append(
            "<i>Повопросные результаты (маски) этого турнира пока скрыты или не опубликованы — "
            "расчёт потенциала, c*, эпиков и фейлов недоступен.</i>"
        )
    else:
        lines.extend(_format_anomalies("Эпики — сложные взятые", report.epics))
        lines.append("")
        lines.extend(_format_anomalies("Фейлы — простые невзятые", report.fails))
        if report.used_rg_fallback:
            lines.append("")
            lines.append("<i>Для турнира не задан рейтинг rg, ожидание оценено по доле взятий залом.</i>")

    return "\n".join(lines)


def format_history_report(history: HistoryStyleReport) -> str:
    header = f"<b>Команда:</b> {_format_team_label(history.team_name, history.team_id)}"
    if history.games_count == 0 or history.c_star_mean is None or history.style is None:
        return "\n".join(
            [
                header,
                "",
                "В базе пока нет рейтингуемых игр команды с рассчитанной метрикой <b>c*</b>.",
                "<i>Примечание: база обновляется с лагом до недели, а также пополняется при разборе конкретных турниров через бота.</i>",
            ]
        )

    period = ""
    if history.date_from and history.date_to:
        period = (
            f" ({history.date_from})"
            if history.date_from == history.date_to
            else f" ({history.date_from} — {history.date_to})"
        )

    lines = [
        header,
        f"<b>Дистанция:</b> последние {history.games_count} рейтингуемых игр{period}",
        "",
        f"<b>Средний c*:</b> {history.c_star_mean:.3f}",
        f"<b>Стиль команды:</b> <b>{_esc(history.style)}</b>",
        f"<b>Средняя сложность взятых (potential):</b> {_fmt_float(history.potential_mean, 3)}",
        f"<b>Средний b:</b> {_fmt_float(history.b_mean, 1)} | "
        f"<b>Средний d:</b> {_fmt_float(history.d_mean, 1, signed=True)}",
        "",
        "<i>Шкала стиля по c*: [0; 0.16] — техничная, (0.16; 0.20) — средняя, [0.20; 1] — креативная.</i>",
    ]
    return "\n".join(lines)


def format_help_message() -> str:
    return "\n".join(
        [
            "<b>Что умеет бот:</b>",
            "• Запоминает вашу команду (по ID или ссылке с rating.chgk.info).",
            "• Разбирает любой турнир по свежему API рейтинга (и сразу сохраняет расчёт в базу):",
            "  — взятые вопросы, место и предсказанную позицию;",
            "  — среднюю сложность взятых вопросов (<b>potential</b>), базовый балл <b>b</b>, бонус <b>d</b> и метрику <b>c*</b>;",
            "  — стиль команды на турнире и на дистанции последних 30 рейтингуемых игр;",
            "  — <b>эпики</b> (сложные взятые) и <b>фейлы</b> (простые невзятые).",
            "",
            "<b>Пороги стиля по c*:</b>",
            "• <code>[0; 0.16]</code> — техничная",
            "• <code>(0.16; 0.20)</code> — средняя",
            "• <code>[0.20; 1]</code> — креативная",
            "",
            "<b>Команды:</b>",
            "/start — главное меню",
            "/team — указать или сменить команду (можно сразу <code>/team 78030</code>)",
            "/help — эта справка",
        ]
    )
