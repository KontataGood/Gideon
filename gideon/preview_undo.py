"""Undo one built-in toggle in memory. No history store or application startup."""

import sys

from gideon.core.event import Event
from gideon.core.ingress_bridge import ProcessSignal
from gideon.core.preview_repository import PreviewRepository, RevisionConflict, SetEnabled
from gideon.core.rule_evaluation import evaluate_current
from gideon.core.rule_preview import ProcessStartedPreview, encode_preview
from gideon.preview_demo import _BANNER, _RULE, _matches


_USAGE = "python -B -S -m gideon.preview_undo [--help]"


def _demo() -> str:
    rule = ProcessStartedPreview("Демо", "demo.exe", False)
    repo = PreviewRepository.draft_from_single(encode_preview(rule), entry_id=_RULE)
    event = Event(ProcessSignal.PROCESS_STARTED, {"process": rule.process})

    def row(label, snapshot):
        matches = _matches(evaluate_current(repo, snapshot, event))
        return f"{label} · ревизия {snapshot.revision} · совпадения: {matches}"

    base = repo.snapshot()
    original = repo.export_current(base)
    entry, = base.entries
    before = row("До правки", base)
    applied = repo.edit_selected(SetEnabled(entry.id, True), selected=base)
    enabled = row("После включения", applied)
    restored = repo.edit_selected(SetEnabled(entry.id, entry.preview.enabled), selected=applied)
    if repo.export_current(restored) != original:
        raise ValueError("Draft mismatch")
    return "\n".join((_BANNER, "Синтетическое событие PROCESS_STARTED для demo.exe",
                      before, enabled, row("После отмены", restored),
                      "Содержимое восстановлено. Отмена записана как новая ревизия в памяти."))


def main() -> int:
    if sys.argv[1:] == ["--help"]:
        print(_BANNER, _USAGE, "Включение и отмена одного демонстрационного правила.", sep="\n")
        return 0
    if sys.argv[1:]:
        print(_BANNER, "Недопустимые параметры.", _USAGE, sep="\n", file=sys.stderr)
        return 2
    try:
        report = _demo()
    except RevisionConflict:
        print("Черновик изменился. Более свежая правка не перезаписана.", file=sys.stderr)
        return 1
    except ValueError:
        print("Не удалось проверить черновик.", file=sys.stderr)
        return 1
    print(report)
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if not stream.isatty():
            stream.reconfigure(encoding="utf-8")
    raise SystemExit(main())
