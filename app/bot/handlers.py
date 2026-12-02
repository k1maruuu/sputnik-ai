import asyncio, io, json, secrets
from datetime import datetime,timedelta
from zoneinfo import ZoneInfo
from aiogram import Router, F
from aiogram.enums import ChatType
from aiogram.filters import Command, CommandStart
from aiogram.types import Message, BufferedInputFile, CallbackQuery
from aiogram.utils.formatting import Bold, Code, Text, as_list
from sqlalchemy import select
from app.bot import views
from app.bot.keyboards import flow_keyboard, resume_keyboard, parse_flow_callback
from app.agent.state import prompt as flow_prompt
from app.domain.models import User,Family,Task
from app.domain.services import Accounts,Services,DomainError,require
from app.integrations.weather import weather

MESSAGE_LIMIT = 3800


def args(m):
    text = m.text or ''
    return text.partition(' ')[2].strip() if text.startswith('/') else ''


async def answer(m,text,markup=None):
    for i in range(0,len(text),MESSAGE_LIMIT):
        if markup is not None and i+MESSAGE_LIMIT>=len(text): await m.answer(text[i:i+MESSAGE_LIMIT],reply_markup=markup)
        else: await m.answer(text[i:i+MESSAGE_LIMIT])


async def send_screen(m, blocks):
    page = []
    size = 0
    for block in blocks:
        text, _ = block.render()
        if page and size + 2 + len(text) > MESSAGE_LIMIT:
            await m.answer(**as_list(*page, sep='\n\n').as_kwargs())
            page = []
            size = 0
        if len(text) > MESSAGE_LIMIT:
            await answer(m, text)
        else:
            size += len(text) + (2 if page else 0)
            page.append(block)
    if page:
        await m.answer(**as_list(*page, sep='\n\n').as_kwargs())

