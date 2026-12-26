# Стратегия проверки

Полный набор описан в [инструкции](DEVELOPMENT.md). Для проверки входа используйте python -m pytest -q tests/test_assistant.py::test_cli_routes_with_fake_platform_and_ai. Тест вызывает main.main, подменяет dotenv, ввод, конфигурацию, AI и платформу. Настоящие Agent, RequestRouter и ToolExecutor проходят через вычисление, запуск фиктивного приложения, URL, диалог и выход.

В отдельном клоне Autom Task из его корня можно повторить проверку без запуска наблюдения.

```python
from app.core.event import Event
from app.core.event_bus import EventBus
from app.core.event_type import EventType

bus = EventBus()
seen = []
event = Event(EventType.PROCESS_STARTED, "fake")
def handler(event):
    seen.append("typed")

bus.subscribe(event.type, handler)
bus.subscribe_all(lambda event: seen.append("global"))
bus.publish(event)
bus.unsubscribe(event.type, handler)
bus.publish(event)
assert seen == ["typed", "global", "global"]
```

Следующий слой — тесты отказа до вызова платформы. Реальные интеграции и системные действия не входят в этот прогон.

## Граница инструментов

Запуск из корня — python -m pytest -q tests/test_tool_boundary.py tests/test_assistant.py. Тесты используют фиктивную платформу. Один проход main.main проверяет разрешённые точные параметры для Fake и example.invalid. Другой проверяет отказ без функции согласия, продолжение обработки и выход. Дополнительно проверяются поздние ошибки пакета, отсутствие событий до допуска, изоляция аргументов, подмена имени calculator и старый интерфейс исполнителя. Тесты событий DummyTool и FailingTool явно разрешают только эти тестовые инструменты.

## Лимиты и CI

Из корня выполните python -m pytest -q tests/test_limits.py для граничных проверок. Проверяем отказ до вычисления степени, копирования запроса и запроса разрешений, а также продолжение CLI. Тесты не выделяют заведомо большие объёмы памяти.

.github/workflows/pytest.yml запускает полный набор на Python 3.12 с PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 на pull_request и при push в main или security/resource-limits. Права на содержимое только для чтения. Установка зависимостей использует сеть. Тесты не требуют ключей, работающих моделей или управления процессами ОС.

## Локальные разрешения

python -m pytest -q tests/test_permissions.py tests/test_permission_execution.py проверяет домен на подставных часах и связку Gideon → Agent → ToolExecutor на fake platform. Проверяются неверные области и сроки, точная граница истечения, отзыв и замена при подтверждении, копирование решения, разделение AI и прямого ввода, подмена аргументов и отзыв между действиями. Полный набор дополнительно проверяет штатный CLI без менеджера.

## Журнал

python -m pytest -q tests/test_journal.py проверяет вытеснение, очистку, экспорт, отсутствие чувствительных строк, отзыв после допуска и остановку пакета при ошибке записи. Платформа подставная.

## Изолированная консоль

python -m pytest -q tests/test_permission_console.py имитирует локальное представление в памяти. Проверяются строгий разбор, срок, повтор ответа, отзыв, потеря ввода, вложенный запрос, истечение во время согласия и отделение чата от управляющих команд. Проверки системного терминала и графического окна не проводились.

## Идентичность ресурсов

python -m pytest -q tests/test_resource_identity.py использует только неизменяемые синтетические снимки, имитацию сеанса и искусственные часы. FakePlatform фиксирует тот же снимок, который передаёт в consume. Проверены отказы при смене приложения, файла, PID, окна, отозванном праве и смене сеанса. Гонки в нативных API, аутентификация и файловые системы ОС не проверялись.
