# Этап 11 — отчет о тестировании

Дата проверки: 02.12.2026. Исходная версия: архив `zaychik-ai-test1 (3).zip`, этапы 1–10. Автоматическая проверка выполнена в локальной Linux-среде с Python 3.13.5. Целевая версия CI — Python 3.12. Тестовые данные синтетические, обращения к конкурсному API не выполнялись.

## Фактические результаты

| Проверка | Результат |
|---|---|
| Исходный полный `python -m pytest -q` | BLOCKED: сборка тестов остановлена из-за отсутствия aiogram |
| Базовый доступный прогон без `tests/test_bot_ui.py` | 194 passed, 10 skipped (в том числе модуль LangGraph) |
| Новые негативные тесты до исправления | 3 failed (HTTP 400/401/403), 5 passed |
| После исправления и дополнения тестов | 205 passed, 11 skipped, 0 failed в доступном прогоне; файл `tests/test_bot_ui.py` явно исключен |
| Критическая бизнес-логика | 86% line coverage: 712/831 исполняемых строк (цель ≥80%) |
| Все приложение | 54% line coverage: 2219/4084 строк; отсутствие Telegram и графа занижает показатель |
| Alembic `upgrade head --sql` | PASS: генерация SQL для цепочки 0001–0010; выполнение на PostgreSQL не проверено |
| Компиляция Python | PASS: `python -m compileall -q app scripts tests alembic` |
| YAML, TOML и синтаксис нового shell-скрипта | PASS |
| Реальный GigaChat smoke | BLOCKED: TEAM_KEY отсутствует; платные запросы не выполнялись |
| Строгий E2E, PostgreSQL/pgvector/Redis, Actions, Docker, Ruff | BLOCKED: отсутствуют необходимые зависимости/сервисы или исполняемые инструменты |
| `poetry.lock` | BLOCKED: Poetry не установлен, установка и разрешение зависимостей недоступны из-за DNS/сетевого ограничения. Не создан фиктивный lock. |

Причины 11 пропусков: 1 модуль LangGraph; 8 отдельных тестов PostgreSQL; 1 Redis; 1 новый совместный E2E. В полном прогоне также должен присутствовать исключенный модуль `test_bot_ui.py`. Реальный Telegram, GigaChat, pgvector, CI и восстановление настоящего дампа не объявляются проверенными.

### Найденный дефект и исправление

`app/integrations/llm.py`: при немедленной ошибке HTTP 400, 401 или 403 в `UsageTrace` увеличивался счетчик requests, но не unknown_usage, хотя фактический расход не сообщался провайдером. Перенос учета неизвестного расхода в `finally` делает его единым для всех метерируемых попыток (успешная без usage, немедленный отказ, retry, тайм-аут). Не удваивает счетчик при повторной попытке. Не трактует неизвестный расход как известный ноль. Регрессионные тесты подтверждают исправление. Прочие бизнес-модули и миграции не менялись.

## Запуск локально (PowerShell, Windows)

Из корня проекта после применения архива. Не используйте рабочие базы, реальные данные или BOT_TOKEN/TEAM_KEY в автоматической приемке. Команды создают только отдельный Compose-проект, с портами, опубликованными на localhost.

```powershell
poetry lock
poetry check --lock
poetry install --no-root
poetry run ruff check app scripts tests alembic
poetry run ruff format --check tests/conftest.py tests/test_acceptance_failure.py scripts/acceptance_live.py tests/test_acceptance_e2e.py
poetry run python -m compileall -q app scripts tests alembic
```

Сохраните сгенерированный `poetry.lock` в Git. CI также может сгенерировать его, если он еще отсутствует, и положит файл в артефакт `acceptance-results`. Не считать сборку воспроизводимой, пока этот lock не зафиксирован. При первой проверке Ruff может обнаружить ранее неизвестные ошибки форматирования: применяйте форматирование только к четырем новым Python-файлам, а не всему проекту.

