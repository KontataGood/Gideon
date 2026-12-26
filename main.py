import logging

from dotenv import load_dotenv

from gideon.core.assistant import Gideon


_MESSAGES = {
    "cancelled": "Запрос отменён.",
    "deadline": "Время ожидания истекло.",
    "provider_timeout": "Модель не ответила вовремя.",
    "provider_failure": "Ошибка обращения к модели.",
    "limit": "Превышен лимит вычислений или размера запроса.",
    "denied": "Действие не подтверждено. Выполнение отменено.",
    "tool_error": "Ошибка инструмента.",
}


logger = logging.getLogger("gideon")


def main() -> int:
    load_dotenv()
    gideon = None
    exit_code = 0

    try:
        gideon = Gideon()
        gideon.start()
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

            logger.warning("Request stopped: %s (%s)", outcome.reason, outcome.status)
            print("Gideon:", _MESSAGES.get(outcome.reason, "Ошибка обработки запроса."))
            if outcome.completed or outcome.uncertain:
                print(f"Завершено вызовов: {outcome.completed}. "
                      f"Неизвестен результат: {outcome.uncertain}. "
                      "Проверьте действия перед повтором.")
    except KeyboardInterrupt:
        print()
    except Exception:
        logger.exception("Gideon failed to start or run.")
        exit_code = 1
    finally:
        if gideon is not None:
            try:
                gideon.stop()
            except Exception:
                logger.exception("Gideon failed to stop.")
                exit_code = 1

    return exit_code


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    raise SystemExit(main())
