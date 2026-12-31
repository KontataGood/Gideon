"""Read one bounded Gideon v1 document from a pipe. No application startup."""

import subprocess
import sys

from gideon.core.event import Event
from gideon.core.ingress_bridge import ProcessSignal
from gideon.core.preview_repository import PreviewRepository, SetEnabled
from gideon.core.rule_evaluation import EvaluationStatus, evaluate_current, evaluate_preview


def _summary(raw: bytes, *, single: bool) -> str:
    repo = (PreviewRepository.draft_from_single(raw, entry_id="single") if single
            else PreviewRepository.draft_from_set(raw))
    base = repo.snapshot()
    event = Event(ProcessSignal.PROCESS_STARTED, {"process": "demo.exe"})
    current = evaluate_current(repo, base, event)
    if (current.status is not EvaluationStatus.EVALUATED or current.matched_ids
            or any(entry.preview.enabled for entry in base.entries)):
        raise ValueError
    possible = 0
    for entry in base.entries:
        candidate = repo.preview_edit(SetEnabled(entry.id, True), selected=base)
        result = evaluate_preview(candidate, event)
        if result.status is not EvaluationStatus.EVALUATED:
            raise ValueError
        possible += len(result.matched_ids)
    return (
        "Только предпросмотр · синтетическое событие PROCESS_STARTED для demo.exe\n"
        f"Правил: {len(base.entries)}. Все выключены. Совпадений: 0.\n"
        f"Совпало бы при проверке по одному: {possible}. Черновик не изменён."
    )


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    if sys.argv[1:] == ["--help"]:
        print("python -B -S -m gideon.preview_stdin [--single]\n"
              "stdin: Gideon v1, UTF-8, EOF за 5 секунд. Набор до 8192 байт, "
              "--single: одно правило до 4096 байт.")
        return 0
    single = sys.argv[1:] == ["--single"]
    if (sys.argv[1:] and not single) or sys.stdin is None or sys.stdin.isatty():
        print("Нужен JSON Gideon v1 через stdin. Допустим только флаг --single.", file=sys.stderr)
        return 2
    try:
        # A pipe may never reach EOF. Only the fixed reader inherits stdin.
        limit = 4096 if single else 8192
        reader = subprocess.run(
            [sys.executable, "-I", "-S", "-B", "-c",
             f"import sys; sys.stdout.buffer.write(sys.stdin.buffer.read({limit + 1}))"],
            stdin=sys.stdin, capture_output=True, check=True, timeout=5,
        )
        summary = _summary(reader.stdout, single=single)
    except subprocess.TimeoutExpired:
        print("Время чтения истекло.", file=sys.stderr)
        return 3
    except (ValueError, OSError, subprocess.SubprocessError):
        print("Не удалось прочитать допустимый документ Gideon v1.", file=sys.stderr)
        return 2
    print(summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