def build_router(settings,sessions,agent,llm,rag,redis):
    r=Router(); r.message.filter(F.chat.type==ChatType.PRIVATE)
    async def account(m,s):
        u=await s.get(User,m.from_user.id); require(u,'Сначала /start или /join КОД КЛАСС.'); f=await s.get(Family,u.family_id); return u,f
    async def execute(m, fn, screen=None, clarify=None):
        try:
            async with sessions.begin() as s:
                u,f=await account(m,s); result=await fn(Services(s,u,f))
            if screen is not None:
                await send_screen(m, screen(result))
            elif result is not None:
                await answer(m, result)
        except DomainError as e:
            if clarify and e.code=='clarification_required': await talk(m,'Выберите школьника.',direct_tool=clarify)
            else: await m.answer(str(e))
        except (ValueError,TypeError): await m.answer('Проверьте формат команды. /help')
        except Exception: await m.answer('Сервис временно недоступен. Попробуйте еще раз.')
    @r.message(CommandStart())
    async def start(m:Message):
        async with sessions() as s: u=await s.get(User,m.from_user.id)
        if u:
            screen = Text(Bold('🐰 Зайчик'), '\nВыберите раздел, напишите вопрос или отправьте голосовое.')
            await m.answer(**screen.as_kwargs(), reply_markup=views.main_keyboard(u.role))
        else:
            await m.answer(**views.WELCOME.as_kwargs(), reply_markup=views.START_KEYBOARD)

    @r.message(F.text == views.HAVE_CODE)
    async def join_help(m: Message):
        await m.answer(**views.JOIN_HELP.as_kwargs())

    @r.message(Command('register_parent'))
    @r.message(F.text == views.REGISTER)
    async def register(m:Message):
        try:
            async with sessions.begin() as s: await Accounts(s).register_parent(m.from_user.id,m.from_user.first_name,settings.default_city,settings.timezone)
            screen = Text(Bold('🐰 Семья создана'), '\n\nПригласите школьника командой /invite.')
            await m.answer(**screen.as_kwargs(), reply_markup=views.main_keyboard('parent'))
        except DomainError as e: await m.answer(str(e))
    @r.message(Command('invite','invite_parent'))
    async def invite(m:Message):
        try:
            role='parent' if (m.text or '').split()[0].split('@')[0]=='/invite_parent' else 'child'
            async with sessions.begin() as s: token=await Accounts(s).invite(m.from_user.id,role)
            command = f'/join {token} 6' if role == 'child' else f'/join {token}'
            screen = Text(Bold('🔑 Приглашение в семью'), '\nДействует 30 минут. Передайте только члену семьи.',
                          '\n\n', Code(command), '\nУкажите класс школьника вместо 6.' if role == 'child' else '')
            await m.answer(**screen.as_kwargs())
        except DomainError as e: await m.answer(str(e))
    @r.message(Command('join'))
    async def join(m:Message):
        try:
            parts=args(m).split(); require(1<=len(parts)<=2,'Используйте /join КОД КЛАСС.'); grade=int(parts[1]) if len(parts)==2 else None; require(grade is None or 1<=grade<=11,'Класс от 1 до 11.')
            async with sessions.begin() as s: role=await Accounts(s).join(m.from_user.id,m.from_user.first_name,parts[0],grade)
            screen = Text(Bold('🐰 Вы в семье'), '\nРоль — ', views.ROLE_NAMES[role], '.')
            await m.answer(**screen.as_kwargs(), reply_markup=views.main_keyboard(role))
        except (ValueError,DomainError) as e: await m.answer(str(e))
    @r.message(Command('help'))
    @r.message(F.text == views.HELP)
    async def help_cmd(m: Message):
        await m.answer(**views.HELP_SCREEN.as_kwargs())

    @r.message(Command('children'))
    async def children(m: Message):
        await execute(m, lambda svc: svc.children(), views.children_screen)

    @r.message(Command('tasks'))
    @r.message(F.text == views.TASKS)
    async def tasks(m: Message):
        await execute(m, lambda svc: svc.tasks(args(m) or None), views.tasks_screen, clarify=("get_tasks",{}))

    @r.message(Command('shopping'))
    @r.message(F.text == views.SHOPPING)
    async def shopping(m: Message):
        await execute(m, lambda svc: svc.shopping(), views.shopping_screen)

    @r.message(Command('done'))
    async def done(m:Message):
        if args(m).isdigit(): await execute(m,lambda svc:svc.done(int(args(m))), views.action_screen)
        elif args(m): await talk(m,'Отметить выполненным поручение: '+args(m))
        else: await talk(m,"Выберите поручение.",direct_tool=("mark_task_done",{}))
    @r.message(Command('confirm'))
    async def confirm(m:Message):
        ident,_,comment=args(m).partition(' ')
        await execute(m,lambda svc:svc.confirm(int(ident),comment), views.action_screen)
    @r.message(Command('approve','reject'))
    async def approve(m:Message): await execute(m,lambda svc:svc.approve(int(args(m)),(m.text or '').split()[0].split('@')[0]=='/approve'), views.action_screen)
    @r.message(Command('reports'))
    @r.message(F.text == views.REPORTS)
    async def reports(m: Message):
        await execute(m, lambda svc: svc.reports(args(m) or None), views.reports_screen, clarify=("get_reports",{}))

    @r.message(Command('schedule'))
    @r.message(F.text == views.SCHEDULE)
    async def schedule(m:Message):
        async def get(svc):
            events=await svc.events(svc.today.isoformat(),7)
            for i in range(7): events.extend(await agent.registry.diary.schedule(svc.today+timedelta(days=i)))
            return sorted(events,key=lambda e:e['time'][:16])
        await execute(m,get, views.schedule_screen)
    @r.message(Command('weather'))
    @r.message(F.text == views.WEATHER)
    async def weather_cmd(m: Message):
        await execute(m, lambda svc: weather(svc.f.city, svc.today.isoformat()), views.weather_screen)

    @r.message(Command('today'))
    @r.message(F.text == views.TODAY)
    async def today(m:Message):
        async def get(svc):
            day = svc.today
            events = await svc.events(day.isoformat())
            events.extend(await agent.registry.diary.schedule(day))
            events.sort(key=lambda event: event['time'][:16])
            try:
                forecast = await weather(svc.f.city, day.isoformat())
            except Exception:
                forecast = None
            return day, events, forecast
        await execute(m, get, views.today_screen)
    @r.message(Command('voice'))
    async def voice_setting(m:Message):
        async def toggle(svc): svc.u.voice_reply=not svc.u.voice_reply; return 'Озвучивание '+('включено' if svc.u.voice_reply else 'выключено')
        await execute(m,toggle)
    @r.message(Command('forget'))
    async def forget(m:Message):
        await talk(m,'/forget'); await redis.delete(f'chat:{m.from_user.id}')
    @r.message(Command('demo'))
    async def demo(m:Message):
        async def seed(svc):
            svc.parent(); code=settings.demo_access_code.get_secret_value(); require(settings.demo_mode and code and code!='change-this-demo-code' and secrets.compare_digest(args(m),code),'Демо отключено или неверный код.')
            cid=(await svc.s.get(User,await svc.target())).public_id; existing=await svc.s.scalar(select(Task.id).where(Task.family_id==svc.f.id,Task.description=='Демо: помыть посуду'))
            if existing: return 'Демо уже заполнено.'
            await svc.create_task('Демо: помыть посуду',svc.today.isoformat(),'19:00',str(cid),'daily',reminder=30)
            await svc.add_item('Молоко'); await svc.add_item('Хлеб')
            dt=datetime.now(ZoneInfo(svc.f.timezone))+timedelta(hours=1)
            await svc.create_event('Демо: математика',dt.isoformat(),'school',str(cid)); await svc.create_event('Демо: семейная прогулка',(dt+timedelta(hours=2)).isoformat())
            return 'Демо заполнено. /today, /tasks, /shopping.'
        await execute(m,seed)
    async def send_agent_result(m,u,result,show_suspended=False):
        row=await agent.flows.active(u)
        await answer(m,result,flow_keyboard(row) if row and flow_prompt(row) in result else None)
        if show_suspended:
            rows=await agent.flows.suspended(u)
            if rows: await m.answer('Отложенные сценарии:',reply_markup=resume_keyboard(rows))

    async def talk(m,text,*,direct_tool=None):
        if not text.strip(): await m.answer('Не удалось распознать запрос.'); return
        if len(text)>4000: await m.answer('Запрос слишком длинный (максимум 4000 символов).'); return
        key=f'chat:{m.from_user.id}'
        try:
            async with sessions() as s: u,f=await account(m,s)
            async with redis.lock(f'lock:{m.from_user.id}',timeout=settings.agent_timeout+60,blocking_timeout=1):
                history=json.loads(await redis.get(key) or '[]')
                result=await agent.run(u,f,text,history,request_id=f"telegram:{m.chat.id}:{m.message_id}",direct_tool=direct_tool)
                row=await agent.flows.active(u)
                waiting=bool(row and flow_prompt(row) in result) or 'Ожидается решение родителя.' in result
                if waiting or text.startswith(('/new','/pause','/cancel','/forget')):
                    # Incomplete intent lives in PostgreSQL, never resurrect it from Redis history.
                    await redis.delete(key)
                elif not text.startswith('/'):
                    history=(history+[{'role':'user','content':text},{'role':'assistant','content':result}])[-8:]
                    await redis.set(key,json.dumps(history,ensure_ascii=False),ex=86400)
                await send_agent_result(m,u,result,show_suspended=text=='/resume')
            if u.voice_reply and not text.startswith('/') and direct_tool is None:
                try:
                    if await llm.budget_mode() in ('critical','exhausted','unknown'):
                        await m.answer('Озвучивание временно отключено для экономии квоты.'); return
                    await m.answer_audio(BufferedInputFile(await llm.speech(result),filename='zaychik.wav'))
                except Exception: await m.answer('Озвучивание временно недоступно.')
        except DomainError as e: await m.answer(str(e))
        except Exception: await m.answer('Не удалось завершить запрос. Если он изменял данные, проверьте их перед повтором. /help')

    @r.message(Command('resume','pause','cancel','new'))
    async def dialog_command(m:Message):
        command=(m.text or '').split()[0].split('@')[0]
        await talk(m,command+(' '+args(m) if args(m) else ''))

    @r.callback_query(F.data.startswith('f:'))
    async def flow_callback(c:CallbackQuery):
        if not isinstance(c.message,Message) or c.message.chat.type!=ChatType.PRIVATE or c.message.chat.id!=c.from_user.id:
            await c.answer('Недоступно.',show_alert=True); return
        try: action=parse_flow_callback(c.data)
        except ValueError: await c.answer('Кнопка устарела.',show_alert=True); return
        await c.answer()
        try:
            async with sessions() as s: u,f=await account(c,s)
            async with redis.lock(f'lock:{u.id}',timeout=settings.agent_timeout+60,blocking_timeout=1):
                result=await agent.run(u,f,'',[],request_id=f'telegram-callback:{c.id}',action=action)
                # State revision/ownership prevents a second execution even from a new callback ID.
                await send_agent_result(c.message,u,result)
        except DomainError as e: await c.message.answer(str(e))
        except Exception: await c.message.answer('Не удалось обработать выбор. /resume')

    @r.callback_query(F.data.startswith('ec:'))
    async def approval_callback(c:CallbackQuery):
        if not isinstance(c.message,Message) or c.message.chat.type!=ChatType.PRIVATE or c.message.chat.id!=c.from_user.id:
            await c.answer('Недоступно.',show_alert=True); return
        import re
        match=re.fullmatch(r'ec:(\d{1,18}):(yes|no)',c.data or '')
        if not match: await c.answer('Кнопка устарела.',show_alert=True); return
        await c.answer()
        try:
            async with sessions.begin() as s:
                u,f=await account(c,s); result=await Services(s,u,f).approve(int(match[1]),match[2]=='yes')
            await send_screen(c.message,views.action_screen(result))
            try: await c.message.edit_reply_markup(reply_markup=None)
            except Exception: pass
        except DomainError as e: await c.message.answer(str(e))
        except Exception: await c.message.answer('Не удалось проверить согласование. Повторите позже.')
    @r.message(Command('homework'))
    @r.message(F.text == views.HOMEWORK)
    async def homework(m:Message):
        if args(m): await talk(m,'Помоги разобраться в теме: '+args(m))
        else: await m.answer(**views.HOMEWORK_SCREEN.as_kwargs())
    @r.message(F.voice)
    async def voice(m:Message):
        try:
            async with sessions() as s: await account(m,s)
            require(m.voice.duration<=120 and (m.voice.file_size or 0)<=5*1024*1024,'Голосовое сообщение до 2 минут и 5 МБ.')
            data=io.BytesIO(); await m.bot.download(m.voice,destination=data); text=await llm.transcribe(data.getvalue())
            await talk(m,text)
        except DomainError as e: await m.answer(str(e))
        except Exception: await m.answer('Не удалось распознать голосовое сообщение.')
    @r.message(F.document)
    async def document(m:Message):
        try:
            async with sessions() as s: u,_=await account(m,s); require(u.role=='parent','Учебник загружает родитель.')
            doc=m.document; require((doc.file_name or '').lower().endswith('.pdf') and (doc.file_size or 0)<=settings.max_pdf_bytes,'Загрузите PDF до 8 МБ.')
            data=io.BytesIO(); await m.bot.download(doc,destination=data)
            require(data.getvalue().startswith(b'%PDF-'),'Файл не является PDF.')
            await m.answer('Индексирую учебник. Не загружайте личные документы.')
            async with sessions.begin() as s: u,_=await account(m,s); count=await rag.ingest(s,u,doc.file_name,data.getvalue())
            await m.answer(f'Учебник добавлен. Фрагментов: {count}.')
        except DomainError as e: await m.answer(str(e))
        except Exception: await m.answer('Не удалось обработать PDF. Проверьте текстовый слой и квоту.')
    @r.message(F.text)
    async def text_message(m:Message):
        if m.text.startswith('/'): await m.answer('Неизвестная команда. /help')
        else: await talk(m,m.text)
    return r
