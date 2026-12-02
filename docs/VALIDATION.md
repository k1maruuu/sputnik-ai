# Проверки этапа 1

В среде подготовки архива выполнены:
- `python -m compileall -q app scripts alembic tests` — успешно.
- `alembic upgrade head --sql` и `alembic downgrade 0002:0001 --sql` — успешно, сгенерирован SQL; не означает применение миграции к живой БД.
- `python -m pytest -q tests/test_domain.py tests/test_llm.py tests/test_router.py tests/test_operations.py tests/test_budget.py tests/test_graph.py tests/test_postgres.py` — **71 passed, 3 skipped**. Пропущен модуль LangGraph (пакет отсутствует) и два PostgreSQL integration test (нет TEST_DATABASE_URL).
- Девять тестов сценариев графа дополнительно прошли с временным простым исполнителем StateGraph в среде подготовки. Это проверка логики переходов с моками, **не тест настоящего LangGraph**; временный исполнитель в проект не включен. Тесты `tests/test_graph.py` предназначены для настоящего LangGraph после установки зависимостей.
- Полный `pytest -q` в этой среде не запускается: collection error в `tests/test_bot_ui.py`, нет aiogram. Установка недостающих пакетов, включая Poetry, не удалась (pip не нашел версии). Не подменяли lock-файл вымышленными зависимостями.

Не выполнены: реальный GigaChat API, фактическое подтверждение 10B tool calling, сборка/запуск Compose, применение миграций на чистой PostgreSQL и PostgreSQL integration tests, проверка Telegram UI и реального LangGraph, перезапуск стенда, реальные STT/TTS. Ключей и реальных данных детей в архиве нет. План локальной приемки: `docs/STAGE_1.md`.

Редакция оптимизации этапа 1: добавлены проверки режимов для обоих лимитов, абсолютных порогов, каскада Tutor, запрета 708B при низкой/неизвестной квоте, отсутствия fallback при ошибках доступа, ограничения API attempts, размера контекста, выходного бюджета и статистики по моделям. Граф проверен на имитаторе для двух дополнительных сценариев (одиночный tutor без финального вызова модели, исчерпание квоты). Реальные качество и расход 10B/37B/708B не измерены; `--compare-models` подготовлен для локального запуска.
