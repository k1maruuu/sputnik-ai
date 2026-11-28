# 🐰 Зайчик / Zaychik

Рабочий каркас MVP конкурса ИИ-агентов, кейс №2. Telegram-помощник для семьи: поручения, расписание, учебные сессии, покупки, напоминания и погода. Основной язык интерфейса — русский.

## Быстрый старт

Необходимы Docker Engine / Docker Desktop с Compose v2, токен Telegram-бота от @BotFather и конкурсный TEAM_KEY. Ключи не передавать в чат и не коммитить.

```bash
cp .env.example .env
# Windows PowerShell: Copy-Item .env.example .env
# Заполнить BOT_TOKEN, TEAM_KEY и уникальный DEMO_ACCESS_CODE.
# При смене POSTGRES_PASSWORD синхронно изменить пароль в DATABASE_URL (URL encode при необходимости).
docker compose up --build -d
docker compose logs -f app
```

Проверка: `curl http://localhost:8000/health/ready` → `{"status":"ready"}`. Health проверяет только БД и Redis, не внешние API. Для теста конкурсной платформы:

```bash
docker compose exec app python -m scripts.check_api
```

Скрипт проверяет список моделей, квоту, tool calling и размер эмбеддинга. Расходует несколько запросов. Если tool calling не поддержан выбранной моделью, измените AGENT_MODEL на модель с подтвержденной поддержкой. Код намеренно не подменяет реальные действия выдуманными ответами. ROUTER_MODEL зарезервирован для будущего оптимизатора: в MVP маршрутизация выполняется основной моделью и LangGraph.

Для проверки нужны два Telegram-аккаунта. Родитель: `/start`, `/register_parent`, `/invite`. Школьник: `/start`, `/join КОД 6`. Родитель: `/demo ВАШ_ДЕМО_КОД` для заполнения демонстрационных событий. Откройте [инструкцию для жюри](docs/JURY_GUIDE.md).

## Разработка

```bash
poetry install --no-root
poetry run pytest -q
poetry run python -m compileall -q app
poetry run alembic upgrade head --sql
```

Для запуска вне Compose обеспечьте доступ к PostgreSQL с pgvector, Redis и ffmpeg. DATABASE_URL и REDIS_URL должны указывать на доступные хосты. `poetry run alembic upgrade head`, затем `poetry run python -m app.main`. Базу и Redis по умолчанию Compose наружу не публикует. Версии зависимостей ограничены диапазонами; после первого успешного `poetry lock` зафиксируйте `poetry.lock` в Git (в архиве lock-файла нет).

Интеграционный тест выполняется только с `TEST_DATABASE_URL` на отдельной БД, предварительно мигрированной через Alembic. Тест создает данные и не удаляет их; не использовать production.

Остановка: `docker compose down` (данные сохраняются). `docker compose down -v` **удаляет данные**, только для чистого локального окружения.

## Что важно знать

Это каркас с реализациями ключевых сценариев, не сертифицированный production-продукт. Реальный электронный дневник не подключен: демонстрационный провайдер отмечает источник, а при DEMO_MODE=false отключается. Утренние сводки по расписанию и погоде доступны через /today, автоматические утренние сводки пока не реализованы. Проверки и ограничения перечислены в docs/TASKS.md. Не используйте реальные данные детей на конкурсе.

Документы: [архитектура](docs/ARCHITECTURE.md), [БД](docs/DATABASE.md), [безопасность](docs/SECURITY.md), [жюри](docs/JURY_GUIDE.md), [план](docs/TASKS.md), [VPS](docs/DEPLOYMENT.md), [статус проверок](docs/VALIDATION.md).
