# Архитектура

Модульный монолит. Один процесс приложения, одна реплика long polling, отдельные PostgreSQL/pgvector и Redis. FastAPI отвечает за health endpoints, Telegram — пользовательский интерфейс, APScheduler — периодический tick. Модули организованы по ответственности; микросервисы не требуются.

```mermaid
flowchart TD
  U[Родитель / школьник] --> B[Aiogram: text, voice, PDF]
  B --> STT[GigaASR / ffmpeg]
  STT --> A[LangGraph]
  B --> A
  A <--> L[GigaChat tool calling]
  A --> T[Registry: typed tools / RBAC]
  T --> F[Семейные сервисы]
  T --> C[Календарь / дневник / погода]
  T --> H[Репетитор]
  H --> R[RAG: pgvector]
  H --> L
  F --> DB[(PostgreSQL)]
  C --> DB
  R --> DB
  B --> RC[(Redis: контекст и lock)]
  DB --> S[Scheduler / notification outbox]
  S --> B
```

## Границы модулей

| Модуль | Назначение |
|---|---|
| app/bot | Команды, загрузки, Telegram transport, регистрация |
| app/agent | LangGraph, typed tool registry, системный промпт |
| app/domain | Модели, проверки доступа, бизнес-правила, tutoring |
| app/integrations | GigaChat, GigaASR, SaluteSpeech, RAG, Open-Meteo, адаптер дневника |
| app/scheduler.py | Создание occurrence, постоянные уведомления, retries |
| app/api.py | Liveness/readiness |

Граф: model → family/calendar/tutor → model; категории определяются выбранным tool. Специализированный tutor вызывает отдельную модель для учебных структурированных ответов. Граф не запускает произвольный Python/SQL из модели. Tool arguments проходят Pydantic, затем сервис проверяет роли и принадлежность записи к семье. Каждый инструмент имеет отдельную транзакцию, поэтому успешное действие не откатывается при последующей ошибке LLM. История последних 4 обменов хранится в Redis до 24 часов.

RAG: родитель отправляет PDF → извлечение текстового слоя по страницам → чанки ~1000 символов + overlap 150 → embeddings батчами 16 → сохранение в pgvector с family_id/model/page → top-4 по cosine distance → tutor с источниками. Размерность берется из ответа API; индекс HNSW намеренно не настроен до проверки размерности/масштаба. OCR не поддержан. Не загружать приватные документы.

Данные модели: текст пользователя/транскрипт, роль, класс, город, местное время, ограниченная история, результаты инструментов и фрагменты учебников. Вместо Telegram ID для выбора ребенка используется случайный public_id. Имя пользователя не добавляется автоматически; пользовательский текст может содержать личные данные — это риск MVP. Аудио передается GigaASR, текст озвучивания SaluteSpeech; погода получает город через geocoding, координаты остаются в адаптере. См. SECURITY.md.
