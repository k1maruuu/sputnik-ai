# Данные

PostgreSQL 16, pgvector. Alembic 0001 создает схему и extension vector.

| Таблица | Смысл |
|---|---|
| families | Общий город, IANA timezone |
| users | Telegram ID (серверный идентификатор), opaque public_id, role, family_id, класс, настройка TTS |
| parent_child_links | Явные связи родитель-ребенок |
| invites | SHA-256 digest случайного кода, роль, TTL, used |
| events | Школьный/семейный календарь, creator, время UTC, отмена |
| event_changes | Запросы переноса/отмены и подтверждения |
| tasks | Серия поручений, ребенок, recurrence, дни недели, локальное время |
| task_occurrences | Экземпляры; UNIQUE(task_id, day); active/done/confirmed/skipped, время и комментарий |
| shopping_items | Общий список покупок семьи |
| homework_sessions | Вопросы и критерии, ответы, результат и дата |
| notifications | Постоянная очередь, due_at, sent_at, attempts, unique dedupe_key |
| reminder_rules | Повторяющиеся личные напоминания |
| document_chunks | family_id, название, страница, текст, embedding model и vector |

Одна семья на аккаунт. При входе через доверенное приглашение все родители в семье связываются со всеми ее детьми. Для раздельных опекунских прав потребуется изменить модель доступа. ID школьника в tool results — public_id, не Telegram ID. Все даты сохраняются с UTC, дни повторения считаются в timezone семьи. Отмена серии не удаляет историю выполнений. Для уже отправленных уведомлений Telegram не гарантирует exactly-once: повтор возможен при аварии между send и commit.
