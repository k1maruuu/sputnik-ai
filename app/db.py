from sqlalchemy import event
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from app.config import Settings
from app import observability as obs


def create_db(settings: Settings, *, lock_only=False):
    size = settings.agent_concurrency if lock_only else settings.db_pool_size
    overflow = 0 if lock_only else settings.db_max_overflow
    engine = create_async_engine(settings.database_url, pool_pre_ping=True, pool_size=size,
                                 max_overflow=overflow, pool_timeout=settings.db_pool_timeout)
    label = 'agent_locks' if lock_only else 'business'

    @event.listens_for(engine.sync_engine, 'checkout')
    def checkout(connection, record, proxy):
        obs.DB_CHECKED_OUT.labels(label).inc()

    @event.listens_for(engine.sync_engine, 'checkin')
    def checkin(connection, record):
        obs.DB_CHECKED_OUT.labels(label).dec()

    return engine, async_sessionmaker(engine, expire_on_commit=False)
