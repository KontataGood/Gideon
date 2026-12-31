"""Fixed virtual timeline for the offline preview. No real clock or dispatch."""

import sys

from gideon.core.interval_preview import SessionPreview


_MINUTE = 60_000_000_000
_BANNER = "Gideon | Только предпросмотр расписания. Действия не выполняются."
_USAGE = "python -B -S -m gideon.preview_schedule [--help]"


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


def main() -> int:
    args = sys.argv[1:]
    if args == ["--help"]:
        print(_BANNER, _USAGE, "Встроенный пример без таймера и сохранения.", sep="\n")
        return 0
    if args:
        print(_BANNER, "Недопустимые параметры.", _USAGE, sep="\n", file=sys.stderr)
        return 2
    try:
        report = _timeline()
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
