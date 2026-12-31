"""Standalone preview of one built-in rule. No application startup or persistence."""

import sys

from gideon.core.event import Event
from gideon.core.ingress_bridge import ProcessSignal
from gideon.core.preview_repository import PreviewRepository, RevisionConflict, SetEnabled
from gideon.core.rule_evaluation import EvaluationStatus, evaluate_current, evaluate_preview
from gideon.core.rule_preview import ProcessStartedPreview, encode_preview


_BANNER = "Gideon | Только предпросмотр. Действия не выполняются."
_USAGE = "python -B -S -m gideon.preview_demo [--apply | --help]"
_RULE = "demo-start"


def _matches(result) -> str:
    if result.status is not EvaluationStatus.EVALUATED:
        raise ValueError("Invalid preview")
    if result.matched_ids == ():
        return "нет"
    if result.matched_ids == (_RULE,):
        return _RULE
    raise ValueError("Unexpected rule")


def _demo(apply: bool) -> str:
    rule = ProcessStartedPreview("Демо", "demo.exe", False)
    repo = PreviewRepository.draft_from_single(encode_preview(rule), entry_id=_RULE)
    event = Event(ProcessSignal.PROCESS_STARTED, {"process": "demo.exe"})
    base = repo.snapshot()
    change = SetEnabled(_RULE, True)
    before = _matches(evaluate_current(repo, base, event))
    candidate = repo.preview_edit(change, selected=base)
    after = _matches(evaluate_preview(candidate, event))

    selected = repo.edit_selected(change, selected=base) if apply else base
    current = _matches(evaluate_current(repo, selected, event))
    if apply and repo.export_current(selected) != candidate:
        raise ValueError("Unexpected draft")
    decision = ("Правка применена только в памяти." if apply else
                "Черновик не изменён. Для пробного применения добавьте --apply.")
    return "\n".join((
        _BANNER,
        "Синтетическое событие PROCESS_STARTED для demo.exe",
        "Правило demo-start · выключено → включено",
        f"Совпадения до правки: {before}",
        f"Совпадения при включении: {after}",
        decision,
        f"Итоговая ревизия: {selected.revision}. Совпадения: {current}.",
        "При выходе черновик удаляется.",
    ))


def main() -> int:
    args = sys.argv[1:]
    if args == ["--help"]:
        print(_BANNER, _USAGE, "Без параметров — сравнение. --apply меняет только черновик в памяти.",
              sep="\n")
        return 0
    if args not in ([], ["--apply"]):
        print(_BANNER, "Недопустимые параметры.", _USAGE, sep="\n", file=sys.stderr)
        return 2
    try:
        report = _demo(bool(args))
    except (ValueError, RevisionConflict):
        print(_BANNER, "Не удалось проверить черновик.", sep="\n", file=sys.stderr)
        return 1
    print(report)
    return 0


if __name__ == "__main__":
    # Keep redirected output readable on Windows, including legacy code pages.
    for stream in (sys.stdout, sys.stderr):
        if not stream.isatty():
            stream.reconfigure(encoding="utf-8")
    raise SystemExit(main())
