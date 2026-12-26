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
