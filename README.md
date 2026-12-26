# Gideon

Локальный персональный AI-ассистент на Python с Ollama.

## Требования

- Python 3.10+
- Ollama для работы AI
- Модель, указанная в `config/config.json` (по умолчанию `qwen3:4b`)

## Установка

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
ollama pull qwen3:4b
```

## Запуск

Из корневой папки проекта:

```powershell
python main.py
```

Для завершения введите `exit` или `quit`. `Ctrl+C` также завершает приложение.

## Конфигурация

Файл `config/config.json`:

```json
{
  "assistant": {
    "name": "Gideon",
    "language": "ru",
    "max_context_messages": 50
  },
  "ai": {
    "provider": "ollama",
    "model": "qwen3:4b"
  }
}
```

`assistant.max_context_messages` должен быть целым числом не меньше 2. `ai.provider` и `ai.model` должны быть непустыми строками. Сейчас фабрика поддерживает провайдера `ollama`.

## Диагностика

- Если конфигурация содержит некорректный JSON, Gideon сообщает файл и позицию ошибки.
- Если Ollama SDK не установлен, Gideon сообщает, что нужно установить зависимости из `requirements.txt`.
- Если Ollama не запущен или модель недоступна, ошибка запроса записывается в журнал приложения.
- Журнал выводится в консоль; уровень по умолчанию — `INFO`.

## Тесты

```powershell
python -m pytest -v
```

Тесты клиента Ollama используют подмену SDK и не требуют запущенного сервера Ollama.

## Состояние разработки

[Аудит](STAGE0.md) · [Архитектура](ARCHITECTURE.md) · [План](ROADMAP.md) · [Задачи](TASKS.md) · [Решения](DECISIONS.md) · [Разработка](DEVELOPMENT.md) · [Тесты](TESTING.md) · [Прогресс](PROGRESS.md) · [Изменения](CHANGELOG.md)

Перед запуском изучите [ограничения безопасности](SECURITY.md). В ветке security/tool-boundary штатный CLI отклоняет запросы на системные инструменты, пока отдельный интерфейс разрешений не реализован и не протестирован. Калькулятор доступен. Для проверки используйте тесты с имитацией платформы.