```powershell
docker compose -p zaychik-acceptance -f compose.test.yaml up -d --wait
$env:TEST_DATABASE_URL='postgresql+asyncpg://zaychik_test:localtest_only@127.0.0.1:55432/zaychik_test'
$env:DATABASE_URL=$env:TEST_DATABASE_URL
$env:TEST_REDIS_URL='redis://127.0.0.1:56379/0'
$env:REDIS_URL=$env:TEST_REDIS_URL
$env:TEAM_KEY=''
$env:BOT_TOKEN=''
poetry run alembic upgrade head
poetry run pytest --strict-acceptance -q -rs --junitxml=acceptance.xml --cov=app --cov-report=term-missing --cov-report=xml
poetry run coverage report --include='app/domain/services.py,app/domain/tutor.py,app/domain/workflows.py,app/domain/reporting.py,app/domain/privacy.py' --fail-under=80
```

Для полного прогона нужен FFmpeg в PATH и Python 3.12/3.13. Shell-тест резервного копирования (`test_backup_retention_atomicity_and_restore_confirmation`) предназначен для POSIX; строгий прогон на нативной Windows ожидаемо не пройдет без него. Для приемки **без пропусков** используйте WSL/Linux или GitHub Actions. Установите FFmpeg в той же среде, где запускается pytest.

Проверка настоящего backup/restore и Redis AOF (в WSL/Linux, из корня проекта, при работающих тестовых сервисах):

```sh
sh scripts/check_recovery.sh
```

Очистка исключительно тестового проекта и тестовых данных после приемки:

```powershell
docker compose -p zaychik-acceptance -f compose.test.yaml down -v
Remove-Item Env:TEST_DATABASE_URL, Env:TEST_REDIS_URL, Env:DATABASE_URL, Env:REDIS_URL, Env:TEAM_KEY, Env:BOT_TOKEN -ErrorAction SilentlyContinue
```

### Повторение доступной локальной проверки

```sh
python -m pytest -q -rs --ignore=tests/test_bot_ui.py --cov=app --cov-report=term
python -m coverage report --include='app/domain/services.py,app/domain/tutor.py,app/domain/workflows.py,app/domain/reporting.py,app/domain/privacy.py' --fail-under=80
```

Это только частичный прогон, не замена приемке. В обычном режиме существующие интеграционные тесты пропускаются без `TEST_DATABASE_URL`/`TEST_REDIS_URL`; строгий режим запрещает пропуски и проверяет, что используется отдельная БД `zaychik_test` и явно указанные тестовые подключения.

### Реальный GigaChat отдельно от автоматической приемки

Из локального окружения или контейнера с настроенным конкурсным ключом (не выводить ключ в терминал/лог и не передавать его в CI):

```powershell
poetry run python -m scripts.acceptance_live --live
poetry run python -m scripts.acceptance_live --live --audio
```

Один запуск — максимум 10 метерируемых модельных попыток, без retry, большой резервной модели и реальных записей; дополнительные чтения `/usage` проверяют актуальность квоты. По умолчанию нужен остаток не менее 10000 токенов перед каждой группой вызовов. Это **порог остатка**, не гарантия фиксированной стоимости: входной контекст, STT/TTS и учет платформы могут отличаться. `--audio` заменяет календарную двухшаговую проверку на TTS/STT, остальные проверки сохраняются. Останавливается при первом сбое, выводит статус, число попыток, известные токены, неизвестные usage и изменение квоты. Для точных дельт временно исключить параллельное использование ключа другими клиентами. При необходимости проверить 708B отдельно существующим `scripts.check_api --large` и только с достаточной квотой.

## Итоговая приемка и ограничения

- Реализован строгий путь CI и добавлены регрессионные тесты отказов, проверка квоты и E2E. Существующие тесты сохранены.
- Локальная цель покрытия выбранной бизнес-логики выполнена. 80% — не показатель всего проекта.
- `compose.test.yaml` не меняет рабочий `compose.yaml`. Тестовые volumes после проверки удаляются отдельно.
- Потребуется первый полноценный прогон CI, проверка реальных миграций, PG/Redis/E2E, Ruff, сборки и фактического `poetry.lock`.
- Ручная проверка Telegram, реального API и согласование дневника с организаторами остаются открытыми.
- Обычная дедупликация подтвержденных отправок проверяется; Telegram и PostgreSQL не образуют единую транзакцию, поэтому не утверждается абсолютная exactly-once доставка при падении между отправкой и commit.
- Этап 12 (релиз, оформление документации для сдачи и развертывание рабочего стенда) не начат.

**Статус этапа 11: изменения подготовлены, локальная частичная проверка пройдена, окончательная приемка BLOCKED до выполнения открытых проверок.** Матрица: `docs/ACCEPTANCE_MATRIX.md`.
