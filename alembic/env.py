import asyncio
from alembic import context
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool
from app.config import Settings
from app.domain.models import Base

def run(connection):
    context.configure(connection=connection, target_metadata=Base.metadata)
    with context.begin_transaction(): context.run_migrations()

async def main():
    engine = create_async_engine(Settings().database_url, poolclass=NullPool)
    async with engine.connect() as conn: await conn.run_sync(run)
    await engine.dispose()

if context.is_offline_mode():
    context.configure(url=Settings().database_url, target_metadata=Base.metadata, literal_binds=True)
    with context.begin_transaction(): context.run_migrations()
else: asyncio.run(main())
