import asyncio
import signal
from contextlib import nullcontext
from datetime import datetime, timezone
from aiogram import Bot, Dispatcher
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from redis.asyncio import Redis
import uvicorn
from app.config import Settings
from app.db import create_db
from app.integrations.llm import LLM
from app.integrations.weather import weather_client
from app.integrations.rag import Rag
from app.integrations.diary import PostgresDiaryProvider
from app.domain.tutor import Tutor
from app.agent.tools import Registry
from app.agent.mcp import configure_mcp
from app.agent.graph import Agent
from app.agent.operations import purge_journal
from app.agent.state import purge_flows
from app.bot.handlers import build_router
from app.bot.views import commands_for
from app.bot.history import outgoing_history
from app.agent.history import purge_history
from app.scheduler import tick, purge_notifications
from app.api import create_api
from app import observability as obs


async def main():
    obs.configure_logging()
    configure_mcp()  # Fail at startup if the required MCP SDK is missing.
    settings = Settings()
    if not settings.bot_token.get_secret_value() or not settings.team_key.get_secret_value():
        raise SystemExit('Set BOT_TOKEN and TEAM_KEY in .env')
    if settings.demo_mode and (len(settings.demo_access_code.get_secret_value()) < 12 or settings.demo_access_code.get_secret_value() == 'change-this-demo-code'):
        raise SystemExit('Set a unique DEMO_ACCESS_CODE of at least 12 characters or disable DEMO_MODE')
    engine, sessions = create_db(settings)
    lock_engine, lock_sessions = create_db(settings, lock_only=True)
    redis = Redis.from_url(settings.redis_url, decode_responses=True,
                           max_connections=settings.redis_max_connections,
                           socket_connect_timeout=settings.redis_socket_timeout,
                           socket_timeout=settings.redis_socket_timeout)
    llm = LLM(settings)
    rag = Rag(llm)
    registry = Registry(PostgresDiaryProvider, Tutor(llm, rag), settings)
    agent = Agent(llm, registry, sessions, lock_sessions=lock_sessions)
    bot = Bot(settings.bot_token.get_secret_value())
    bot.session.middleware(outgoing_history(sessions, settings))
    dp = Dispatcher()
    drain = obs.Drain()

    async def process_update(handler, update, data):
        kind = 'message' if update.message else 'callback' if update.callback_query else 'other'
        obs.REQUESTS.labels(kind).inc()
        async def process():
            with obs.request_scope():
                return await handler(update, data)
        return await drain.run(process)

    dp.update.outer_middleware(process_update)
    dp.include_router(build_router(settings, sessions, agent, llm, rag, redis))
    scheduler = AsyncIOScheduler(timezone='UTC')

    def add_job(fn, name, args, *, immediate=False, **interval):
        async def run():
            async def job():
                with obs.request_scope():
                    obs.event('scheduler.started', job=name)
                    try:
                        await fn(*args)
                    except Exception:
                        obs.ERRORS.labels('scheduler').inc()
                        obs.event('scheduler.failed', job=name)
                    else:
                        obs.event('scheduler.completed', job=name)
            await drain.run(job)
        options = {'next_run_time': datetime.now(timezone.utc)} if immediate else {}
        scheduler.add_job(run, 'interval', id=name, max_instances=1, coalesce=True, **interval, **options)

    # The first tick restores missed occurrences and pending notifications from PostgreSQL.
    add_job(tick, 'notifications', [sessions, bot, settings.task_recovery_days, settings.notification_max_attempts], seconds=15, immediate=True)
    add_job(purge_history, 'purge_history', [sessions, settings.chat_history_days], hours=1)
    add_job(purge_journal, 'purge_journal', [sessions, settings.operation_retention_days], hours=1)
    add_job(purge_flows, 'purge_flows', [sessions, settings.flow_retention_days], minutes=1, immediate=True)
    add_job(purge_notifications, 'purge_notifications', [sessions, settings.notification_retention_days], hours=1)
    add_job(rag.index_next, 'rag_index', [sessions], seconds=3, immediate=True)
    server = uvicorn.Server(uvicorn.Config(create_api(sessions, redis, drain), host='0.0.0.0', port=8000,
                            log_config=None, log_level='warning', access_log=False, timeout_graceful_shutdown=5))
    server.capture_signals = nullcontext
    api_task = polling = stop_task = None
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    installed_signals = []
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
            installed_signals.append(sig)
        except NotImplementedError:
            pass  # Docker uses Linux; Ctrl-C cancels asyncio.run on Windows.
    try:
        await weather_client.start()
        await asyncio.wait_for(bot.delete_webhook(drop_pending_updates=False), 15)
        try:
            await asyncio.wait_for(bot.set_my_commands(commands_for(demo=settings.demo_mode)),5)
        except Exception:
            obs.event('service.menu_update_failed')
        if stop.is_set(): return
        scheduler.start()
        api_task = asyncio.create_task(server.serve())
        polling = asyncio.create_task(dp.start_polling(bot, close_bot_session=False,
                            allowed_updates=dp.resolve_used_update_types(), handle_signals=False, tasks_concurrency_limit=settings.update_concurrency))
        stop_task = asyncio.create_task(stop.wait())
        obs.event('service.started')
        done, _ = await asyncio.wait((api_task, polling, stop_task), return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
        if api_task in done and polling not in done:
            raise RuntimeError('Health API stopped unexpectedly')
    finally:
        obs.event('service.stopping')
        drain.accepting = False
        if scheduler.running: scheduler.pause()
        # Stop pulling new updates and drain existing handlers concurrently; newer
        # aiogram versions may also wait for handlers inside stop_polling().
        stop_polling = asyncio.create_task(dp.stop_polling()) if polling is not None and not polling.done() else None
        await drain.close(settings.shutdown_timeout)
        if stop_polling is not None:
            try:
                await asyncio.wait_for(stop_polling, timeout=5)
            except (TimeoutError, RuntimeError):
                polling.cancel()
        if polling is not None:
            try:
                await asyncio.wait_for(asyncio.gather(polling, return_exceptions=True), 5)
            except TimeoutError:
                obs.event('service.failed', component='polling', status='stop_timeout')
        if stop_task is not None:
            stop_task.cancel()
            await asyncio.gather(stop_task, return_exceptions=True)
        if scheduler.running:
            scheduler.shutdown(wait=False)
            await asyncio.sleep(0)  # AsyncIOScheduler schedules shutdown on the event loop.
        server.should_exit = True
        if api_task is not None:
            try:
                await asyncio.wait_for(asyncio.shield(api_task), 10)
            except Exception:
                api_task.cancel()
                await asyncio.gather(api_task, return_exceptions=True)
        try:
            results = await asyncio.wait_for(asyncio.gather(bot.session.close(), llm.client.aclose(), weather_client.close(), redis.aclose(), engine.dispose(), lock_engine.dispose(), return_exceptions=True), 5)
            if any(isinstance(result, BaseException) for result in results):
                obs.event('service.failed', component='shutdown')
        except TimeoutError:
            obs.event('service.failed', component='shutdown', status='close_timeout')
        for sig in installed_signals: loop.remove_signal_handler(sig)
        obs.event('service.stopped')


if __name__ == '__main__':
    try:
        asyncio.run(main())
    except Exception:
        # Unhandled exceptions can contain HTTP/DB credentials or update payloads.
        obs.event('service.failed', component='main')
        raise SystemExit(1) from None
