"""One synthetic import, review and rollback. No application startup."""

import sys

from gideon.core.batch_review import review_import
from gideon.core.event import Event
from gideon.core.ingress_bridge import ProcessSignal
from gideon.core.preview_repository import PreviewRepository, RevisionConflict, SetEnabled
from gideon.core.rule_evaluation import EvaluationStatus, evaluate_current
from gideon.core.rule_preview import PreviewEntry, ProcessStartedPreview, encode_preview_set
from gideon.core.toggle_review import review_toggles


def _run(apply: bool) -> str:
    event = Event(ProcessSignal.PROCESS_STARTED, {"process": "demo.exe"})
    rule = ProcessStartedPreview("Пример", "demo.exe", True)
    seed = encode_preview_set((PreviewEntry("original", rule),))
    batch = encode_preview_set((PreviewEntry("first", rule), PreviewEntry("second", rule)))
    repo = PreviewRepository(seed)
    lines = ["Gideon · Только в памяти. Событие demo.exe вымышленное, действий нет."]

    def record(label, snapshot, expected):
        result = evaluate_current(repo, snapshot, event)
        if result.status is not EvaluationStatus.EVALUATED or result.matched_ids != expected:
            raise ValueError
        lines.append(f"{snapshot.revision} · {label} · совпадения: {', '.join(expected)}")

    base = repo.snapshot()
    record("Начало", base, ("original",))
    imported = review_import(repo, batch, selected=base).apply(repo)
    saved = repo.export_current(imported)
    if len(imported.entries) != 3 or any(item.preview.enabled for item in imported.entries[1:]):
        raise ValueError
    record("Импорт двух выключенных правил", imported, ("original",))
    changes = (SetEnabled("original", False), SetEnabled("first", True))
    review = review_toggles(repo, changes, event, selected=imported)
    if review.before.matched_ids != ("original",) or review.after.matched_ids != ("first",):
        raise ValueError
    lines.append("План · выключить original, включить first. Прогноз: first.")
    if apply:
        applied = review.confirm(changes)
        record("Применено", applied.snapshot, review.after.matched_ids)
        restored = applied.undo()
        label = "Правки отменены"
    else:
        if not review.cancel():
            raise RevisionConflict
        restored = imported
        label = "Выбор отменён без применения"
    if repo.export_current(restored) != saved:
        raise ValueError
    record(label, restored, review.before.matched_ids)
    # A separate CAS restores the seed only after exact post-import verification.
    final = repo.replace(seed, expected_revision=restored.revision)
    if repo.export_current(final) != seed:
        raise ValueError
    record("Исходный набор восстановлен", final, ("original",))
    return "\n".join(lines)


def main() -> int:
    args = sys.argv[1:]
    if args == ["--help"]:
        print("python -B -S -m gideon.rule_workflow [--apply]\n"
              "Без флага выбор отменяется. --apply применяет и отменяет правки в памяти.")
        return 0
    if args not in ([], ["--apply"]):
        print("Недопустимые параметры. См. --help.", file=sys.stderr)
        return 2
    try:
        report = _run(bool(args))
    except (ValueError, RevisionConflict):
        print("Проверка прервана. Итог не подтверждён.", file=sys.stderr)
        return 1
    print(report)
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if not stream.isatty():
            stream.reconfigure(encoding="utf-8")
    raise SystemExit(main())
