import logging

from dotenv import load_dotenv

from gideon.core.assistant import Gideon
from gideon.tools.executor import ToolPermissionDenied
from gideon.tools.limits import ToolLimitError


logger = logging.getLogger("gideon")


def main() -> int:
    load_dotenv()
    gideon = None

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

            try:
                response = gideon.agent.process(user_input)
                print(f"Gideon: {response}\n")
            except ToolLimitError:
                print("Gideon: Превышен лимит вычислений или размера запроса.")
            except ToolPermissionDenied:
                print("Gideon: Действие не подтверждено. Выполнение отменено.")
            except Exception:
                logger.exception("Failed to process user request.")
                print("Gideon: Произошла ошибка при обработке запроса. Подробности записаны в журнал.")
    except KeyboardInterrupt:
        print()
    except Exception:
        logger.exception("Gideon failed to start or run.")
        return 1
    finally:
        if gideon is not None:
            gideon.stop()

    return 0


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    raise SystemExit(main())
