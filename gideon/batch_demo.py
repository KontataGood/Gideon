"""Standalone, in-memory Gideon v1 batch walkthrough with built-in data only."""

import sys

from gideon.core.batch_review import review_import
from gideon.core.event import Event
from gideon.core.ingress_bridge import ProcessSignal
from gideon.core.preview_repository import PreviewRepository, RevisionConflict
from gideon.core.rule_evaluation import EvaluationStatus, evaluate_preview
from gideon.core.rule_preview import (
    PreviewEntry, ProcessStartedPreview, decode_preview_set, encode_preview_set,
)


def _summary(raw, event):
    entries = decode_preview_set(raw)
    result = evaluate_preview(raw, event)
    if result.status is not EvaluationStatus.EVALUATED:
        raise ValueError
    disabled = sum(not item.preview.enabled for item in entries)
    return f"правил {len(entries)}, выключено {disabled}, совпадений {len(result.matched_ids)}"


def _demo(apply: bool) -> str:
    event = Event(ProcessSignal.PROCESS_STARTED, {"process": "demo.exe"})
    existing = PreviewEntry("original", ProcessStartedPreview("Исходное", "demo.exe", True))
    batch = encode_preview_set((
        PreviewEntry("first", ProcessStartedPreview("Первое", "demo.exe", True)),
        PreviewEntry("second", ProcessStartedPreview("Второе", "other.exe", True)),
    ))
    seed = encode_preview_set((existing,))
    repo = PreviewRepository(seed)
    base = repo.snapshot()
    review = review_import(repo, batch, selected=base)
    entries = decode_preview_set(review.candidate)
    if (entries[:1] != base.entries or len(entries) != 3
            or any(item.preview.enabled for item in entries[1:])):
        raise ValueError
    before = _summary(seed, event)
    possible = _summary(review.candidate, event)
    current = review.apply(repo) if apply else base
    final = repo.export_current(current)
    if final != (review.candidate if apply else seed):
        raise ValueError
    return "\n".join((
        "Gideon | Только предпросмотр. Синтетический запуск demo.exe. Действий нет.",
        f"До импорта (ревизия {base.revision}): {before}.",
        f"При импорте: {possible}. Оба новых правила будут выключены.",
        "Пакет применён только в памяти." if apply else "Без изменений. Для пробы добавьте --apply.",
        f"Итог (ревизия {current.revision}): {_summary(final, event)}.",
        "При выходе черновик удаляется.",
    ))


def main() -> int:
    args = sys.argv[1:]
    if args == ["--help"]:
        print("python -B -S -m gideon.batch_demo [--apply]\n"
              "Сравнить встроенный пакет. --apply применяет его только в памяти.")
        return 0
    if args not in ([], ["--apply"]):
        print("Недопустимые параметры. См. --help.", file=sys.stderr)
        return 2
    try:
        report = _demo(bool(args))
    except (ValueError, RevisionConflict):
        print("Не удалось проверить пакет.", file=sys.stderr)
        return 1
    print(report)
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if not stream.isatty():
            stream.reconfigure(encoding="utf-8")
    raise SystemExit(main())
