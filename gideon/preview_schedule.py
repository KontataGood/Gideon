"""Fixed virtual timeline for the offline preview. No real clock or dispatch."""

import sys

from gideon.core.interval_preview import IntervalPreview, SessionPreview, preview_intervals


_MINUTE = 60_000_000_000
_BANNER = "Gideon | Только предпросмотр расписания. Действия не выполняются."
_USAGE = "python -B -S -m gideon.preview_schedule [--compare | --help]"


def _timeline() -> str:
    preview = SessionPreview(period_ns=5 * _MINUTE)
    lines = [_BANNER, "Виртуальное время в минутах. Интервал — 5 минут."]
    for base, ticks in ((0, (0, 5, 23, 23)), (41, (41, 45, 46))):
        if base:
            preview.restore()
            lines.append("Сброс. Прежнее расписание не возобновляется автоматически.")
        session = preview.begin(base_ns=base * _MINUTE)
        lines.append(f"Явный старт на минуте {base}.")
        for minute in ticks:
            sample = preview.advance(session, minute * _MINUTE)
            if sample.latest_ns is None:
                result = "новых отметок нет"
            else:
                result = f"отметка {sample.latest_ns // _MINUTE}"
                if sample.skipped:
                    result += f", пропущено без повтора — {sample.skipped}"
            lines.append(f"{minute:2} мин | {result}")
    return "\n".join(lines)


def _compare() -> str:
    periods = (5, 10)
    cursors = tuple(
        (slot, IntervalPreview(first_ns=period * _MINUTE, period_ns=period * _MINUTE))
        for slot, period in enumerate(periods)
    )
    skipped = [0, 0]
    lines = [_BANNER, "Общий старт на минуте 0. Время указано в минутах.",
             "Отсчёт | Каждые 5 мин | Каждые 10 мин"]
    for minute in (5, 12, 23, 23, 30):
        batch = preview_intervals(cursors, minute * _MINUTE, budget=len(periods))
        cursors = batch.cursors
        cells = ["—", "—"]
        for slot, sample in batch.issued:
            cells[slot] = str(sample.latest_ns // _MINUTE)
            skipped[slot] += sample.skipped
        lines.append(f"{minute:6} | {cells[0]:>12} | {cells[1]:>13}")
    lines.append("Число — последняя отметка, прочерк — новой отметки нет.")
    lines.append(f"Пропущено за 30 минут: интервал 5 мин — {skipped[0]}, "
                 f"интервал 10 мин — {skipped[1]}.")
    return "\n".join(lines)


def main() -> int:
    args = sys.argv[1:]
    if args == ["--help"]:
        print(_BANNER, _USAGE, "Встроенный пример без таймера и сохранения.",
              "--compare сравнивает интервалы 5 и 10 минут.", sep="\n")
        return 0
    if args and args != ["--compare"]:
        print(_BANNER, "Недопустимые параметры.", _USAGE, sep="\n", file=sys.stderr)
        return 2
    try:
        report = _compare() if args else _timeline()
    except (ValueError, RuntimeError):
        print(_BANNER, "Не удалось проверить расписание.", sep="\n", file=sys.stderr)
        return 1
    print(report)
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if not stream.isatty():
            stream.reconfigure(encoding="utf-8")
    raise SystemExit(main())
