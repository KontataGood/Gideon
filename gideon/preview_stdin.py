"""Read one bounded Gideon v1 document from a pipe. No application startup."""

import json
import subprocess
import sys

from gideon.core.event import Event
from gideon.core.ingress_bridge import ProcessSignal
from gideon.core.preview_repository import PreviewRepository, SetEnabled
from gideon.core.rule_evaluation import EvaluationStatus, evaluate_current, evaluate_preview


def _summary(raw: bytes, *, single: bool) -> tuple[int, int]:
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
    return len(base.entries), possible


def _text(total: int, possible: int) -> str:
    return (
        "Только предпросмотр · синтетическое событие PROCESS_STARTED для demo.exe\n"
        f"Правил: {total}. Все выключены. Совпадений: 0.\n"
        f"Совпало бы при проверке по одному: {possible}. Черновик не изменён."
    )


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    if sys.argv[1:] == ["--help"]:
        print("python -B -S -m gideon.preview_stdin [--single] [--json]\n"
              "stdin: Gideon v1, UTF-8, EOF за 5 секунд. Набор до 8192 байт, "
              "--single: одно правило до 4096 байт.")
        return 0
    args = sys.argv[1:]
    machine = "--json" in args
    single = "--single" in args

    def fail(code: int, message: str) -> int:
        if machine:
            print(json.dumps({"version": 1, "status": "timeout" if code == 3 else "rejected"}))
        else:
            print(message, file=sys.stderr)
        return code

    try:
        if (len(args) != len(set(args)) or not set(args) <= {"--json", "--single"}
                or sys.stdin is None or sys.stdin.isatty()):
            return fail(2, "Нужен JSON Gideon v1 через stdin. Флаги: --single и --json.")
        # A pipe may never reach EOF. Only the fixed reader inherits stdin.
        limit = 4096 if single else 8192
        reader = subprocess.run(
            [sys.executable, "-I", "-S", "-B", "-c",
             f"import sys; sys.stdout.buffer.write(sys.stdin.buffer.read({limit + 1}))"],
            stdin=sys.stdin, capture_output=True, check=True, timeout=5,
        )
        total, possible = _summary(reader.stdout, single=single)
    except subprocess.TimeoutExpired:
        return fail(3, "Время чтения истекло.")
    except (ValueError, OSError, subprocess.SubprocessError):
        return fail(2, "Не удалось прочитать допустимый документ Gideon v1.")
    if machine:
        print(json.dumps({"version": 1, "status": "ok", "rules": total,
                          "matches": 0, "possible": possible}))
    else:
        print(_text(total, possible))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
