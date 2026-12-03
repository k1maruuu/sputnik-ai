import asyncio, io, json, secrets, hashlib, re
from contextlib import asynccontextmanager, suppress
from datetime import datetime,timedelta
from zoneinfo import ZoneInfo
from aiogram import Router, F
from aiogram.enums import ChatType
from aiogram.filters import Command, CommandStart
from aiogram.types import Message, BufferedInputFile, CallbackQuery, ForceReply
from aiogram.utils.formatting import Bold, Code, Text, as_list
from sqlalchemy import select
from app.bot import views
from app.bot.keyboards import flow_keyboard, resume_keyboard, parse_flow_callback, ui_keyboard, study_keyboard, approval_keyboard
from app.agent.state import prompt as flow_prompt
from app.domain.models import User,Family,Task
from app.domain.services import Accounts,Services,DomainError,require
from app.integrations.weather import weather
from app.integrations.llm import UsageTrace, trace_context
from app.integrations.diary import seed_demo
from app.integrations.rag import parse_metadata
from app.domain.privacy import deletion_scope, erase
from app.bot.security import SecurityMiddleware
from app.security import redact_text, model_secrets

MESSAGE_LIMIT = 3800


def args(m):
    text = m.text or ''
    return text.partition(' ')[2].strip() if text.startswith('/') else ''


def text_size(text):
    return len(text.encode('utf-16-le'))//2


def split_message(text):
    start=size=0
    for i,char in enumerate(text):
        width=2 if ord(char)>0xffff else 1
        if size+width>MESSAGE_LIMIT:
            yield text[start:i]; start=i; size=0
        size+=width
    if start<len(text): yield text[start:]


async def answer(m,text,markup=None):
    chunks=list(split_message(text))
    if not chunks: return
    for i,chunk in enumerate(chunks):
        if i==len(chunks)-1 and markup is not None: await m.answer(chunk,reply_markup=markup)
        else: await m.answer(chunk)


async def send_screen(m, blocks, markup=None):
    page=[]; size=0
    for i,block in enumerate(blocks):
        text,_=block.render(); length=text_size(text)
        if page and size+2+length>MESSAGE_LIMIT:
            await m.answer(**as_list(*page,sep='\n\n').as_kwargs())
            page=[]; size=0
        if length>MESSAGE_LIMIT:
            await answer(m,text,markup if i==len(blocks)-1 else None)
        else:
            size+=length+(2 if page else 0); page.append(block)
    if page:
        await m.answer(**as_list(*page,sep='\n\n').as_kwargs(),reply_markup=markup)

@asynccontextmanager
async def processing(m):
    async def pulse():
        status=None
        try:
            for i in range(1000):
                with suppress(Exception): await m.bot.send_chat_action(m.chat.id,'typing')
                if i==2:
                    with suppress(Exception): status=await m.answer('Обрабатываю запрос…')
                await asyncio.sleep(4)
        finally:
            if status is not None:
                with suppress(Exception): await status.delete()
    task=asyncio.create_task(pulse())
    try: yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError): await task


async def send_list(m, rows, screen, buttons, extra=()):
    # Bound keyboard size; every batch carries its own object buttons.
    for i in range(0,max(1,len(rows)),8):
        batch=rows[i:i+8]
        keys=[row for item in batch for row in buttons(item)]
        if i+8>=len(rows): keys.extend(extra)
        keys.append([('Главное меню','ui:menu')])
        await send_screen(m,screen(batch),ui_keyboard(keys))


