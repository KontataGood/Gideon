import logging

from dotenv import load_dotenv

from gideon.core.assistant import Gideon
from gideon.core.diagnostics import Failure, lifecycle_failure


_MESSAGES = {
    "busy": "Диалог или исполнитель занят. Запрос не повторялся.",
    "cancelled": "Запрос отменён.",
    "deadline": "Время ожидания истекло.",
    "provider_timeout": "Модель не ответила вовремя.",
    "provider_failure": "Ошибка обращения к модели.",
    "limit": "Превышен лимит вычислений или размера запроса.",
    "denied": "Действие не подтверждено. Выполнение отменено.",
    "tool_error": "Ошибка инструмента.",
}


def main() -> int:
    phase = Failure.START
    gideon = None
    exit_code = 0

    try:
        load_dotenv()
        gideon = Gideon()
        gideon.start()
        phase = Failure.RUN
        print("\nType 'exit' or 'quit' to stop.\n")

        while gideon.running:
            try:
                user_input = input("You: ").strip()
            except EOFError:
                break

            if not user_input:
                continue
            if user_input.lower() in {"exit", "quit"}:
                break

            response, outcome = gideon.agent.process_result(user_input)
            if outcome.status == "success":
                print(f"Gideon: {response}\n")
                continue

            print("Gideon:", _MESSAGES.get(outcome.reason, "Ошибка обработки запроса."))
            if outcome.completed or outcome.uncertain:
                print(f"Завершено вызовов: {outcome.completed}. "
                      f"Неизвестен результат: {outcome.uncertain}. "
                      "Проверьте действия перед повтором.")
    except KeyboardInterrupt:
        print()
    except Exception:
        lifecycle_failure(phase)
        exit_code = 1
    finally:
        if gideon is not None:
            try:
                gideon.stop()
            except Exception:
                lifecycle_failure(Failure.STOP)
                exit_code = 1

    return exit_code


if __name__ == "__main__":
    diagnostics = logging.getLogger("gideon.diagnostics")
    diagnostics.setLevel(logging.INFO)
    diagnostics.addHandler(logging.StreamHandler())
    diagnostics.propagate = False
    raise SystemExit(main())
