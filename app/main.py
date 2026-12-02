import asyncio, logging
from aiogram import Bot, Dispatcher
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from redis.asyncio import Redis
import uvicorn
from app.config import Settings
from app.db import create_db
from app.integrations.llm import LLM
from app.integrations.rag import Rag
from app.integrations.diary import PostgresDiaryProvider
from app.domain.tutor import Tutor
from app.agent.tools import Registry
from app.agent.graph import Agent
from app.agent.operations import purge_journal
from app.agent.state import purge_flows
from app.bot.handlers import build_router
from app.scheduler import tick, purge_notifications
from app.api import create_api
from app.security import SafeLogFilter

async def main():
    settings=Settings()
    for handler in logging.getLogger().handlers: handler.addFilter(SafeLogFilter(settings))
    if not settings.bot_token.get_secret_value() or not settings.team_key.get_secret_value(): raise SystemExit('Set BOT_TOKEN and TEAM_KEY in .env')
    if settings.demo_mode and (len(settings.demo_access_code.get_secret_value())<12 or settings.demo_access_code.get_secret_value()=='change-this-demo-code'):
        raise SystemExit('Set a unique DEMO_ACCESS_CODE of at least 12 characters or disable DEMO_MODE')
    engine,sessions=create_db(settings); redis=Redis.from_url(settings.redis_url,decode_responses=True)
    llm=LLM(settings); rag=Rag(llm); registry=Registry(PostgresDiaryProvider,Tutor(llm,rag),settings); agent=Agent(llm,registry,sessions)
    bot=Bot(settings.bot_token.get_secret_value()); dp=Dispatcher(); dp.include_router(build_router(settings,sessions,agent,llm,rag,redis))
    scheduler=AsyncIOScheduler(timezone='UTC'); scheduler.add_job(tick,'interval',seconds=15,args=[sessions,bot,settings.task_recovery_days,settings.notification_max_attempts],max_instances=1,coalesce=True); scheduler.add_job(purge_journal,'interval',hours=1,args=[sessions,settings.operation_retention_days],max_instances=1,coalesce=True); scheduler.add_job(purge_flows,'interval',minutes=1,args=[sessions,settings.flow_retention_days],max_instances=1,coalesce=True); scheduler.add_job(purge_notifications,'interval',hours=1,args=[sessions,settings.notification_retention_days],max_instances=1,coalesce=True); scheduler.add_job(rag.index_next,'interval',seconds=3,args=[sessions],max_instances=1,coalesce=True); scheduler.start()
    server=uvicorn.Server(uvicorn.Config(create_api(sessions,redis),host='0.0.0.0',port=8000,log_level='warning',access_log=False)); server.capture_signals=lambda: __import__('contextlib').nullcontext()
    api_task=asyncio.create_task(server.serve())
    try:
        await bot.delete_webhook(drop_pending_updates=False)
        await dp.start_polling(bot,close_bot_session=False,allowed_updates=dp.resolve_used_update_types())
    finally:
        scheduler.shutdown(wait=False); server.should_exit=True; await api_task; await bot.session.close(); await llm.client.aclose(); await redis.aclose(); await engine.dispose()

if __name__=='__main__':
    logging.basicConfig(level=logging.WARNING)
    logging.getLogger("app.agent").setLevel(logging.INFO)
    asyncio.run(main())
