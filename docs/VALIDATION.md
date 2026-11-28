# Проверки архива

В среде сборки выполнены:
- Python compileall для app, scripts, alembic — успешно.
- Генерация SQL миграции Alembic (`upgrade head --sql`) — успешно. Не означает применение миграции к живой БД.
- pytest — 21 passed, 2 skipped: unit tests recurrence/timezone, role checks, cross-family record denial, tool schema, diary demo source, vector validation, tutor schema. Graph test пропущен (LangGraph не установлен), PostgreSQL integration test пропущен (нет тестовой БД).

Не выполнены: сборка Docker, запуск Telegram polling, применение миграции к живому PostgreSQL, запросы к конкурсному API, end-to-end STT/TTS, RAG retrieval на живой БД. Docker и полный комплект зависимостей/секретов отсутствуют в среде сборки. Доступные модели и их tool calling необходимо проверить скриптом после локального запуска. Архив не содержит реальных секретов.
