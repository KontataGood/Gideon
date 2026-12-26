# Разработка

Из корня отдельного клона на Python 3.12 создайте окружение вне репозитория.

```sh
python -m venv ../env
../env/bin/python -m pip install -r requirements.txt
../env/bin/python -m pytest -q
git diff --check
```

В Windows используйте соответствующий интерпретатор Scripts/python.exe. Проверенная конфигурация Linux использовала pytest 9.2.0, ollama 0.6.5 и python-dotenv 1.2.5. Не подключайте .venv из Autom Task.

Для восстановления инкрементального bundle нужен клон с исходным коммитом из STAGE0.md. В чистом клоне выполните git bundle verify ../Gideon-stage0.bundle и git fetch ../Gideon-stage0.bundle refs/heads/refactor/router-stage0, затем git switch -c review-gideon FETCH_HEAD. Патч альтернативно применяется через git am в новой ветке от исходного коммита.

## Управление разрешениями в процессе

PermissionConsole(manager, ask_local) обслуживает один доверенный локальный канал. Вызывайте manage_once() из независимой панели администратора. Метод сам читает команду из ask_local и возвращает строку для показа только там же. Не передавайте stdin чата, результат модели, сеть, файл или буфер обмена. В штатном main.py канал не установлен. Автоматической привязки к реальной платформе нет.

Грамматика ввода для доверенной панели

```text
list
grant <direct|ai> <инструмент> <операция> <секунды> <точное имя>
revoke <direct|ai> <инструмент> <операция> <точное имя>
```

Поддерживаются process check, process stop и open_application open. Срок от 1 до 300 секунд. Команда grant запрашивает отдельный одноразовый ответ. Для интеграционного теста в Gideon передаются permissions=manager и confirm_tool=console.confirm вместе, с fake platform. Полный пример в tests/test_permission_console.py. Не подключайте confirm отдельно от менеджера.

## Срок запроса

В доверенном коде можно создать control = RequestControl(timeout=10) из gideon.core.request_control и передать agent.process(text, control=control). Срок в секундах отсчитывается от создания объекта. Для отмены используйте control.cancel() или agent.cancel_current(). Без параметра срок не задаётся. Ожидаемые исключения — RequestCancelled и RequestTimedOut. Отменённый объект повторно не используется.

Проверки выполняются между этапами, после ответа модели, вокруг согласия и после TOOL_STARTED перед инструментом. Они не прерывают блокирующий ввод, уже запущенный инструмент или сетевой вызов. При отмене нельзя считать уже выполненные действия отменёнными. Не повторяйте запрос автоматически.

## Результат запроса

Agent.process сохраняет сигнатуру, строковый результат и исключения. Для обработки обычных ошибок без переноса текста исключения используйте следующий вызов из доверенного кода.

```python
from gideon.core.request_control import RequestControl

reply, outcome = agent.process_result(text, control=RequestControl(timeout=15))
```

reply содержит ответ только при успехе. Не записывайте его вместе с метаданными. В Outcome есть status, reason, completed и uncertain. Статусы success, failed, partial и uncertain соответствуют успеху, отказу без завершённых вызовов, остановке после завершённого вызова и неопределённому результату инструмента. Последний имеет приоритет даже при наличии завершённых шагов. Коды причин — ok, cancelled, deadline, provider_timeout, provider_failure, denied, limit, tool_error и request_error. Не повторяйте пакет автоматически.
