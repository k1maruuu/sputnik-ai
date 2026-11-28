from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from app.config import Settings

def create_db(settings: Settings):
    engine = create_async_engine(settings.database_url, pool_pre_ping=True, pool_size=5, max_overflow=5)
    return engine, async_sessionmaker(engine, expire_on_commit=False)
