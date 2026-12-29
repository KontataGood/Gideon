# Предпросмотр одного правила

Сверка по [Autom Task, 55e8bc85](https://github.com/KontataGood/autom-task/tree/55e8bc8529e759a86ff24388906ef62c20ee02cd).
Изучены только исходники. Конфигурации пользователей не читались.

## Что реализовано в Autom Task

- В config/config_manager.py load читает JSON. Методы set и save содержат
  только многоточие. В app/rules/rule_manager.py при старте читается rules
  с пустым списком по умолчанию. Проверенный путь не записывает изменения.
- app/rules/rule_validator.py требует строки name и event, списки conditions
  и actions. Даже при наличии значений по умолчанию в конструкторе правила
  отсутствие этих списков не проходит предварительную проверку. Для условия
  нужны field, operator и value. Для действия требуется словарь с type.
  Проверка не отсекает лишние поля и не требует булев enabled.
- RuleManager ищет имя в EventType (PROCESS_STARTED или PROCESS_STOPPED)
  и значение в ConditionOperator (equals, not_equals, contains, starts_with).
  При отсутствии enabled применяется True. PlatformResolver выбирает
  windows или macos для значений-словарей, при отсутствии ключа оставляет
  словарь. Для Linux его конструктор выбрасывает NotImplementedError.
- app/watchers/process_watcher.py использует process_watcher.interval
  для паузы между опросами. В проверенной цепочке Application, RuleManager
  и RuleEngine нет обработки расписания правила. Поле schedule могло пройти
  структурную проверку и остаться без применения.

## Поддерживаемый фрагмент

`gideon.core.rule_preview.parse_process_started` принимает отдельный объект
в UTF-8 длиной до 4096 байт. Пример синтетического входа

```json
{"name":"Пример","event":"PROCESS_STARTED","conditions":[{"field":"process","operator":"equals","value":"demo"}],"actions":[]}
```

Допустим также enabled строго булева типа. Имя правила и значение process
непустые, печатные, без пробелов по краям и до 255 байт UTF-8 каждое.
Это ограничения предпросмотра Gideon. Пустой actions допустим в исходном
валидаторе. Непустой список отвергается целиком, чтобы не терять действия
при чтении. Иные события, несколько условий, платформенные словари,
неизвестные поля и повторные ключи также отклоняются.

Результат — неизменяемые метаданные ProcessStartedPreview. enabled отражает
значение из правила и не выдаёт разрешения. Нет чтения файлов, регистрации
слушателей, вычисления условий, вызова действий, записи и планирования.
tests/test_rule_preview.py проверяет только этот фрагмент. Совместимость
с полным набором правил Autom Task и его выполнение на Linux не проверялись.