def build_router(settings,sessions,agent,llm,rag,redis):
    r=Router(); r.message.filter(F.chat.type==ChatType.PRIVATE)
    if redis is not None:
        middleware=SecurityMiddleware(settings,sessions,redis)
        r.message.outer_middleware(middleware); r.callback_query.outer_middleware(middleware)
    async def account(m,s):
        u=await s.get(User,m.from_user.id); require(u,'Сначала /start или /join КОД КЛАСС ИМЯ.'); f=await s.get(Family,u.family_id); return u,f
    async def execute(m, fn, screen=None, clarify=None):
        try:
            async with sessions.begin() as s:
                u,f=await account(m,s); result=await fn(Services(s,u,f,getattr(settings,'task_recovery_days',14)))
            if screen is not None:
                await send_screen(m, screen(result))
            elif result is not None:
                await answer(m, result)
        except DomainError as e:
            if clarify and e.code=='clarification_required': await talk(m,'Выберите школьника.',direct_tool=clarify)
            else: await m.answer(str(e))
        except (ValueError,TypeError): await m.answer('Проверьте формат команды. /help')
        except Exception: await m.answer('Сервис временно недоступен. Попробуйте еще раз.')
    @r.message(Command('menu'))
    @r.message(F.text == views.BACK)
    @r.message(CommandStart())
    async def start(m:Message):
        if redis is not None: await redis.delete(f'ui:prompt:{m.from_user.id}')
        async with sessions() as s:
            u=await s.get(User,m.from_user.id); selected=None
            if u and u.role=='parent' and u.selected_child:
                family=await s.get(Family,u.family_id)
                svc=Services(s,u,family)
                selected=next((x['label'] for x in await svc.children() if x['id']==u.selected_child),None)
        if u:
            screen = Text(Bold('🐰 Зайчик'), '\nВыбран: '+selected if selected else '', '\nВыберите раздел, напишите вопрос или отправьте голосовое.')
            await m.answer(**screen.as_kwargs(), reply_markup=views.main_keyboard(u.role))
        else:
            await m.answer(**views.WELCOME.as_kwargs(), reply_markup=views.START_KEYBOARD)

    @r.message(F.text == views.HAVE_CODE)
    async def join_help(m: Message):
        await m.answer(**views.JOIN_HELP.as_kwargs())

    async def create_family(m,name):
        try:
            async with sessions.begin() as s: await Accounts(s,settings).register_parent(m.from_user.id,name,settings.default_city,settings.timezone)
            if redis is not None: await redis.delete(f'ui:prompt:{m.from_user.id}')
            screen = Text(Bold('🐰 Семья создана'), '\n\nПригласите школьника командой /invite.')
            await m.answer(**screen.as_kwargs(), reply_markup=views.main_keyboard('parent'))
        except DomainError as e: await m.answer(str(e)+' /register_parent Имя')

    @r.message(Command('register_parent'))
    @r.message(F.text == views.REGISTER)
    async def register(m:Message):
        name=args(m)
        if name: return await create_family(m,name)
        if redis is None: return await m.answer('Введите своё имя или псевдоним: /register_parent Анна')
        async with sessions() as s: existing=await s.get(User,m.from_user.id)
        if existing: return await m.answer('Аккаунт уже зарегистрирован. /my_name Имя')
        await ask_reply(m,'Зайчик · регистрация родителя\nКак вас зовут? Напишите имя или псевдоним, или «отмена».')
    @r.message(Command('invite','invite_parent'))
    async def invite(m:Message):
        try:
            role='parent' if (m.text or '').split()[0].split('@')[0]=='/invite_parent' else 'child'
            async with sessions.begin() as s: token=await Accounts(s,settings).invite(m.from_user.id,role)
            command = f'/join {token} 6 <имя>' if role == 'child' else f'/join {token} <имя>'
            screen = Text(Bold('🔑 Приглашение в семью'), '\nДействует 30 минут. Передайте только члену семьи.',
                          '\n\n', Code(command), '\nЗамените 6 на класс, а <имя> — на имя или псевдоним школьника (например, Саша).' if role == 'child' else 'Замените <имя> на имя или псевдоним родителя.')
            await m.answer(**screen.as_kwargs())
        except DomainError as e: await m.answer(str(e))
    @r.message(Command('join'))
    async def join(m:Message):
        try:
            parts=args(m).split(maxsplit=2)
            require(len(parts)>=2,'Школьник: /join КОД КЛАСС ИМЯ. Родитель: /join КОД ИМЯ.')
            grade=int(parts[1]) if parts[1].isdecimal() else None
            require(grade is None or (len(parts)==3 and 1<=grade<=11),'Школьник: /join КОД КЛАСС ИМЯ (класс от 1 до 11).')
            name=parts[2] if grade is not None else ' '.join(parts[1:])
            async with sessions.begin() as s: role=await Accounts(s,settings).join(m.from_user.id,name,parts[0],grade)
            screen = Text(Bold('🐰 Вы в семье'), '\nРоль — ', views.ROLE_NAMES[role], '.')
            await m.answer(**screen.as_kwargs(), reply_markup=views.main_keyboard(role))
        except (ValueError,DomainError) as e: await m.answer(str(e))
    @r.message(Command('name'))
    async def rename(m:Message):
        try:
            async with sessions.begin() as s:
                u,f=await account(m,s); name=await Services(s,u,f).rename_child(args(m))
            if redis is not None: await redis.delete(f'chat:{m.from_user.id}')
            await m.answer(f'Имя школьника сохранено: {name}.')
        except DomainError as e:
            if e.code=='clarification_required': await children(m)
            else: await m.answer(str(e))
    @r.message(Command('my_name'))
    async def own_name(m:Message):
        async def change(svc): return 'Ваше имя сохранено: '+await svc.rename_self(args(m))+'.'
        await execute(m,change)
        if redis is not None: await redis.delete(f'chat:{m.from_user.id}')

    @r.message(Command('parents'))
    @r.message(F.text == views.PARENTS)
    async def parents_screen(m:Message):
        try:
            async with sessions() as s:
                u,f=await account(m,s); rows=await Services(s,u,f).parent_profiles()
            await send_list(m,rows,views.parents_screen,lambda x:[[('Назвать '+x['label'],f"ui:parent_alias:{x['id']}")]] if redis is not None else [])
        except DomainError as e: await m.answer(str(e))
        except Exception: await m.answer('Не удалось получить список родителей.')

    @r.message(Command('parent_name'))
    async def parent_name(m:Message):
        name,sep,alias=args(m).partition('|')
        if not sep or not name.strip() or not alias.strip():
            return await m.answer('Формат: /parent_name Имя | Мама. Для сброса: /parent_name Мама | сброс. Список: /parents.')
        async def change(svc):
            rows=await svc.parent_profiles(); query=name.strip().casefold()
            matches=[x for x in rows if query in (x['label'].casefold(),x['name'].casefold())]
            require(len(matches)==1,'Выберите конкретного родителя в /parents.')
            result=await svc.set_parent_alias(matches[0]['id'],None if alias.strip().casefold()=='сброс' else alias.strip())
            return 'Обращение сохранено: '+result['label']+'.'
        await execute(m,change)
        if redis is not None: await redis.delete(f'chat:{m.from_user.id}')

    @r.message(Command('invites'))
    async def invitations(m:Message):
        try:
            async with sessions.begin() as s: rows=await Accounts(s,settings).invitations(m.from_user.id)
            await answer(m,'Активные приглашения:\n'+'\n'.join(f'{x["id"]} · {views.ROLE_NAMES[x["role"]]} · до {x["expires_at"]}' for x in rows)+'\n/revoke_invite ID' if rows else 'Активных приглашений нет.')
        except DomainError as e: await m.answer(str(e))
    @r.message(Command('revoke_invite'))
    async def revoke_invite(m:Message):
        try:
            async with sessions.begin() as s: await Accounts(s,settings).revoke(m.from_user.id,args(m))
            await m.answer('Приглашение отозвано.')
        except DomainError as e: await m.answer(str(e))

    @r.message(Command('delete_account','delete_family'))
    async def delete_request(m:Message):
        mode='family' if (m.text or '').split()[0].split('@')[0]=='/delete_family' else 'account'
        try:
            async with sessions.begin() as s: fid,members,ids,whole=await deletion_scope(s,m.from_user.id,mode)
            token=secrets.token_urlsafe(12); key=f'security:delete:{m.from_user.id}'
            await redis.set(key,json.dumps({'digest':hashlib.sha256(token.encode()).hexdigest(),'family':fid,'members':members,'mode':mode}),ex=settings.deletion_confirmation_seconds)
            scope='всю семью и данные всех ее участников' if whole else 'ваш аккаунт, созданные вами и назначенные вам поручения/события, ваши учебные данные и документы'
            await m.answer(f'Необратимое действие: удалить {scope}. Удаляются связанные записи и временный контекст семьи. Общие покупки и старые учебники без автора сохраняются при удалении только аккаунта. Копии в чужих сообщениях, Telegram и резервных копиях не удаляются.\nПодтвердите: /delete_confirm {token}\nОтмена: /delete_cancel')
        except DomainError as e: await m.answer(str(e))
    @r.message(Command('delete_cancel'))
    async def delete_cancel(m:Message):
        await redis.delete(f'security:delete:{m.from_user.id}'); await m.answer('Удаление отменено.')
    @r.message(Command('delete_confirm'))
    async def delete_confirm(m:Message):
        key=f'security:delete:{m.from_user.id}'
        try:
            raw=await redis.get(key); require(raw,'Подтверждение отсутствует или истекло.')
            p=json.loads(raw); require(secrets.compare_digest(p['digest'],hashlib.sha256(args(m).encode()).hexdigest()),'Неверный код подтверждения.')
            async with sessions.begin() as s:
                members=await erase(s,m.from_user.id,p['mode'],p['family'],p['members'])
                keys=[k for uid in members for k in (f'chat:{uid}',f'security:delete:{uid}',f'rag:delete:{uid}',f'ui:prompt:{uid}')]
                await redis.delete(*keys)  # fail closed before committing DB erasure
            await m.answer('Данные удалены из приложения. /start')
        except DomainError as e: await m.answer(str(e))
    @r.message(Command('help'))
    @r.message(F.text == views.HELP)
    async def help_cmd(m: Message):
        await m.answer(**views.HELP_SCREEN.as_kwargs())

    @r.message(Command('children'))
    @r.message(F.text == views.CHILDREN)
    async def children(m: Message):
        try:
            async with sessions() as s:
                u,f=await account(m,s); svc=Services(s,u,f); rows=await svc.children(); selected=await svc.selected_child()
            await send_list(m,rows,views.children_screen,lambda x:[[('✓ '+x['label'] if x['id']==selected else 'Выбрать '+x['label'],f"ui:child:{x['id']}")]],[[('Сбросить выбор','ui:child_clear')],[('Пригласить: /invite','ui:invite_help')]])
        except DomainError as e: await m.answer(str(e))
        except Exception: await m.answer('Не удалось получить школьников.')

    @r.message(Command('tasks'))
    @r.message(F.text == views.TASKS)
    async def tasks(m: Message):
        try:
            async with sessions.begin() as s:
                u,f=await account(m,s); svc=Services(s,u,f,getattr(settings,'task_recovery_days',14)); role=u.role
                rows=await svc.tasks(args(m) or None)
                if role=='parent': rows.extend(await svc.review_tasks(args(m) or None))
            def buttons(x):
                oid=x['id']; attempt=x.get('attempt',0)
                if role=='child': return [[(f'✓ Выполнено №{oid}',f'ui:done:{oid}:{attempt}')]]
                if x.get('status')=='done': return [[(f'Подтвердить №{oid}',f'ui:confirm:{oid}:{attempt}'),(f'Вернуть №{oid}',f'ui:reject:{oid}:{attempt}')]]
                return []
            await send_list(m,rows,views.tasks_screen,buttons,[[('Выбрать школьника','ui:children')]] if role=='parent' else [])
        except DomainError as e:
            if e.code=='clarification_required': await children(m)
            else: await m.answer(str(e))
        except Exception: await m.answer('Не удалось получить поручения.')

    @r.message(Command('shopping'))
    @r.message(F.text == views.SHOPPING)
    async def shopping(m: Message):
        try:
            async with sessions() as s:
                u,f=await account(m,s); rows=await Services(s,u,f).shopping()
            await send_list(m,rows,views.shopping_screen,lambda x:([[(f"Куплено №{x['id']}",f"ui:buy:{x['id']}")]] if not x['purchased'] else [])+ [[(f"Удалить №{x['id']}",f"ui:shop_delete:{x['id']}:{int(x['purchased'])}")]],[[('Добавить товар','ui:shop_add')]])
        except DomainError as e: await m.answer(str(e))
        except Exception: await m.answer('Не удалось получить покупки.')

    @r.message(Command('reminders'))
    @r.message(F.text == views.REMINDERS)
    async def reminders(m:Message):
        try:
            async with sessions() as s:
                u,f=await account(m,s); rows=await Services(s,u,f).reminders()
            repeat={'once':'разово','daily':'ежедневно','weekly':'еженедельно','weekdays':'по дням недели'}
            def screen(batch):
                return [Text(Bold('⏰ Напоминания'))]+[Text(Bold(x['title']),f"\n№{x['id']} · {x['day']} · {x['time']} · {repeat.get(x['recurrence'],x['recurrence'])}") for x in batch] if batch else [Text('Нет активных напоминаний.')]
            await send_list(m,rows,screen,lambda x:[[(f"Изменить №{x['id']}",f"ui:rem_edit:{x['id']}:{x['version']}"),(f"Отменить №{x['id']}",f"ui:rem_cancel:{x['id']}:{x['version']}")]],[[('Создать напоминание','ui:rem_add')]])
        except DomainError as e: await m.answer(str(e))
        except Exception: await m.answer('Не удалось получить напоминания.')

    @r.message(Command('settings'))
    @r.message(F.text == views.SETTINGS)
    async def preferences(m:Message):
        try:
            async with sessions() as s: u,f=await account(m,s)
            await m.answer('⚙️ Настройки\nОзвучивание: '+('включено' if u.voice_reply else 'выключено')+'\n'+('Изменить своё имя: /name Имя' if u.role=='child' else 'Изменить имя школьника: выберите его в /children, затем /name Имя')+'\nСвоё имя: /my_name Имя'+('\nМои родители: /parents' if u.role=='child' else ''),reply_markup=ui_keyboard([[('Выключить озвучивание' if u.voice_reply else 'Включить озвучивание',f'ui:voice:{int(not u.voice_reply)}')],[('Продолжить диалог','ui:resume'),('Отменить диалог','ui:cancel')],[('Согласования календаря','ui:approvals')],[('Главное меню','ui:menu')]]))
        except DomainError as e: await m.answer(str(e))

    @r.message(Command('approvals'))
    async def approvals(m:Message):
        try:
            async with sessions() as s:
                u,f=await account(m,s); rows=await Services(s,u,f).pending_event_changes()
                # Only event creator can approve; requests initiated by actor are read-only.
                from app.domain.models import EventChange, Event
                allowed=set()
                for x in rows:
                    change=await s.get(EventChange,x['id']); event=await s.get(Event,change.event_id)
                    if event and event.creator_id==u.id: allowed.add(x['id'])
            if not rows: await m.answer('Нет ожидающих согласований.')
            for x in rows:
                await m.answer(f"№{x['id']} · {x['title']} · {x['action']} · {x['new_time'] or 'отмена'}",reply_markup=approval_keyboard(x['id']) if x['id'] in allowed else None)
        except DomainError as e: await m.answer(str(e))
        except Exception: await m.answer('Не удалось получить согласования.')

    @r.message(Command('done'))
    async def done(m:Message):
        if args(m).isdigit(): await execute(m,lambda svc:svc.done(int(args(m))), views.action_screen)
        elif args(m): await talk(m,'Выберите поручение.',direct_tool=('mark_task_done',{},args(m)))
        else:
            try:
                async with sessions() as s: u,f=await account(m,s); require(u.role=='child','Только школьник может отметить выполнение.')
                await tasks(m)
            except DomainError as e: await m.answer(str(e))
    @r.message(Command('confirm'))
    async def confirm(m:Message):
        ident,_,comment=args(m).partition(' ')
        await execute(m,lambda svc:svc.confirm(int(ident),comment), views.action_screen)
    @r.message(Command('approve','reject'))
    async def approve(m:Message): await execute(m,lambda svc:svc.approve(int(args(m)),(m.text or '').split()[0].split('@')[0]=='/approve'), views.action_screen)
    @r.message(Command('comment'))
    async def comment_task(m:Message):
        ident,_,comment=args(m).partition(' ')
        await execute(m,lambda svc:svc.comment_task(int(ident),comment,source_message_id=m.message_id),views.action_screen)

    @r.message(Command('notifications'))
    async def notifications(m:Message):
        parts=args(m).split()
        if len(parts)>2: return await m.answer('Формат: /notifications [pending|sent|failed|cancelled] [страница]')
        status=parts.pop(0) if parts and not parts[0].isdigit() else None
        try:
            page=int(parts[0]) if len(parts)==1 else 1
            if len(parts)>1: raise ValueError
        except ValueError: return await m.answer('Укажите номер страницы.')
        await execute(m,lambda svc:svc.notifications(status,page),views.notifications_screen)

    @r.message(Command('retry_notification'))
    async def retry_notification(m:Message):
        await execute(m,lambda svc:svc.retry_notification(int(args(m))))

    @r.message(Command('reports'))
    @r.message(F.text == views.REPORTS)
    async def reports(m: Message):
        from app.domain.reporting import report_dates
        parts=args(m).split(); params={}
        if parts and parts[0] not in ('day','week','month','custom'):
            params['child_id']=parts.pop(0)
        if parts:
            params['period']=parts.pop(0)
            if params['period']=='custom' and len(parts)==2:
                params['start'],params['end']=parts; parts=[]
            if parts or params['period'] not in ('day','week','month','custom'):
                return await m.answer('Выберите школьника в /children. Формат: /reports [day|week|month|custom YYYY-MM-DD YYYY-MM-DD]')
        async def get(svc):
            report_dates(svc.today,params.get('start'),params.get('end'),params.get('period','week'))
            return await svc.reports(**params)
        await execute(m,get,views.reports_screen,clarify=('get_reports',params))

    @r.message(Command('schedule'))
    @r.message(F.text == views.SCHEDULE)
    async def schedule(m:Message):
        async def get(svc):
            if hasattr(agent.registry,'calendar_events'): return await agent.registry.calendar_events(svc,svc.today.isoformat(),7)
            events=await svc.events(svc.today.isoformat(),7)
            for i in range(7): events.extend(await (agent.registry.diary_for(svc) if hasattr(agent.registry,'diary_for') else agent.registry.diary).schedule(svc.today+timedelta(days=i)))
            return sorted(events,key=lambda e:e['time'][:16])
        async with processing(m): await execute(m,get,views.schedule_screen)
    @r.message(Command('weather'))
    @r.message(F.text == views.WEATHER)
    async def weather_cmd(m: Message):
        async with processing(m): await execute(m,lambda svc:weather(svc.f.city,svc.today.isoformat()),views.weather_screen)

    @r.message(Command('today'))
    @r.message(F.text == views.TODAY)
    async def today(m:Message):
        async def get(svc):
            day = svc.today
            if hasattr(agent.registry,'calendar_events'): events=await agent.registry.calendar_events(svc,day.isoformat())
            else:
                events = await svc.events(day.isoformat())
                events.extend(await (agent.registry.diary_for(svc) if hasattr(agent.registry,'diary_for') else agent.registry.diary).schedule(day))
                events.sort(key=lambda event: event['time'][:16])
            try:
                forecast = await weather(svc.f.city, day.isoformat())
            except Exception:
                forecast = None
            return day, events, forecast
        async with processing(m): await execute(m,get,views.today_screen)
    @r.message(Command('voice'))
    async def voice_setting(m:Message):
        async def toggle(svc): svc.u.voice_reply=not svc.u.voice_reply; return 'Озвучивание '+('включено' if svc.u.voice_reply else 'выключено')
        await execute(m,toggle)
    @r.message(Command('forget'))
    async def forget(m:Message):
        await talk(m,'/forget'); await redis.delete(f'chat:{m.from_user.id}',f'ui:prompt:{m.from_user.id}')
    @r.message(Command('demo'))
    async def demo(m:Message):
        try:
            code=settings.demo_access_code.get_secret_value()
            require(settings.demo_mode and len(code)>=12 and code!='change-this-demo-code' and secrets.compare_digest(args(m),code),'Демо отключено или неверный код.')
            async with sessions.begin() as s:
                u=await s.get(User,m.from_user.id)
                if not u:
                    fid=await Accounts(s,settings).register_parent(m.from_user.id,'Родитель',settings.default_city,settings.timezone,demo=True)
                    u=await s.get(User,m.from_user.id); f=await s.get(Family,fid)
                    token=await Accounts(s,settings).invite(u.id,'child')
                    result=f'Демосемья создана. Подключите отдельный аккаунт школьника: /join {token} 6 Саша. Затем повторите /demo с кодом для заполнения данных.'
                else:
                    f=await s.get(Family,u.family_id); require(f and f.is_demo and u.role=='parent','Демо доступно только отдельной демосемье. Не смешивайте реальные и демонстрационные данные.')
                    svc=Services(s,u,f,getattr(settings,'task_recovery_days',14)); children=await svc.children()
                    if not children:
                        result='Сначала подключите демо-школьника через /invite и /join.'
                    else:
                        cid=children[0]['id']; await seed_demo(svc,cid); existing=await s.scalar(select(Task.id).where(Task.family_id==f.id,Task.description=='Демо: помыть посуду'))
                        if existing: result='Демо уже заполнено. Дневник доступен в /today и /schedule.'
                        else:
                            await svc.create_task('Демо: помыть посуду',svc.today.isoformat(),'19:00',cid,'daily',reminder=30)
                            await svc.add_item('Молоко'); await svc.add_item('Хлеб')
                            dt=datetime.now(ZoneInfo(f.timezone))+timedelta(hours=1)
                            await svc.create_event('Демо: математика',dt.isoformat(),'school',cid); await svc.create_event('Демо: семейная прогулка',(dt+timedelta(hours=2)).isoformat())
                            result='Демо заполнено. /today, /tasks, /shopping.'
            await answer(m,result)
        except DomainError as e: await m.answer(str(e))
    async def child_names_in_answer(u,f,result):
        if not re.search(r'\b[0-9a-f]{32}\b',result): return result
        async with sessions() as s:
            svc=Services(s,u,f); rows=await (svc.children() if u.role=='parent' else svc.parent_profiles())
        for row in rows:
            result=result.replace(row['id'],row['label'])
        return result

    async def send_agent_result(m,u,result,show_suspended=False):
        row=await agent.flows.active(u)
        markup=flow_keyboard(row) if row and flow_prompt(row) in result else None
        if markup is None and u.role=='child':
            match=re.search(r'/study_ready (\d+)',result)
            if match:
                # The model text cannot grant access; verify the session in the domain.
                async with sessions() as s:
                    actor,f=await account(m,s)
                    try:
                        lesson=await agent.registry.tutor.resume(Services(s,actor,f),int(match[1]))
                        markup=study_keyboard(lesson['session_id'],lesson['status'])
                    except DomainError: pass
        await answer(m,result,markup)
        if show_suspended:
            rows=await agent.flows.suspended(u)
            if rows: await m.answer('Отложенные сценарии:',reply_markup=resume_keyboard(rows))

    async def talk(m,text,*,direct_tool=None):
        if not text.strip(): await m.answer('Не удалось распознать запрос.'); return
        if len(text)>settings.max_input_chars: await m.answer('Запрос слишком длинный.'); return
        key=f'chat:{m.from_user.id}'
        try:
            async with sessions() as s: u,f=await account(m,s)
            async with redis.lock(f'lock:{m.from_user.id}',timeout=settings.agent_timeout+60,blocking_timeout=1):
                history=json.loads(await redis.get(key) or '[]')
                async with processing(m):
                    result=await agent.run(u,f,text,history,request_id=f"telegram:{m.chat.id}:{m.message_id}",direct_tool=direct_tool)
                row=await agent.flows.active(u)
                waiting=bool(row and flow_prompt(row) in result) or 'Ожидается решение родителя.' in result
                if waiting or text.startswith(('/new','/pause','/cancel','/forget')):
                    # Incomplete intent lives in PostgreSQL, never resurrect it from Redis history.
                    await redis.delete(key)
                elif not text.startswith('/'):
                    history=(history+[{'role':'user','content':redact_text(text,model_secrets(settings))},{'role':'assistant','content':redact_text(result,model_secrets(settings))}])[-8:]
                    await redis.set(key,json.dumps(history,ensure_ascii=False),ex=86400)
                result=await child_names_in_answer(u,f,result)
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
        if command=='/cancel' and redis is not None and await redis.delete(f'ui:prompt:{m.from_user.id}'):
            await m.answer('Действие отменено.'); return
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
                async with processing(c.message):
                    result=await agent.run(u,f,'',[],request_id=f'telegram-callback:{c.id}',action=action)
                # State revision/ownership prevents a second execution even from a new callback ID.
                await send_agent_result(c.message.model_copy(update={'from_user':c.from_user}),u,await child_names_in_answer(u,f,result))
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
                u,f=await account(c,s); result=await Services(s,u,f,getattr(settings,'task_recovery_days',14)).approve(int(match[1]),match[2]=='yes')
            await send_screen(c.message,views.action_screen(result))
            try: await c.message.edit_reply_markup(reply_markup=None)
            except Exception: pass
        except DomainError as e: await c.message.answer(str(e))
        except Exception: await c.message.answer('Не удалось проверить согласование. Повторите позже.')
    async def study_action(m,action,session_id=None,number=None,response=None):
        tutor=agent.registry.tutor
        token=trace_context.set(UsageTrace())
        try:
            async with sessions.begin() as s:
                u,f=await account(m,s); svc=Services(s,u,f)
                if action=='list':
                    result=await tutor.pending(svc)
                elif action=='answer':
                    result=await tutor.submit(svc,session_id,number,response)
                else:
                    result=await getattr(tutor,action)(svc,session_id)
            if action=='list':
                rows=result['sessions']
                await send_list(m,rows,lambda batch:[Text('Учебные сессии:')]+[Text(f"№{x['session_id']} · {x['topic']} · {x['answered']}/{x['total']}") for x in batch] if batch else [Text('Нет незавершённых занятий. /homework тема')],lambda x:[[(f"Продолжить №{x['session_id']}",f"ui:study_resume:{x['session_id']}")]])
                return
            if result['status']=='EVALUATING':
                # Commit the final answer before the fallible external model call.
                try:
                    async with sessions.begin() as s:
                        u,f=await account(m,s); grade=await tutor.evaluate(Services(s,u,f),session_id)
                    result={'status':'COMPLETED','result':grade,'session_id':session_id}
                except Exception:
                    await m.answer(f'Все ответы сохранены. Проверка временно недоступна. /study_resume {session_id} — повторить проверку.'); return
            status=result['status']; sid=result['session_id']
            if status=='QUESTIONING':
                await m.answer(f"Учёба #{sid} · вопрос {result['number']}/{result['total']}\n{result['question']}\n\nОтветь на это сообщение или /study_answer {sid} {result['number']} твой ответ.",reply_markup=ForceReply())
                await m.answer('Управление занятием:',reply_markup=study_keyboard(sid,status))
            elif status=='EXPLAINING':
                sources='\n'.join(f"{x['title']}, стр. {x['page']}" for x in result.get('sources',[]))
                await answer(m,(result.get('explanation') or 'Старое объяснение не сохранено.')+('\nНайденные материалы учебников:\n'+sources if sources else '\nМатериалы учебника не найдены или недоступны; объяснение основано на общих знаниях модели.')+f'\n\nГотов? /study_ready {sid}\nДругое объяснение: /study_explain {sid}\nОтмена: /study_cancel {sid}',study_keyboard(sid))
            elif status=='COMPLETED':
                grade=result['result']; percent=grade.get('percent',round(100*grade['score']/grade['max_score']))
                await answer(m,f"Результат: {grade['score']}/{grade['max_score']} ({percent}%)\nПо вопросам: {', '.join(map(str,grade.get('points',[])))}\n{grade.get('feedback','')}\n{grade.get('recommendations','')}\nПовторить тему: /homework тема")
            elif status=='CANCELLED': await m.answer(f'Учебная сессия №{sid} отменена. /homework тема')
            else: await m.answer(f'Сессия ещё не подготовлена. /study_resume {sid}')
        except DomainError as e: await m.answer(str(e))
        except Exception: await m.answer('Учебный сервис временно недоступен. /study — проверить сохранённые занятия.')
        finally: trace_context.reset(token)

    @r.message(Command('study','study_ready','study_resume','study_explain','study_cancel','study_answer'))
    async def study_command(m:Message):
        command=(m.text or '').split()[0].split('@')[0]
        if command=='/study': await study_action(m,'list'); return
        parts=args(m).split(maxsplit=2)
        try:
            sid=int(parts[0]); require(sid>0)
            if command=='/study_answer':
                require(len(parts)==3)
                async with processing(m): await study_action(m,'answer',sid,int(parts[1]),parts[2])
                return
            require(len(parts)==1)
        except (ValueError,IndexError,DomainError):
            await m.answer('Формат: /study_answer ID НОМЕР ОТВЕТ или /study_resume ID.'); return
        async with processing(m):
            await study_action(m,{'/study_ready':'ready','/study_resume':'resume','/study_explain':'reexplain','/study_cancel':'cancel'}[command],sid)

    async def study_reply(m,text):
        quoted=m.reply_to_message
        if not quoted or not quoted.from_user or quoted.from_user.id!=m.bot.id: return False
        match=re.match(r'^Учёба #(\d+) · вопрос (\d+)/\d+\n',quoted.text or '')
        if not match: return False
        async with processing(m): await study_action(m,'answer',int(match[1]),int(match[2]),text)
        return True

    @r.message(Command('homework'))
    @r.message(F.text == views.HOMEWORK)
    async def homework(m:Message):
        if args(m): await talk(m,'Помоги разобраться в теме: '+args(m),direct_tool=('explain_homework_topic',{'topic':args(m)}))
        else: await m.answer(**views.HOMEWORK_SCREEN.as_kwargs(),reply_markup=ui_keyboard([[('Мои занятия','ui:study')]]))
    @r.message(F.voice)
    async def voice(m:Message):
        try:
            async with sessions() as s: await account(m,s)
            require(m.voice.duration<=120 and m.voice.file_size is not None and m.voice.file_size<=settings.max_voice_bytes,'Голосовое сообщение слишком большое.')
            async with processing(m):
                data=io.BytesIO(); await m.bot.download(m.voice,destination=data); require(0<len(data.getvalue())<=settings.max_voice_bytes,'Пустое аудио или превышен лимит.'); text=await llm.transcribe(data.getvalue())
            require(len(text.strip())<=settings.max_input_chars,'Распознанный текст слишком длинный.')
            if not await ui_reply(m,text) and not await study_reply(m,text): await talk(m,text)
        except DomainError as e: await m.answer(str(e))
        except Exception: await m.answer('Не удалось распознать голосовое сообщение.')
    @r.message(Command('books'))
    @r.message(F.text == views.BOOKS)
    async def books(m:Message):
        async def get(svc):
            docs=await rag.list_documents(svc.s,svc.u)
            if not docs:
                return 'В семье пока нет учебников. Отправьте PDF с подписью: 6 | Математика.'
            states={'pending':'в очереди','indexing':'индексируется','ready':'готов','failed':'ошибка'}
            lines=['Учебники семьи:']
            for d in docs:
                metadata=f'{d.grade} класс, {d.subject}' if d.grade and d.subject else 'предмет/класс не указаны'
                lines.append(f'{d.id}. {d.title} — {metadata} — {states[d.status]} ({d.indexed_count}/{d.chunk_count})'+(f'\n{d.error}' if d.error else ''))
            lines.append('Удалить: /book_delete ID. При ошибке загрузите исходный PDF повторно.')
            return '\n'.join(lines)
        await execute(m,get)

    @r.message(Command('book_delete'))
    async def book_delete(m:Message):
        try:
            ident=int(args(m))
            require(ident>0,'Укажите ID учебника: /book_delete ID.')
            async with sessions() as s:
                u,_=await account(m,s)
                doc=next((d for d in await rag.list_documents(s,u) if d.id==ident),None)
                require(doc,'Учебник не найден.')
            await redis.set(f'rag:delete:{m.from_user.id}',str(ident),ex=settings.deletion_confirmation_seconds)
            await m.answer(f'Удалить учебник «{doc.title}» для всей семьи?\nДля подтверждения: /book_delete_confirm {ident}')
        except DomainError as e: await m.answer(str(e))
        except (ValueError,TypeError): await m.answer('Укажите ID учебника: /book_delete ID.')
        except Exception: await m.answer('Сервис временно недоступен.')

    @r.message(Command('book_delete_confirm'))
    async def book_delete_confirm(m:Message):
        async def remove(svc):
            ident=int(args(m)); require(ident>0,'Укажите ID учебника.')
            key=f'rag:delete:{m.from_user.id}'
            require(await redis.get(key)==str(ident),'Подтверждение отсутствует или истекло. /book_delete ID')
            await rag.delete_document(svc.s,svc.u,ident)
            await redis.delete(key)
            return 'Учебник удалён из базы знаний семьи.'
        await execute(m,remove)

    @r.message(F.document)
    async def document(m:Message):
        try:
            async with sessions() as s: await account(m,s)
            subject,grade=parse_metadata(m.caption)
            doc=m.document
            require((doc.file_name or '').lower().endswith('.pdf') and doc.file_size is not None and doc.file_size<=settings.max_pdf_bytes,f'Загрузите PDF до {settings.max_pdf_bytes//1024//1024} МБ.')
            data=io.BytesIO(); await m.bot.download(doc,destination=data)
            require(len(data.getvalue())<=settings.max_pdf_bytes and data.getvalue().startswith(b'%PDF-'),'Файл не является PDF.')
            async with sessions.begin() as s:
                u,_=await account(m,s)
                book,queued=await rag.ingest(s,u,doc.file_name,data.getvalue(),subject,grade)
                ident,count=book.id,book.chunk_count
            if queued:
                await m.answer(f'Учебник №{ident} принят в очередь: {count} фрагментов. Статус: /books. Не загружайте личные документы: текст учебника обрабатывается внешней моделью.')
            else:
                await m.answer(f'Этот PDF уже есть в вашей семье (№{ident}). Повторная индексация не запущена. /books')
        except DomainError as e: await m.answer(str(e))
        except Exception: await m.answer('Не удалось принять PDF. Попробуйте позже.')
    async def ask_reply(m,prompt,*,parent_id=None):
        require(redis is not None,'Сервис диалога недоступен.')
        message=await m.answer(prompt,reply_markup=ForceReply())
        value=str(message.message_id) if parent_id is None else json.dumps({'message':str(message.message_id),'parent_id':parent_id})
        await redis.set(f'ui:prompt:{m.from_user.id}',value,ex=900)

    async def ui_reply(m,text):
        quoted=m.reply_to_message
        if not quoted or not quoted.from_user or quoted.from_user.id!=m.bot.id: return False
        prompt=quoted.text or ''
        if not prompt.startswith('Зайчик · '): return False
        key=f'ui:prompt:{m.from_user.id}'
        stored=await redis.get(key) if redis is not None else None
        payload=json.loads(stored) if stored and stored.startswith('{') else {}
        if (payload.get('message') if payload else stored)!=str(quoted.message_id):
            await m.answer('Запрос устарел или отменён. Откройте раздел заново.'); return True
        await redis.delete(key)
        if text.strip().casefold() in ('отмена','cancel') and prompt.startswith('Зайчик · '):
            await m.answer('Действие отменено.'); return True
        if prompt=='Зайчик · регистрация родителя\nКак вас зовут? Напишите имя или псевдоним, или «отмена».':
            await create_family(m,text); return True
        if payload.get('parent_id') and prompt.startswith('Зайчик · обращение к родителю'):
            async def change(svc):
                result=await svc.set_parent_alias(payload['parent_id'],None if text.strip().casefold()=='сброс' else text)
                return 'Обращение сохранено: '+result['label']+'.'
            await execute(m,change); await redis.delete(f'chat:{m.from_user.id}'); return True
        match=re.fullmatch(r'Зайчик · возврат №(\d+) / попытка (\d+)\nНапишите причину возврата или «отмена».',prompt)
        if match:
            await execute(m,lambda svc:svc.reject_task(int(match[1]),int(match[2]),text),views.action_screen); return True
        match=re.fullmatch(r'Зайчик · изменение напоминания №(\d+) / версия (\d+)\nОтветьте: ГГГГ-ММ-ДД ЧЧ:ММ или «отмена».',prompt)
        if match:
            async def edit(svc):
                ident,version=int(match[1]),int(match[2]); rule=await svc.reminder_target(ident)
                require(rule.version==version,'Напоминание изменилось. /reminders')
                parts=text.strip().split(); require(len(parts)==2,'Формат: ГГГГ-ММ-ДД ЧЧ:ММ. /reminders')
                await svc.edit_reminder(ident,rule.title,*parts,rule.recurrence,rule.weekdays)
                return 'Напоминание изменено.'
            await execute(m,edit); return True
        if prompt=='Зайчик · покупка\nНапишите названия товаров через запятую, или «отмена».':
            titles=[x.strip() for x in re.split(r'[,\n]',text) if x.strip()]
            if not 1<=len(titles)<=20 or any(len(x)>200 for x in titles):
                await m.answer('Укажите от 1 до 20 названий длиной до 200 символов. /shopping'); return True
            await talk(m,'Добавление покупок',direct_tool=('add_shopping_items',{'titles':titles})); return True
        if prompt=='Зайчик · напоминание\nНапишите, о чём и когда напомнить, или «отмена».':
            await talk(m,'/new Создай напоминание: '+text); return True
        return False

    @r.message(Command('return_task'))
    async def return_task(m:Message):
        parts=args(m).split(maxsplit=2)
        if len(parts)!=3: return await m.answer('Формат: /return_task ID ПОПЫТКА ПРИЧИНА. /tasks')
        await execute(m,lambda svc:svc.reject_task(int(parts[0]),int(parts[1]),parts[2]),views.action_screen)

    @r.callback_query(F.data.startswith('ui:'))
    async def ui_callback(c:CallbackQuery):
        if not isinstance(c.message,Message) or c.message.chat.type!=ChatType.PRIVATE or c.message.chat.id!=c.from_user.id:
            return await c.answer('Недоступно.',show_alert=True)
        parts=(c.data or '').split(':'); action=parts[1]; values=parts[2:]
        # The message belongs to the bot; use the authenticated callback actor, not its author.
        m=c.message.model_copy(update={'from_user':c.from_user,'text':None})
        await c.answer()
        try:
            async with sessions() as s: await account(c,s)
            if action in ('menu','children','study','study_later','invite_help','approvals','settings','reminders','shopping') and not values:
                if action=='menu': await start(m)
                elif action=='children': await children(m)
                elif action=='study': await study_action(m,'list')
                elif action=='study_later': await m.answer('Прогресс сохранён. /study — продолжить.',reply_markup=ui_keyboard([[('Мои занятия','ui:study')],[('Главное меню','ui:menu')]]))
                elif action=='invite_help': await m.answer('Создайте приглашение командой /invite.')
                elif action=='settings': await preferences(m)
                elif action=='reminders':
                    with suppress(Exception): await c.message.edit_reply_markup(reply_markup=None)
                    await reminders(m)
                elif action=='shopping':
                    with suppress(Exception): await c.message.edit_reply_markup(reply_markup=None)
                    await shopping(m)
                else: await approvals(m)
                return
            if action=='voice' and values in (['0'],['1']):
                async with sessions.begin() as s:
                    u,f=await account(c,s); u.voice_reply=values==['1']
                await preferences(m); return
            if action in ('resume','cancel') and not values:
                if action=='cancel' and await redis.delete(f'ui:prompt:{c.from_user.id}'):
                    await m.answer('Действие отменено.'); return
                # Callback ID, not the bot message ID, identifies this request.
                async with sessions() as s: u,f=await account(c,s)
                async with redis.lock(f'lock:{u.id}',timeout=settings.agent_timeout+60,blocking_timeout=1):
                    async with processing(m):
                        result=await agent.run(u,f,'/'+action,[],request_id=f'telegram-callback:{c.id}')
                    await redis.delete(f'chat:{u.id}')
                    await send_agent_result(m,u,await child_names_in_answer(u,f,result),show_suspended=action=='resume')
                return
            if action=='parent_alias' and len(values)==1:
                async with sessions() as s:
                    u,f=await account(c,s); rows=await Services(s,u,f).parent_profiles()
                row=next((x for x in rows if x['id']==values[0]),None); require(row,'Родитель не найден.')
                await ask_reply(m,'Зайчик · обращение к родителю '+row['name']+'\nНапишите имя, «сброс» или «отмена».',parent_id=row['id']); return
            if action in ('child','child_clear'):
                require((action=='child_clear' and not values) or (action=='child' and len(values)==1 and re.fullmatch(r'[0-9a-f]{32}',values[0])),'Кнопка устарела.')
                async with sessions.begin() as s:
                    u,f=await account(c,s); await Services(s,u,f).select_child(values[0] if values else None)
                if redis is not None: await redis.delete(f'chat:{c.from_user.id}',f'ui:prompt:{c.from_user.id}')
                await children(m); return
            if action in ('shop_add','rem_add') and not values:
                prompt={'shop_add':'покупка\nНапишите названия товаров через запятую','rem_add':'напоминание\nНапишите, о чём и когда напомнить'}[action]
                await ask_reply(m,'Зайчик · '+prompt+', или «отмена».'); return
            require(all(re.fullmatch(r'\d{1,10}',x) for x in values),'Кнопка устарела.')
            nums=list(map(int,values))
            if action in ('ready','explain','study_resume','study_cancel') and len(nums)==1:
                async with processing(m):
                    await study_action(m,{'ready':'ready','explain':'reexplain','study_resume':'resume','study_cancel':'cancel'}[action],nums[0])
                return
            if action in ('done','confirm','reject','rem_edit','rem_cancel','rem_stop') and len(nums)==2:
                oid,version=nums
                async with sessions.begin() as s:
                    u,f=await account(c,s); svc=Services(s,u,f)
                    if action=='done': result=await svc.done(oid,attempt=version)
                    elif action=='confirm': result=await svc.confirm(oid,attempt=version)
                    elif action=='reject':
                        svc.parent(); o,t=await svc.occurrence(oid)
                        require(t.active and o.status=='done' and o.attempt==version,'Поручение уже изменилось. /tasks')
                    elif action in ('rem_edit','rem_cancel'):
                        rule=await svc.reminder_target(oid); require(rule.version==version,'Напоминание изменилось. /reminders'); title=rule.title
                    else: result=await svc.cancel_reminder(oid,version=version)
                if action=='reject': await ask_reply(m,f'Зайчик · возврат №{oid} / попытка {version}\nНапишите причину возврата или «отмена».'); return
                if action=='rem_edit': await ask_reply(m,f'Зайчик · изменение напоминания №{oid} / версия {version}\nОтветьте: ГГГГ-ММ-ДД ЧЧ:ММ или «отмена».'); return
                if action=='rem_cancel':
                    await m.answer(f'Отменить напоминание «{title}»?',reply_markup=ui_keyboard([[('Да, отменить',f'ui:rem_stop:{oid}:{version}'),('Назад','ui:reminders')]])); return
                if action=='rem_stop':
                    with suppress(Exception): await c.message.edit_reply_markup(reply_markup=None)
                    await m.answer('Напоминание отменено.')
                else: await send_screen(m,views.action_screen(result))
            elif action=='buy' and len(nums)==1:
                async with sessions.begin() as s:
                    u,f=await account(c,s); await Services(s,u,f).change_item(nums[0],'buy')
                await m.answer('Покупка отмечена.')
            elif action in ('shop_delete','shop_remove') and len(nums)==2 and nums[1] in (0,1):
                async with sessions.begin() as s:
                    u,f=await account(c,s); svc=Services(s,u,f)
                    await svc.lock_shopping()
                    item=next((x for x in await svc.shopping() if x['id']==nums[0]),None)
                    require(item and int(item['purchased'])==nums[1],'Покупка изменилась. /shopping')
                    if action=='shop_remove': await svc.change_item(nums[0],'delete')
                if action=='shop_delete':
                    await m.answer(f"Удалить «{item['title']}»?",reply_markup=ui_keyboard([[('Да, удалить',f'ui:shop_remove:{nums[0]}:{nums[1]}'),('Назад','ui:shopping')]])); return
                with suppress(Exception): await c.message.edit_reply_markup(reply_markup=None)
                await m.answer('Товар удалён.')
            else: raise DomainError('Кнопка устарела. /menu')
            # Keep unrelated buttons in multi-object list usable; refresh via menu.
        except DomainError as e: await m.answer(str(e))
        except Exception: await m.answer('Не удалось обработать действие. Проверьте результат перед повтором.')

    @r.message(F.text)
    async def text_message(m:Message):
        if m.text.startswith('/'): await m.answer('Неизвестная команда. /help')
        elif not await ui_reply(m,m.text) and not await study_reply(m,m.text): await talk(m,m.text)
    return r
