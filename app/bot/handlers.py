import asyncio, io, json, secrets, hashlib, re
from contextlib import asynccontextmanager, suppress
from datetime import date,datetime,timedelta
from zoneinfo import ZoneInfo
from aiogram import Router, F
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.types import Message, BufferedInputFile, CallbackQuery, ForceReply
from aiogram.utils.formatting import Bold, Text, as_list
from sqlalchemy import select
from app.bot import views
from app.bot import phrases
from app.bot.onboarding import Onboarding, NAME, NOTE, CODE, TOKEN, INVITE_LINK, NAME_PREFIX, RENAME_REQUEST, NOTE_REQUEST, invitation_screen, prompt_key
from app.bot.keyboards import flow_keyboard, resume_keyboard, parse_flow_callback, ui_keyboard, study_keyboard, approval_keyboard
from app.agent.state import prompt as flow_prompt
from app.agent.mcp import confirmation_text
from app.agent.history import clean, record
from app.agent.operations import stable_id
from app.domain.models import ChatMessage, DialogFlow, AgentRequest, AgentOperation
from sqlalchemy import delete, update
from app.domain.models import User,Family,Task
from app.domain.services import Accounts,Services,DomainError,require
from app.integrations.weather import weather
from app.integrations.llm import UsageTrace, trace_context
from app.integrations.diary import seed_demo
from app.integrations.rag import parse_metadata
from app.domain.privacy import deletion_scope, erase
from app.bot.security import SecurityMiddleware
from app.security import allow, redact_text, model_secrets

MESSAGE_LIMIT = 3800
PLAN_ACTION = re.compile(r'/(plan_resume|plan_cancel|plan_skip|plan_answer) ([0-9a-f]{32})( today\b)?')
PLAN_LABELS = {
    'plan_resume':'Продолжить план', 'plan_cancel':'Отменить остаток плана', 'plan_skip':'Пропустить шаг',
    'plan_answer':'Ответить на вопрос',
}
COMMAND_LABELS = {
    'help':'«Помощь»', 'menu':'«Главное меню»', 'start':'«Запустить»', 'homework':'«Помощь с уроками»',
    'study':'«Мои занятия»', 'tasks':'«Поручения»', 'shopping':'«Покупки»', 'settings':'«Настройки»',
    'children':'«Школьники»', 'reports':'«Отчёты»', 'weather':'«Погода»', 'schedule':'«Расписание»',
    'reminders':'«Напоминания»', 'today':'«Сегодня»', 'approvals':'«Согласования»',
    'resume':'«Продолжить»', 'pause':'«Отложить»', 'cancel':'«Отменить»',
    'plans':'«Покажи мои планы»', 'books':'«Покажи учебники»', 'notifications':'«Покажи уведомления»',
}
COMMAND_PATTERN = re.compile(r'(?<!\S)/('+'|'.join(COMMAND_LABELS)+r')\b(?!\w)')


def agent_reply_text(result):
    result=re.sub(r'^(?:Когда будешь готов: /study_ready|Другое объяснение: /study_explain) \d+\n?', '',result,flags=re.M)
    result=re.sub(r' · /study_resume \d+', '',result)
    result=re.sub(r'^Сессия №\d+\n?', '',result,flags=re.M)
    result=re.sub(r'^/pause — отложить, /cancel — отменить\.\n?', '',result,flags=re.M)
    result=re.sub(r'^Продолжу сохраненное действие после ответа\.\n?', '',result,flags=re.M)
    result=re.sub(r'^/plan_resume [0-9a-f]{32} — продолжить; /plan_cancel [0-9a-f]{32} — отменить остаток\.\n?', '',result,flags=re.M)
    result=re.sub(r'^Ответьте через /plan_answer [0-9a-f]{32} ваш ответ\.\n?', '',result,flags=re.M)
    result=re.sub(r'/resume [0-9a-f]{32}\b','напишите «Продолжить»',result)
    result=re.sub(r'\[\[invite:[0-9a-f]{32}\]\]', '', result)
    result=re.sub(r' ?\[\[study:(?:(?:ready|resume):\d{1,18}|question:\d{1,18}:\d+)\]\]', '', result)
    result=PLAN_ACTION.sub(lambda match: '«'+('Продолжить с текущей датой' if match[3] else PLAN_LABELS[match[1]])+'»', result)
    return COMMAND_PATTERN.sub(lambda match: COMMAND_LABELS[match[1]],result).strip()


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
        return await m.answer(**as_list(*page,sep='\n\n').as_kwargs(),reply_markup=markup)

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


def list_keyboard(rows, buttons, extra=()):
    keys=[row for item in rows for row in buttons(item)]
    keys.extend(extra)
    keys.append([('Главное меню','ui:menu')])
    return ui_keyboard(keys)


async def send_list(m, rows, screen, buttons, extra=()):
    # Bound keyboard size; every batch carries its own object buttons.
    cards=[]
    for i in range(0,max(1,len(rows)),8):
        batch=rows[i:i+8]
        message=await send_screen(m,screen(batch),list_keyboard(batch,buttons,extra if i+8>=len(rows) else ()))
        if message and getattr(message,'message_id',None):
            cards.append((message.message_id,[x.get('id',x.get('session_id')) for x in batch]))
    return cards


def shopping_buttons(x):
    return [[('✓ '+x['title'],f"ui:buy:{x['id']}")],
            [('Удалить: '+x['title'],f"ui:shop_delete:{x['id']}:0")]] if not x['purchased'] else []


def task_buttons(x, role):
    oid=x['id']; attempt=x.get('attempt',0)
    # The deadline disambiguates repeated tasks; keep it even when the title is long.
    due=datetime.fromisoformat(x['due']).strftime('%d.%m %H:%M')
    label=x['description'][:36]+' · '+due
    if role=='child': return [[('✓ '+label,f'ui:done:{oid}:{attempt}')]]
    if x.get('status')=='done': return [[('Подтвердить: '+label,f'ui:confirm:{oid}:{attempt}')],
                                        [('Вернуть: '+label,f'ui:reject:{oid}:{attempt}')]]
    return []


REMINDER_REPEAT={'once':'разово','daily':'ежедневно','weekly':'еженедельно','weekdays':'по дням недели'}


def reminder_screen(rows):
    return [Text(Bold('⏰ Напоминания'))]+[Text(Bold(x['title']),f"\n{x['day']} · {x['time']} · {REMINDER_REPEAT.get(x['recurrence'],'регулярно')}") for x in rows] if rows else [Text('Нет активных напоминаний.')]


def reminder_buttons(x):
    label=x['title'][:36]+' · '+x['time']
    return [[('Изменить: '+label,f"ui:rem_edit:{x['id']}:{x['version']}")],
            [('Отменить: '+label,f"ui:rem_cancel:{x['id']}:{x['version']}")]]


def invitation_screen_rows(rows):
    return [Text(Bold('Приглашения в семью'))]+[Text(f"{views.ROLE_NAMES[x['role']]} · до {x['expires_at']}") for x in rows] if rows else [Text('Активных приглашений нет.')]


def notification_buttons(x):
    return [[('Повторить отправку · '+(x.get('created_at') or '')[:16],f"ui:notify_retry:{x['id']}")]] if x['status']=='failed' else []


def invitation_buttons(x):
    return [[('Отозвать: '+views.ROLE_NAMES[x['role']]+' · '+x['expires_at'],f"ui:invite_revoke:{x['id']}")]]


async def remove_buttons(message, predicate=None):
    markup=None
    if predicate and message.reply_markup:
        rows=[[b for b in row if not predicate(b.callback_data or '')] for row in message.reply_markup.inline_keyboard]
        rows=[row for row in rows if row]
        if rows: markup=message.reply_markup.model_copy(update={'inline_keyboard':rows})
    with suppress(TelegramBadRequest):
        await message.edit_reply_markup(reply_markup=markup)



def build_router(settings,sessions,agent,llm,rag,redis):
    r=Router(); r.message.filter(F.chat.type==ChatType.PRIVATE)
    onboarding=Onboarding(sessions,redis,settings)
    if redis is not None:
        middleware=SecurityMiddleware(settings,sessions,redis)
        r.message.outer_middleware(middleware); r.callback_query.outer_middleware(middleware)
    async def account(m,s):
        u=await s.get(User,m.from_user.id); require(u,'Напишите «Привет», чтобы познакомиться со Спутником.'); f=await s.get(Family,u.family_id); return u,f
    async def list_spec(m, section, target=None):
        # Never use the bot author or identifiers from text as authority.
        if section=='invites':
            async with sessions.begin() as s: rows=await Accounts(s,settings).invitations(m.from_user.id)
            return rows, invitation_screen_rows, invitation_buttons, []
        if section=='tasks':
            async with sessions.begin() as s:
                u,f=await account(m,s); svc=Services(s,u,f,getattr(settings,'task_recovery_days',14)); role=u.role
                rows=await svc.tasks(target)
                if role=='parent': rows.extend(await svc.review_tasks(target))
            return rows, views.tasks_screen, lambda x: task_buttons(x,role), [[('Выбрать школьника','ui:children')]] if role=='parent' else []
        async with sessions() as s:
            u,f=await account(m,s); svc=Services(s,u,f,getattr(settings,'task_recovery_days',14))
            if section=='shopping':
                rows=[x for x in await svc.shopping() if not x['purchased']]
                return rows, views.shopping_screen, shopping_buttons, [[('Добавить товар','ui:shop_add')]]
            if section=='reminders':
                return await svc.reminders(), reminder_screen, reminder_buttons, [[('Создать напоминание','ui:rem_add')]]
            if section=='notifications':
                status,page=target or (None,1)
                return await svc.notifications(status,page), views.notifications_screen, notification_buttons, []
        raise ValueError('unknown screen')

    async def show_list(m,section,target=None):
        rows,screen,buttons,extra=await list_spec(m,section,target)
        cards=await send_list(m,rows,screen,buttons,extra)
        if redis is not None and cards:
            # Only the latest set of cards per section and actor, bounded by TTL.
            with suppress(Exception):
                await redis.set(f'ui:cards:{m.from_user.id}:{section}',json.dumps({'cards':cards[-32:],'target':target}),ex=900)
                if section=='invites':
                    await redis.set(f'ui:invites:{m.from_user.id}',json.dumps([x['id'] for x in rows]),ex=900)

    async def refresh_list(m,section,*,clicked=None):
        # Refresh after a committed action; failure to edit Telegram is not a failed write.
        try:
            key=f'ui:cards:{m.from_user.id}:{section}'
            raw=await redis.get(key) if redis is not None else None
            state=json.loads(raw) if raw else {}
            cards=state.get('cards',[])
            rows,screen,buttons,extra=await list_spec(m,section,state.get('target'))
            if clicked is not None and not any(mid==clicked.message_id for mid,_ in cards):
                keys=[b.callback_data or '' for row in (clicked.reply_markup.inline_keyboard if clicked.reply_markup else []) for b in row]
                # A stale list may have lost its Redis state. Refresh its own rows, not a new page.
                # A notification or confirmation is not a list, so retire only its buttons.
                prefixes={'shopping':('buy','shop_delete'), 'tasks':('done','confirm','reject'),
                          'reminders':('rem_edit','rem_cancel'), 'invites':('invite_revoke',),
                          'notifications':('notify_retry',)}[section]
                ids=[]
                for key in keys:
                    parts=key.split(':')
                    if len(parts)>=3 and parts[0]=='ui' and parts[1] in prefixes:
                        ident=parts[2]
                        if section=='invites' and re.fullmatch(r'[0-9a-f]{16}',ident): ids.append(ident)
                        elif ident.isdecimal(): ids.append(int(ident))
                if 'ui:menu' in keys and ids:
                    cards.append((clicked.message_id,list(dict.fromkeys(ids))))
                else:
                    await remove_buttons(clicked)
            if not cards:
                return
            by_id={x['id']:x for x in rows}
            # Preserve the objects belonging to each displayed page. Never insert an unrelated
            # child's current selection into an old card. New items are shown on reopening.
            for i,(mid,ids) in enumerate(cards):
                batch=[by_id[ident] for ident in ids if ident in by_id]
                blocks=screen(batch) if batch or not rows else [Text('На этой странице больше нет активных записей. Откройте раздел заново, чтобы увидеть остальные.') ]
                content=as_list(*blocks,sep='\n\n').as_kwargs()
                if text_size(content['text'])>MESSAGE_LIMIT: continue
                try:
                    await m.bot.edit_message_text(chat_id=m.chat.id,message_id=mid,**content,
                        reply_markup=list_keyboard(batch,buttons,extra if i==len(cards)-1 else ()))
                except TelegramBadRequest:
                    # Includes unchanged, deleted or no longer editable messages.
                    continue
        except Exception:
            # A committed action must not be reported as failed because Telegram/Redis is down.
            pass

    async def execute(m, fn, screen=None, clarify=None):
        try:
            async with sessions.begin() as s:
                u,f=await account(m,s); result=await fn(Services(s,u,f,getattr(settings,'task_recovery_days',14)))
            if screen is not None:
                await send_screen(m, screen(result))
            elif result is not None:
                await answer(m, agent_reply_text(result))
            return True
        except DomainError as e:
            if clarify and e.code=='clarification_required': await talk(m,'Выберите школьника.',direct_tool=clarify)
            else: await m.answer(agent_reply_text(str(e)))
        except (ValueError,TypeError): await m.answer('Уточните, что хотите сделать. Примеры есть в «Помощи».')
        except Exception: await m.answer('Сервис временно недоступен. Попробуйте еще раз.')
        return False
    @r.message(Command('menu'))
    @r.message(F.text == views.BACK)
    @r.message(CommandStart())
    async def start(m:Message):
        if redis is not None: await redis.delete(f'ui:prompt:{m.from_user.id}')
        if args(m).startswith('join_') and redis is not None:
            return await onboarding.invite(m,args(m)[5:])
        async with sessions() as s:
            u=await s.get(User,m.from_user.id); selected=None
            if u and u.role=='parent' and u.selected_child:
                family=await s.get(Family,u.family_id)
                svc=Services(s,u,family)
                selected=next((x['label'] for x in await svc.children() if x['id']==u.selected_child),None)
        await views.sync_commands(m,u.role if u else None,settings.demo_mode)
        if u:
            greeting=f'{u.name}, с возвращением!' if u.name else 'С возвращением!'
            idea='Напишите «Добавь хлеб в покупки» или пригласите школьника кнопкой ниже.' if u.role=='parent' else 'Попробуй спросить «Что у меня завтра по расписанию?»'
            screen = Text(Bold('🛰️ Спутник на связи'), '\n'+greeting, '\nСмотрим дела для '+selected if selected else '', '\n\n'+idea)
            await m.answer(**screen.as_kwargs(), reply_markup=views.main_keyboard(u.role))
        else:
            await m.answer(**views.WELCOME.as_kwargs(), reply_markup=views.START_KEYBOARD)

    @r.message(F.text == views.HAVE_CODE)
    @r.message(F.text == 'У меня есть код')
    async def join_help(m: Message):
        if redis is None: return await m.answer(**views.JOIN_HELP.as_kwargs())
        async with sessions() as s: existing=await s.get(User,m.from_user.id)
        if existing: return await start(m)
        await onboarding.ask(m,'code',CODE)

    async def create_family(m,name):
        try:
            async with sessions.begin() as s: await Accounts(s,settings).register_parent(m.from_user.id,name,settings.default_city,settings.timezone)
            await onboarding.finished(m,name,'parent',created=True)
        except DomainError as e: await m.answer(str(e))

    @r.message(Command('register_parent'))
    @r.message(F.text == views.REGISTER)
    @r.message(F.text == 'Создать семью')
    async def register(m:Message):
        name=args(m)
        if name: return await create_family(m,name)
        if redis is None: return await m.answer('Сейчас я не могу начать знакомство. Попробуйте чуть позже.')
        async with sessions() as s: existing=await s.get(User,m.from_user.id)
        if existing: return await onboarding.ask(m,'own_name','Вы уже в семье. Хотите обновить своё имя? '+NAME)
        await onboarding.ask(m,'parent_name',NAME)
    @r.message(Command('invite','invite_parent'))
    @r.message(F.text == views.INVITE)
    async def invite(m:Message):
        command=(m.text or '').partition(' ')[0].partition('@')[0]
        await issue_invitation(m,'parent' if command=='/invite_parent' else 'child')

    async def issue_invitation(m,role):
        try:
            async with sessions.begin() as s: token=await Accounts(s,settings).invite(m.from_user.id,role)
            await invitation_screen(m,token,role)
        except DomainError as e: await m.answer(str(e))
    @r.message(Command('join'))
    async def join(m:Message):
        try:
            parts=args(m).split(maxsplit=2)
            if redis is not None and not parts: return await join_help(m)
            if redis is not None and len(parts)==1: return await onboarding.invite(m,parts[0])
            require(len(parts)>=2,'Пришлите код приглашения отдельным сообщением, и я спрошу имя.')
            grade=int(parts[1]) if parts[1].isdecimal() else None
            require(grade is None or (len(parts)==3 and 1<=grade<=11),'Понадобятся имя школьника и класс от 1 до 11.')
            name=parts[2] if grade is not None else ' '.join(parts[1:])
            async with sessions.begin() as s: role=await Accounts(s,settings).join(m.from_user.id,name,parts[0],grade)
            await onboarding.finished(m,name,role)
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
        if redis is not None and not args(m):
            async with sessions() as s: existing=await s.get(User,m.from_user.id)
            if not existing: return await start(m)
            return await onboarding.ask(m,'own_name',NAME)
        async def change(svc): return 'Ваше имя сохранено: '+await svc.rename_self(args(m))+'.'
        await execute(m,change)
        if redis is not None: await redis.delete(f'chat:{m.from_user.id}',prompt_key(m))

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
            await show_list(m,'invites')
        except DomainError as e: await m.answer(str(e))
        except Exception: await m.answer('Не удалось получить приглашения.')
    @r.message(Command('revoke_invite'))
    async def revoke_invite(m:Message):
        try:
            async with sessions.begin() as s: await Accounts(s,settings).revoke(m.from_user.id,args(m))
            await m.answer('Приглашение отозвано.')
        except DomainError as e: await m.answer(str(e))

    @r.message(Command('delete_account','delete_family'))
    async def delete_request(m:Message, mode=None):
        mode=mode or ('family' if (m.text or '').split()[0].split('@')[0]=='/delete_family' else 'account')
        try:
            async with sessions.begin() as s: fid,members,ids,whole=await deletion_scope(s,m.from_user.id,mode)
            token=secrets.token_urlsafe(12); key=f'security:delete:{m.from_user.id}'
            digest=hashlib.sha256(token.encode()).hexdigest()
            await redis.set(key,json.dumps({'digest':digest,'family':fid,'members':members,'mode':mode}),ex=settings.deletion_confirmation_seconds)
            scope='всю семью и данные всех ее участников' if whole else 'ваш аккаунт, созданные вами и назначенные вам поручения/события, ваши учебные данные и документы'
            await onboarding.ask(m,'delete_data',f'Подтвердите удаление. Я удалю {scope}, связанные записи и временный контекст. '
                                 'При удалении только аккаунта общие покупки и старые учебники без автора сохранятся. '
                                 'Копии в Telegram и резервных копиях останутся.\n\nНапишите «Да, удалить», чтобы подтвердить.',digest=digest)
        except DomainError as e: await m.answer(str(e))
    @r.message(Command('delete_cancel'))
    async def delete_cancel(m:Message):
        await redis.delete(f'security:delete:{m.from_user.id}',prompt_key(m)); await m.answer('Удаление отменено.')
    @r.message(Command('delete_confirm'))
    async def delete_confirm(m:Message, digest=None):
        key=f'security:delete:{m.from_user.id}'
        try:
            raw=await redis.get(key); require(raw,'Подтверждение отсутствует или истекло.')
            p=json.loads(raw); require(secrets.compare_digest(p['digest'],digest or hashlib.sha256(args(m).encode()).hexdigest()),'Подтверждение устарело.')
            async with sessions.begin() as s:
                members=await erase(s,m.from_user.id,p['mode'],p['family'],p['members'])
                keys=[k for uid in members for k in (f'chat:{uid}',f'security:delete:{uid}',f'rag:delete:{uid}',f'ui:prompt:{uid}',f'ui:invites:{uid}')]
                await redis.delete(*keys)  # fail closed before committing DB erasure
            await views.sync_commands(m,demo=settings.demo_mode)
            await m.answer('Данные удалены из приложения. Чтобы начать заново, напишите «Привет».',reply_markup=views.START_KEYBOARD)
        except DomainError as e: await m.answer(str(e))
    @r.message(Command('help'))
    @r.message(F.text == views.HELP)
    async def help_cmd(m: Message, *, detailed=False):
        async with sessions() as s: u=await s.get(User,m.from_user.id)
        if not u: return await start(m)
        await views.sync_commands(m,u.role,settings.demo_mode)
        await m.answer(**views.help_screen(u.role,detailed=detailed,demo=settings.demo_mode).as_kwargs(),reply_markup=views.main_keyboard(u.role))

    @r.message(Command('children'))
    @r.message(F.text == views.CHILDREN)
    async def children(m: Message):
        try:
            async with sessions() as s:
                u,f=await account(m,s); svc=Services(s,u,f); rows=await svc.children(); selected=await svc.selected_child()
            await send_list(m,rows,views.children_screen,lambda x:[[('✓ '+x['label'] if x['id']==selected else 'Выбрать '+x['label'],f"ui:child:{x['id']}")]],[[('Сбросить выбор','ui:child_clear')],[(views.INVITE,'ui:invite_help')],[('Пригласить родителя','ui:invite_parent')]])
        except DomainError as e: await m.answer(str(e))
        except Exception: await m.answer('Не удалось получить школьников.')

    @r.message(Command('tasks'))
    @r.message(F.text == views.TASKS)
    async def tasks(m: Message):
        try:
            await show_list(m,'tasks',args(m) or None)
        except DomainError as e:
            if e.code=='clarification_required': await children(m)
            else: await m.answer(str(e))
        except Exception: await m.answer('Не удалось получить поручения.')

    @r.message(Command('shopping'))
    @r.message(F.text == views.SHOPPING)
    async def shopping(m: Message):
        try:
            await show_list(m,'shopping')
        except DomainError as e: await m.answer(str(e))
        except Exception: await m.answer('Не удалось получить покупки.')

    @r.message(Command('reminders'))
    @r.message(F.text == views.REMINDERS)
    async def reminders(m:Message):
        try:
            await show_list(m,'reminders')
        except DomainError as e: await m.answer(str(e))
        except Exception: await m.answer('Не удалось получить напоминания.')

    @r.message(Command('settings'))
    @r.message(F.text == views.SETTINGS)
    async def preferences(m:Message):
        try:
            async with sessions() as s: u,f=await account(m,s)
            await m.answer(**Text(Bold('⚙️ Настройки'), '\nОзвучивание '+('включено' if u.voice_reply else 'выключено')).as_kwargs(),
                           reply_markup=ui_keyboard([[('Изменить моё имя','ui:own_name'),('Мой профиль','ui:profile')],[('Выключить озвучивание' if u.voice_reply else 'Включить озвучивание',f'ui:voice:{int(not u.voice_reply)}')],[('Продолжить диалог','ui:resume'),('Отменить диалог','ui:cancel')],[('Согласования календаря','ui:approvals')],[('Главное меню','ui:menu')]]))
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
                action='Перенос на '+datetime.fromisoformat(x['new_time']).strftime('%d.%m в %H:%M') if x['new_time'] else 'Отмена события'
                hint='\n\nВыберите решение кнопкой.' if x['id'] in allowed else '\n\nОжидает решения создателя события.'
                await m.answer(**Text(Bold(x['title']), f'\n{action}',hint).as_kwargs(),reply_markup=approval_keyboard(x['id']) if x['id'] in allowed else None)
        except DomainError as e: await m.answer(str(e))
        except Exception: await m.answer('Не удалось получить согласования.')

    @r.message(Command('done'))
    async def done(m:Message):
        if args(m).isdigit():
            if await execute(m,lambda svc:svc.done(int(args(m))),views.action_screen): await refresh_list(m,'tasks')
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
    async def notifications(m:Message, *, filters=None):
        parts=args(m).split() if filters is None else list(filters)
        if len(parts)>2: return await m.answer('Формат: /notifications [pending|sent|failed|cancelled] [страница]')
        status=parts.pop(0) if parts and not parts[0].isdigit() else None
        try:
            page=int(parts[0]) if len(parts)==1 else 1
            if len(parts)>1: raise ValueError
        except ValueError: return await m.answer('Укажите номер страницы.')
        try:
            await show_list(m,'notifications',(status,page))
        except DomainError as exc: await m.answer(str(exc))
        except Exception: await m.answer('Не удалось получить уведомления.')

    @r.message(Command('retry_notification'))
    async def retry_notification(m:Message):
        await execute(m,lambda svc:svc.retry_notification(int(args(m))))

    @r.message(Command('reports'))
    @r.message(F.text == views.REPORTS)
    async def reports(m: Message, *, period=None, dates=()):
        from app.domain.reporting import report_dates
        parts=args(m).split() if period is None else [period,*dates]; params={}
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
    @r.message(F.text == '🗓 Неделя')
    async def schedule(m:Message):
        async def get(svc):
            if hasattr(agent.registry,'calendar_events'): return await agent.registry.calendar_events(svc,svc.today.isoformat(),7)
            events=await svc.events(svc.today.isoformat(),7)
            for i in range(7): events.extend(await (agent.registry.diary_for(svc) if hasattr(agent.registry,'diary_for') else agent.registry.diary).schedule(svc.today+timedelta(days=i)))
            return sorted(events,key=lambda e:e['time'][:16])
        async with processing(m): await execute(m,get,views.schedule_screen)

    async def family_calendar(m,day_text):
        async def get(svc):
            if day_text=='завтра':
                day=svc.today+timedelta(days=1)
            elif day_text in (None,'сегодня'):
                day=svc.today
            else:
                try: day=date.fromisoformat(day_text)
                except ValueError: raise DomainError('Напишите дату в формате ГГГГ-ММ-ДД или скажите «на завтра».')
            return await svc.events(day.isoformat(),calendar='family')
        await execute(m,get,views.family_calendar_screen)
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
        async with sessions.begin() as s:
            u,f=await account(m,s)
            await s.execute(delete(ChatMessage).where(ChatMessage.user_id==u.id,ChatMessage.family_id==f.id))
            own=select(AgentRequest.id).where(AgentRequest.user_id==u.id,AgentRequest.family_id==f.id)
            await s.execute(delete(AgentOperation).where(AgentOperation.request_id.in_(own)))
            # Keep request tombstones until ordinary retention expiry, preventing old updates from replaying writes.
            await s.execute(update(AgentRequest).where(AgentRequest.id.in_(own)).values(answer='История этого запроса удалена.',trace={},status='forgotten'))
            await s.execute(delete(DialogFlow).where(DialogFlow.user_id==u.id,DialogFlow.event_change_id.is_(None)))
        if redis is not None: await redis.delete(f'chat:{m.from_user.id}',f'ui:prompt:{m.from_user.id}')
        await m.answer('История диалога в приложении очищена. Семейные данные и отправленные сообщения Telegram не удалены.')
    @r.message(Command('demo'))
    async def demo(m:Message):
        if not settings.demo_mode:
            return await m.answer('Демонстрационный режим сейчас недоступен.')
        if not args(m) and redis is not None:
            async with sessions() as s:
                u=await s.get(User,m.from_user.id)
                if u and (u.role!='parent' or not (await s.get(Family,u.family_id)).is_demo):
                    return await m.answer('Вы уже в семье и можете пользоваться ботом. Для демонстрации со школьным примером откройте бота с отдельного свободного аккаунта.',reply_markup=views.main_keyboard(u.role))
            await onboarding.ask(m,'demo','Введите код демонстрационного стенда. Для обычной семьи напишите «Я родитель».')
            return
        await run_demo(m,args(m))

    async def run_demo(m,supplied):
        try:
            code=settings.demo_access_code.get_secret_value()
            require(settings.demo_mode and len(code)>=12 and code!='change-this-demo-code' and secrets.compare_digest(supplied.encode(),code.encode()),'Демо отключено или неверный код.')
            token=None
            async with sessions.begin() as s:
                u=await s.get(User,m.from_user.id)
                if not u:
                    fid=await Accounts(s,settings).register_parent(m.from_user.id,'Родитель',settings.default_city,settings.timezone,demo=True)
                    u=await s.get(User,m.from_user.id); f=await s.get(Family,fid)
                    token=await Accounts(s,settings).invite(u.id,'child')
                    result='Демосемья создана. Перешлите приглашение на отдельный аккаунт школьника. Когда он войдёт, напишите «Демо», чтобы заполнить дневник.'
                else:
                    f=await s.get(Family,u.family_id); require(f and f.is_demo and u.role=='parent','Для демосемьи нужен отдельный свободный аккаунт родителя.')
                    svc=Services(s,u,f,getattr(settings,'task_recovery_days',14)); children=await svc.children()
                    if not children:
                        result='Откройте приглашение со школьного аккаунта и ответьте на вопросы об имени и классе. Затем напишите «Демо» с аккаунта родителя.'
                    else:
                        cid=children[0]['id']; await seed_demo(svc,cid); existing=await s.scalar(select(Task.id).where(Task.family_id==f.id,Task.description=='Демо: помыть посуду'))
                        if existing: result='Демо уже заполнено. Напишите «Покажи расписание», чтобы увидеть уроки.'
                        else:
                            await svc.create_task('Демо: помыть посуду',svc.today.isoformat(),'19:00',cid,'daily',reminder=30)
                            await svc.add_item('Молоко'); await svc.add_item('Хлеб')
                            dt=datetime.now(ZoneInfo(f.timezone))+timedelta(hours=1)
                            await svc.create_event('Демо: математика',dt.isoformat(),'school',cid); await svc.create_event('Демо: семейная прогулка',(dt+timedelta(hours=2)).isoformat())
                            result='Демо заполнено. Можно написать «Что у меня сегодня?», «Покажи поручения» или «Что купить?»'
            if redis is not None: await redis.delete(prompt_key(m))
            await views.sync_commands(m,'parent',settings.demo_mode)
            await answer(m,result,views.main_keyboard('parent'))
            if token: await invitation_screen(m,token,'child')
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
        question=None
        if markup is None and u.role=='child':
            match=re.search(r'\[\[study:question:(\d{1,18}):(\d+)\]\]',result)
            if match:
                async with sessions() as s:
                    actor,f=await account(m,s)
                    try:
                        lesson=await agent.registry.tutor.resume(Services(s,actor,f),int(match[1]))
                        if lesson['status']=='QUESTIONING' and lesson['number']==int(match[2]):
                            question=lesson
                            markup=study_keyboard(lesson['session_id'],'QUESTIONING')
                    except DomainError: pass
        if markup is None and u.role=='child':
            match=re.search(r'/study_ready (\d{1,18})|\[\[study:ready:(\d{1,18})\]\]',result)
            if match:
                # The model text cannot grant access; verify the session in the domain.
                async with sessions() as s:
                    actor,f=await account(m,s)
                    try:
                        lesson=await agent.registry.tutor.resume(Services(s,actor,f),int(match[1] or match[2]))
                        markup=study_keyboard(lesson['session_id'],lesson['status'])
                    except DomainError: pass
        if markup is None and u.role=='child':
            sessions_to_resume=list(dict.fromkeys(a or b for a,b in re.findall(
                r'/study_resume (\d{1,18})|\[\[study:resume:(\d{1,18})\]\]',result)))
            if sessions_to_resume:
                markup=ui_keyboard([[('Продолжить занятие',f'ui:study_resume:{sid}')] for sid in sessions_to_resume])
        plan_rows=[]
        for action,pid,today in dict.fromkeys(PLAN_ACTION.findall(result)):
            operation=action.removeprefix('plan_')+('_today' if today else '')
            label='Продолжить с текущей датой' if today else PLAN_LABELS[action]
            plan_rows.append([(label,f'p:{operation}:{pid}')])
        if plan_rows:
            plan_markup=ui_keyboard(plan_rows)
            if markup: markup.inline_keyboard.extend(plan_markup.inline_keyboard)
            else: markup=plan_markup
        # Persist only a non-bearer delivery ticket. Resolve it at the private Telegram boundary,
        # after checking the current parent, family, creator and expiry. Never feed the code to LLM/TTS.
        tickets=list(dict.fromkeys(re.findall(r'\[\[invite:([0-9a-f]{32})\]\]',result)))
        result=agent_reply_text(result)
        if result:
            if question: await clear_study_question(m)
            sent=await send_screen(m,views.agent_screen(result),markup)
            if question and redis is not None:
                await redis.set(prompt_key(m),json.dumps({'step':'study_answer','session_id':question['session_id'],'number':question['number'],'message_id':getattr(sent,'message_id',None)}),ex=900)
        for ticket in tickets:
            try:
                async with sessions.begin() as s:
                    token,role=await Accounts(s,settings).deliver_agent_invite(u.id,ticket)
                await invitation_screen(m,token,role)
            except DomainError as exc: await m.answer(str(exc))
        if show_suspended:
            rows=await agent.flows.suspended(u)
            if rows: await m.answer('Отложенные просьбы',reply_markup=resume_keyboard(rows))
        return result

    async def refresh_after_agent(m,u,f,request_id,direct_tool=None):
        if redis is None: return
        with suppress(Exception):
            receipts=await agent.journal.receipts(stable_id(u.id,f.id,request_id))
            groups={'shopping':{'shopping_batch','change_shopping_item','add_shopping_items','add_to_shopping_list'},
                    'tasks':{'mark_task_done','confirm_task','return_task','skip_occurrence','cancel_task_series','create_task','reassign_task'},
                    'reminders':{'cancel_recurring_reminder','edit_reminder','set_reminder','set_recurring_reminder'},
                    'invites':{'revoke_invitation','create_invitation'},'notifications':{'retry_notification'}}
            tools={name for name,_ in receipts}
            if direct_tool: tools.add(direct_tool[0])
            for section,names in groups.items():
                if tools & names and await redis.get(f'ui:cards:{u.id}:{section}'):
                    await refresh_list(m,section)

    async def talk(m,text,*,direct_tool=None,request_id=None):
        if not text.strip(): await m.answer('Не удалось распознать запрос.'); return
        if len(text)>settings.max_input_chars: await m.answer('Запрос слишком длинный.'); return
        try:
            async with sessions() as s: u,f=await account(m,s)
            request_id=request_id or f'telegram:{m.chat.id}:{m.message_id}'
            source_text=text
            quoted=m.reply_to_message
            if quoted and quoted.from_user and quoted.from_user.id==m.bot.id and quoted.text and 'О себе —' not in quoted.text and 'Приглашение действует 30 минут' not in quoted.text and not text.strip().casefold() in ('да','нет','подтверждаю','отмена','/cancel'):
                text += '\n[Ответ на сообщение бота: '+clean(quoted.text,settings)[:1000]+']'
            async with redis.lock(f'lock:{u.id}',timeout=settings.agent_timeout+60,blocking_timeout=1):
                await record(sessions,settings,u.id,request_id,'user',source_text)
                action=None
                confirmation_reply = text.strip().casefold() in ('да','нет','подтверждаю','отмена','/cancel')
                row=await agent.flows.active(u) if confirmation_reply else None
                if row and (not row.payload.get('mcp') or row.status != 'CONFIRMATION_REQUIRED'): row=None
                if row:
                    # A positive reply must refer to the current confirmation, not arbitrary history.
                    quoted=m.reply_to_message
                    async with sessions() as s:
                        last=await s.scalar(select(ChatMessage).where(ChatMessage.user_id==u.id,
                            ChatMessage.family_id==f.id,ChatMessage.event_key!=request_id).order_by(ChatMessage.id.desc()).limit(1))
                    accepted=text.strip().casefold() in ('да','подтверждаю')
                    if text.strip().casefold() == '/cancel':
                        action=(row.id,row.revision,'reject')
                    elif last and last.role=='assistant' and confirmation_text(row) in last.content and (
                            not quoted or quoted.from_user and quoted.from_user.id==m.bot.id and last.event_key==f'out:{quoted.message_id}'):
                        action=(row.id,row.revision,'confirm' if accepted else 'reject')
                    else:
                        return await m.answer('Уточните действие или используйте кнопку актуального подтверждения.')
                async with processing(m):
                    result=await agent.run(u,f,text,request_id=request_id,action=action,source_text=source_text,direct_tool=direct_tool)
                result=await child_names_in_answer(u,f,result)
                spoken=await send_agent_result(m,u,result,show_suspended=text=='/resume')
                await refresh_after_agent(m,u,f,request_id,direct_tool)

            if u.voice_reply and not text.startswith('/') and direct_tool is None and '[[invite:' not in result:
                try:
                    if await llm.budget_mode() not in ('critical','exhausted','unknown'):
                        await m.answer_audio(BufferedInputFile(await llm.speech(spoken),filename='sputnik.wav'))
                except Exception: await m.answer('Озвучивание временно недоступно.')
        except DomainError as e: await m.answer(str(e))
        except Exception: await m.answer('Не удалось завершить запрос. Если он изменял данные, проверьте их перед повтором. /help')

    @r.message(Command('resume','pause','cancel','new','plans','plan_resume','plan_cancel','plan_skip','plan_answer'))
    async def dialog_command(m:Message):
        command=(m.text or '').split()[0].split('@')[0]
        if command=='/cancel' and redis is not None and await redis.delete(f'ui:prompt:{m.from_user.id}'):
            await m.answer('Действие отменено.'); return
        await talk(m,command+(' '+args(m) if args(m) else ''))

    @r.callback_query(F.data.startswith('p:'))
    async def plan_callback(c:CallbackQuery):
        match=re.fullmatch(r'p:(resume|resume_today|cancel|skip|answer):([0-9a-f]{32})',c.data or '')
        if not match or not isinstance(c.message,Message) or c.message.chat.type!=ChatType.PRIVATE or c.message.chat.id!=c.from_user.id:
            await c.answer('Недоступно.',show_alert=True); return
        await c.answer()
        m=c.message.model_copy(update={'from_user':c.from_user})
        operation,pid=match.groups()
        if operation=='answer':
            return await onboarding.ask(m,'plan_answer','Напишите ответ на вопрос плана.',plan_id=pid)
        command=f'/plan_{operation.removesuffix("_today")} {pid}'+(' today' if operation=='resume_today' else '')
        async with sessions() as s:
            u,f=await account(m,s); before=await s.get(DialogFlow,pid)
            revision=before.revision if before and before.user_id==u.id and before.family_id==f.id else None
        await talk(m,command,request_id=f'telegram-plan:{m.chat.id}:{m.message_id}:{c.data}')
        if revision is not None:
            async with sessions() as s:
                after=await s.get(DialogFlow,pid)
                obsolete=not after or after.revision!=revision
            if obsolete:
                with suppress(Exception): await remove_buttons(c.message,lambda key:key.startswith('p:') and key.endswith(':'+pid))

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
                request_id=f'telegram-callback:{c.id}'
                async with processing(c.message):
                    result=await agent.run(u,f,'',[],request_id=request_id,action=action)
                # State revision/ownership prevents a second execution even from a new callback ID.
                await send_agent_result(c.message.model_copy(update={'from_user':c.from_user}),u,await child_names_in_answer(u,f,result))
                await refresh_after_agent(c.message.model_copy(update={'from_user':c.from_user}),u,f,request_id)
                async with sessions() as s:
                    current=await s.get(DialogFlow,action[0])
                    obsolete=not current or current.user_id!=u.id or current.family_id!=f.id or current.revision!=action[1]
                if obsolete:
                    with suppress(Exception): await remove_buttons(c.message,lambda key:key.startswith(f'f:{action[0]}:{action[1]}:'))
        except DomainError as e: await c.message.answer(str(e))
        except Exception: await c.message.answer('Не удалось обработать выбор. Напишите «Продолжить», чтобы открыть сохранённые просьбы.')

    @r.callback_query(F.data.startswith('ec:'))
    async def approval_callback(c:CallbackQuery):
        if not isinstance(c.message,Message) or c.message.chat.type!=ChatType.PRIVATE or c.message.chat.id!=c.from_user.id:
            await c.answer('Недоступно.',show_alert=True); return
        import re
        match=re.fullmatch(r'ec:(\d{1,18}):(yes|no)',c.data or '')
        if not match: await c.answer('Кнопка устарела.',show_alert=True); return
        try:
            async with sessions.begin() as s:
                u,f=await account(c,s); result=await Services(s,u,f,getattr(settings,'task_recovery_days',14)).approve(int(match[1]),match[2]=='yes')
            with suppress(Exception): await remove_buttons(c.message)
            await c.answer(views.action_screen(result)[0].render()[0][:190])
        except DomainError as e: await c.answer(str(e)[:190],show_alert=True)
        except Exception: await c.answer('Не удалось проверить согласование. Повторите позже.',show_alert=True)
    async def study_action(m,action,session_id=None,number=None,response=None,*,topic=None):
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
                    if session_id is None:
                        rows=(await tutor.pending(svc))['sessions']
                        matches=[row for row in rows if topic is None or topic==phrases.normalized(row['topic'])]
                        if len(matches)==1:
                            session_id=matches[0]['session_id']
                        else:
                            result={'sessions':rows}
                    if session_id is not None:
                        result=await getattr(tutor,action)(svc,session_id)
            if 'sessions' in result:
                rows=result['sessions']
                await send_list(m,rows,lambda batch:[Text(Bold('📚 Мои занятия'), '\nНапиши «Продолжи занятие» и название темы.')]+[Text(f"{x['topic']} · {x['answered']}/{x['total']}") for x in batch] if batch else [Text('Нет незавершённых занятий. Напиши, какую тему хочешь разобрать.')],lambda x:[[(f"Продолжить: {x['topic']}",f"ui:study_resume:{x['session_id']}")]])
                return
            if result['status']=='EVALUATING':
                # Commit the final answer before the fallible external model call.
                await clear_study_question(m,session_id)
                try:
                    async with sessions.begin() as s:
                        u,f=await account(m,s); grade=await tutor.evaluate(Services(s,u,f),session_id)
                    result={'status':'COMPLETED','result':grade,'session_id':session_id}
                except Exception:
                    await m.answer('Я сохранил ответы. Сейчас проверка недоступна. Вернись к занятию чуть позже.',
                                   reply_markup=ui_keyboard([[('Продолжить занятие',f'ui:study_resume:{session_id}')]])); return
            status=result['status']; sid=result['session_id']
            if status!='QUESTIONING':
                await clear_study_question(m,sid)
            if status=='QUESTIONING':
                await clear_study_question(m)
                sent=await m.answer(**Text(Bold(f"📚 Вопрос {result['number']} из {result['total']}"), '\n\n',result['question'],
                    '\n\nНапиши ответ обычным сообщением. Если нужна пауза, напиши «Отложи занятие».').as_kwargs(),reply_markup=study_keyboard(sid,status))
                if redis is not None:
                    await redis.set(prompt_key(m),json.dumps({'step':'study_answer','session_id':sid,'number':result['number'],'message_id':getattr(sent,'message_id',None)}),ex=900)
            elif status=='EXPLAINING':
                sources='\n'.join(f"{x['title']}, стр. {x['page']}" for x in result.get('sources',[]))
                await send_screen(m,views.agent_screen((result.get('explanation') or 'Объяснение этой темы недоступно.')+
                    ('\n\n📖 Материалы\n'+sources if sources else '')+
                    '\n\nКогда будешь готов, напиши «Начать проверку». Можно попросить «Объясни по-другому».'),study_keyboard(sid))
            elif status=='COMPLETED':
                grade=result['result']; percent=grade.get('percent',round(100*grade['score']/grade['max_score']))
                await send_screen(m,views.agent_screen(f"📚 Итог занятия\n{grade['score']} из {grade['max_score']} баллов · {percent}%\n\n"+
                    '\n\n'.join(filter(None,(grade.get('feedback'),grade.get('recommendations'))))))
            elif status=='CANCELLED': await m.answer('Занятие отменено. Когда захочешь вернуться к учёбе, напиши любую тему.')
            else: await m.answer('Занятие ещё не готово.',reply_markup=ui_keyboard([[('Продолжить занятие',f'ui:study_resume:{sid}')]]))
        except DomainError as e:
            await m.answer(str(e)); return False
        except Exception:
            await m.answer('Сейчас не удалось открыть занятие.',reply_markup=ui_keyboard([[('Мои занятия','ui:study')]])); return False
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
            await m.answer('Откройте «Мои занятия» и выберите нужную тему.'); return
        async with processing(m):
            await study_action(m,{'/study_ready':'ready','/study_resume':'resume','/study_explain':'reexplain','/study_cancel':'cancel'}[command],sid)

    async def study_reply(m,text):
        quoted=m.reply_to_message
        if not quoted or not quoted.from_user or quoted.from_user.id!=m.bot.id: return False
        match=re.match(r'^Учёба #(\d+) · вопрос (\d+)/\d+\n',quoted.text or '')
        if not match: return False
        async with processing(m): await study_action(m,'answer',int(match[1]),int(match[2]),text)
        return True

    async def clear_study_question(m,session_id=None):
        raw=await redis.get(prompt_key(m)) if redis is not None else None
        state=json.loads(raw) if raw and raw.startswith('{') else {}
        if state.get('step')=='study_answer' and session_id in (None,state['session_id']):
            await redis.delete(prompt_key(m))
            if state.get('message_id'):
                with suppress(Exception): await m.bot.edit_message_reply_markup(chat_id=m.chat.id,message_id=state['message_id'],reply_markup=None)

    async def pause_study(m):
        await clear_study_question(m)
        await m.answer('Прогресс сохранён. Когда будет удобно, напиши «Продолжи занятие».',
                       reply_markup=ui_keyboard([[('Мои занятия','ui:study')]]))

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
            await conversation(m,text)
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
                lines.append(f'• {d.title} — {metadata} — {states[d.status]}')
            lines.append('Для удаления напишите «Удали учебник» и его название.')
            return '\n'.join(lines)
        await execute(m,get)

    @r.message(Command('book_delete'))
    async def book_delete(m:Message, *, query=None):
        try:
            query=(query or args(m)).strip(' «»"№')
            require(query,'Назовите учебник, который хотите удалить.')
            async with sessions() as s:
                u,_=await account(m,s)
                docs=await rag.list_documents(s,u)
                exact=[d for d in docs if phrases.normalized(d.title)==phrases.normalized(query)]
                matches=([d for d in docs if str(d.id)==query] if query.isdecimal() else
                         exact or [d for d in docs if phrases.normalized(query) in phrases.normalized(d.title)])
                require(len(matches)==1,'В списке несколько подходящих учебников. Напишите номер рядом с названием.' if matches else 'Учебник не найден. Напишите «Покажи учебники», чтобы увидеть список.')
                doc=matches[0]
            key=f'rag:delete:{m.from_user.id}'
            await redis.set(key,str(doc.id),ex=settings.deletion_confirmation_seconds)
            await onboarding.ask(m,'delete_book',f'Удалить учебник «{doc.title}» для всей семьи? Напишите «Да, удалить», чтобы подтвердить.',book_id=doc.id)
        except DomainError as e: await m.answer(str(e))
        except (ValueError,TypeError): await m.answer('Назовите учебник из списка.')
        except Exception: await m.answer('Сервис временно недоступен.')

    @r.message(Command('book_delete_confirm'))
    async def book_delete_confirm(m:Message, ident=None):
        ident=ident or (int(args(m)) if args(m).isdecimal() else 0)
        async def remove(svc):
            require(ident>0,'Назовите учебник из списка.')
            key=f'rag:delete:{m.from_user.id}'
            require(await redis.get(key)==str(ident),'Подтверждение истекло. Попросите удалить учебник ещё раз.')
            await rag.delete_document(svc.s,svc.u,ident)
            await redis.delete(key,prompt_key(m))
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
                await m.answer(f'📚 Учебник в очереди на обработку. Проверить готовность можно фразой «Покажи учебники». Для занятий подходят учебные материалы без личных данных.')
            else:
                await m.answer(f'Этот PDF уже есть в учебниках семьи.')
        except DomainError as e: await m.answer(str(e))
        except Exception: await m.answer('Не удалось принять PDF. Попробуйте позже.')
    async def ask_reply(m,prompt,*,parent_id=None,**fields):
        require(redis is not None,'Сервис диалога недоступен.')
        message=await m.answer(prompt,reply_markup=ForceReply())
        value=json.dumps({'message':str(message.message_id),'parent_id':parent_id,**fields})
        await redis.set(f'ui:prompt:{m.from_user.id}',value,ex=900)

    async def ui_reply(m,text):
        quoted=m.reply_to_message
        if not quoted or not quoted.from_user or quoted.from_user.id!=m.bot.id: return False
        prompt=quoted.text or ''
        if not prompt.startswith('Спутник · '): return False
        key=f'ui:prompt:{m.from_user.id}'
        stored=await redis.get(key) if redis is not None else None
        payload=json.loads(stored) if stored and stored.startswith('{') else {}
        if (payload.get('message') if payload else stored)!=str(quoted.message_id):
            await m.answer('Запрос устарел или отменён. Откройте раздел заново.'); return True
        await redis.delete(key)
        if text.strip().casefold() in ('отмена','cancel') and prompt.startswith('Спутник · '):
            await m.answer('Действие отменено.'); return True
        if prompt=='Спутник · регистрация родителя\nКак вас зовут? Напишите имя или псевдоним, или «отмена».':
            await create_family(m,text); return True
        if payload.get('parent_id') and prompt.startswith('Спутник · обращение к родителю'):
            async def change(svc):
                result=await svc.set_parent_alias(payload['parent_id'],None if text.strip().casefold()=='сброс' else text)
                return 'Обращение сохранено: '+result['label']+'.'
            await execute(m,change); await redis.delete(f'chat:{m.from_user.id}'); return True
        if payload.get('kind')=='return_task':
            success=await execute(m,lambda svc:svc.reject_task(payload['oid'],payload['version'],text),views.action_screen)
            if success:
                await refresh_list(m,'tasks')
                if payload.get('origin'):
                    with suppress(Exception): await m.bot.edit_message_reply_markup(chat_id=m.chat.id,message_id=payload['origin'],reply_markup=None)
            return True
        match=re.fullmatch(r'Спутник · возврат №(\d+) / попытка (\d+)\nНапишите причину возврата или «отмена».',prompt)
        if match:
            await execute(m,lambda svc:svc.reject_task(int(match[1]),int(match[2]),text),views.action_screen); return True
        match=re.fullmatch(r'Спутник · изменение напоминания №(\d+) / версия (\d+)\nОтветьте: ГГГГ-ММ-ДД ЧЧ:ММ или «отмена».',prompt)
        if match or payload.get('kind')=='rem_edit':
            async def edit(svc):
                ident,version=(int(match[1]),int(match[2])) if match else (payload['oid'],payload['version']); rule=await svc.reminder_target(ident)
                require(rule.version==version,'Напоминание изменилось. /reminders')
                parts=text.strip().split(); require(len(parts)==2,'Формат: ГГГГ-ММ-ДД ЧЧ:ММ. /reminders')
                await svc.edit_reminder(ident,rule.title,*parts,rule.recurrence,rule.weekdays)
                return 'Напоминание изменено.'
            if await execute(m,edit): await refresh_list(m,'reminders')
            return True
        if prompt=='Спутник · покупка\nНапишите названия товаров через запятую, или «отмена».':
            titles=[x.strip() for x in re.split(r'[,\n]',text) if x.strip()]
            if not 1<=len(titles)<=20 or any(len(x)>200 for x in titles):
                await m.answer('Укажите от 1 до 20 названий длиной до 200 символов. /shopping'); return True
            await talk(m,'Добавление покупок',direct_tool=('add_shopping_items',{'titles':titles})); return True
        if prompt=='Спутник · напоминание\nНапишите, о чём и когда напомнить, или «отмена».':
            await talk(m,'/new Создай напоминание: '+text); return True
        return False

    @r.message(Command('return_task'))
    async def return_task(m:Message):
        parts=args(m).split(maxsplit=2)
        if len(parts)!=3: return await m.answer('Откройте поручения и нажмите «Вернуть» у нужного поручения.')
        await execute(m,lambda svc:svc.reject_task(int(parts[0]),int(parts[1]),parts[2]),views.action_screen)

    @r.callback_query(F.data.startswith('ui:'))
    async def ui_callback(c:CallbackQuery):
        if not isinstance(c.message,Message) or c.message.chat.type!=ChatType.PRIVATE or c.message.chat.id!=c.from_user.id:
            return await c.answer('Недоступно.',show_alert=True)
        parts=(c.data or '').split(':'); action=parts[1]; values=parts[2:]
        # The message belongs to the bot; use the authenticated callback actor, not its author.
        m=c.message.model_copy(update={'from_user':c.from_user,'text':None})
        acknowledged=False
        async def ack(text=None):
            nonlocal acknowledged
            if not acknowledged:
                acknowledged=True
                with suppress(Exception):
                    if text: await c.answer(agent_reply_text(text))
                    else: await c.answer()
        try:
            async with sessions() as s: await account(c,s)
            if action not in ('done','confirm','buy','rem_stop','shop_remove','invite_remove','notify_retry'):
                await ack()
            if action in ('menu','children','study','study_later','invite_help','approvals','settings','reminders','shopping','invites') and not values:
                if action=='menu': await start(m)
                elif action=='children': await children(m)
                elif action=='study': await study_action(m,'list')
                elif action=='study_later':
                    await pause_study(m)
                    with suppress(Exception): await remove_buttons(c.message)
                elif action=='invite_help': await invite(m)
                elif action=='settings': await preferences(m)
                elif action=='reminders':
                    with suppress(Exception): await c.message.edit_reply_markup(reply_markup=None)
                    await reminders(m)
                elif action=='invites':
                    with suppress(Exception): await remove_buttons(c.message)
                    await invitations(m)
                elif action=='shopping':
                    with suppress(Exception): await c.message.edit_reply_markup(reply_markup=None)
                    await shopping(m)
                else: await approvals(m)
                return
            if action in ('invite_revoke','invite_remove') and len(values)==1 and re.fullmatch(r'[0-9a-f]{16}',values[0]):
                if action=='invite_revoke':
                    async with sessions.begin() as s: rows=await Accounts(s,settings).invitations(c.from_user.id)
                    item=next((x for x in rows if x['id']==values[0]),None); require(item,'Приглашение уже недоступно.')
                    await m.answer('Отозвать приглашение для '+views.ROLE_NAMES[item['role']].lower()+'?',
                        reply_markup=ui_keyboard([[('Да, отозвать','ui:invite_remove:'+values[0]),('Назад','ui:invites')]])); return
                async with sessions.begin() as s: await Accounts(s,settings).revoke(c.from_user.id,values[0])
                await ack('Приглашение отозвано.')
                await refresh_list(m,'invites',clicked=c.message); return
            if action=='own_name' and not values: return await own_name(m)
            if action=='profile' and not values:
                async with sessions() as s: u,_=await account(m,s)
                return await show_profile(m,u)
            if action=='profile_note' and not values: return await onboarding.ask(m,'profile_note',NOTE)
            if action=='profile_note_delete' and not values: return await onboarding.save_note(m,None)
            if action=='invite_parent' and not values: return await issue_invitation(m,'parent')
            if action=='commands' and not values: return await help_cmd(m,detailed=True)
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
                    await send_agent_result(m,u,await child_names_in_answer(u,f,result),show_suspended=action=='resume')
                return
            if action=='parent_alias' and len(values)==1:
                async with sessions() as s:
                    u,f=await account(c,s); rows=await Services(s,u,f).parent_profiles()
                row=next((x for x in rows if x['id']==values[0]),None); require(row,'Родитель не найден.')
                await ask_reply(m,'Спутник · обращение к родителю '+row['name']+'\nНапишите имя, «сброс» или «отмена».',parent_id=row['id']); return
            if action in ('child','child_clear'):
                require((action=='child_clear' and not values) or (action=='child' and len(values)==1 and re.fullmatch(r'[0-9a-f]{32}',values[0])),'Кнопка устарела.')
                async with sessions.begin() as s:
                    u,f=await account(c,s); await Services(s,u,f).select_child(values[0] if values else None)
                if redis is not None: await redis.delete(f'chat:{c.from_user.id}',f'ui:prompt:{c.from_user.id}')
                await children(m); return
            if action in ('shop_add','rem_add') and not values:
                prompt={'shop_add':'покупка\nНапишите названия товаров через запятую','rem_add':'напоминание\nНапишите, о чём и когда напомнить'}[action]
                await ask_reply(m,'Спутник · '+prompt+', или «отмена».'); return
            require(all(re.fullmatch(r'\d{1,10}',x) for x in values),'Кнопка устарела.')
            nums=list(map(int,values))
            if action in ('ready','explain','study_resume','study_cancel') and len(nums)==1:
                async with processing(m):
                    success=await study_action(m,{'ready':'ready','explain':'reexplain','study_resume':'resume','study_cancel':'cancel'}[action],nums[0])
                if success is not False:
                    with suppress(Exception): await remove_buttons(c.message,lambda key:key=='ui:study_later' or key in {f'ui:{a}:{nums[0]}' for a in ('ready','explain','study_resume','study_cancel')})
                return
            if action in ('done','confirm','reject','rem_edit','rem_cancel','rem_stop') and len(nums)==2:
                oid,version=nums
                async with sessions.begin() as s:
                    u,f=await account(c,s); svc=Services(s,u,f)
                    if action=='done': result=await svc.done(oid,attempt=version)
                    elif action=='confirm': result=await svc.confirm(oid,attempt=version)
                    elif action=='reject':
                        svc.parent(); o,t=await svc.occurrence(oid)
                        require(t.active and o.status=='done' and o.attempt==version,'Поручение уже изменилось. /tasks'); title=t.description
                    elif action in ('rem_edit','rem_cancel'):
                        rule=await svc.reminder_target(oid); require(rule.version==version,'Напоминание изменилось. /reminders'); title=rule.title
                    else: result=await svc.cancel_reminder(oid,version=version)
                if action=='reject': await ask_reply(m,f'Спутник · возврат «{title}»\nНапишите причину возврата или «отмена».',kind='return_task',oid=oid,version=version,origin=c.message.message_id if not c.message.reply_markup or not any(b.callback_data=='ui:menu' for row in c.message.reply_markup.inline_keyboard for b in row) else None); return
                if action=='rem_edit': await ask_reply(m,f'Спутник · изменение «{title}»\nОтветьте: ГГГГ-ММ-ДД ЧЧ:ММ или «отмена».',kind='rem_edit',oid=oid,version=version); return
                if action=='rem_cancel':
                    await m.answer(f'Отменить напоминание «{title}»?',reply_markup=ui_keyboard([[('Да, отменить',f'ui:rem_stop:{oid}:{version}'),('Назад','ui:reminders')]])); return
                if action=='rem_stop':
                    await ack('Напоминание отменено.')
                    await refresh_list(m,'reminders',clicked=c.message)
                else:
                    await ack('Поручение выполнено.' if action=='done' else 'Выполнение подтверждено.')
                    await refresh_list(m,'tasks',clicked=c.message)
            elif action=='notify_retry' and len(nums)==1:
                async with sessions.begin() as s:
                    u,f=await account(c,s); await Services(s,u,f).retry_notification(nums[0])
                await ack('Уведомление ожидает отправки.')
                await refresh_list(m,'notifications',clicked=c.message)
            elif action=='buy' and len(nums)==1:
                async with sessions.begin() as s:
                    u,f=await account(c,s); await Services(s,u,f).change_item(nums[0],'buy')
                await ack('Покупка отмечена.')
                await refresh_list(m,'shopping',clicked=c.message)
            elif action in ('shop_delete','shop_remove') and len(nums)==2 and nums[1] in (0,1):
                async with sessions.begin() as s:
                    u,f=await account(c,s); svc=Services(s,u,f)
                    await svc.lock_shopping()
                    item=next((x for x in await svc.shopping() if x['id']==nums[0]),None)
                    require(item and int(item['purchased'])==nums[1],'Покупка изменилась. /shopping')
                    if action=='shop_remove': await svc.change_item(nums[0],'delete')
                if action=='shop_delete':
                    await m.answer(f"Удалить «{item['title']}»?",reply_markup=ui_keyboard([[('Да, удалить',f'ui:shop_remove:{nums[0]}:{nums[1]}'),('Назад','ui:shopping')]])); return
                await ack('Товар удалён.')
                await refresh_list(m,'shopping',clicked=c.message)
            else: raise DomainError('Кнопка устарела. /menu')
            # Keep unrelated buttons in multi-object list usable; refresh via menu.
        except DomainError as e:
            if not acknowledged: await ack(str(e)[:190])
            else: await m.answer(agent_reply_text(str(e)))
            if e.code in ('not_found','conflict'):
                section={'buy':'shopping','shop_remove':'shopping','done':'tasks','confirm':'tasks','rem_stop':'reminders','invite_remove':'invites','notify_retry':'notifications'}.get(action)
                if section: await refresh_list(m,section,clicked=c.message)
        except Exception:
            if not acknowledged: await ack('Не удалось обработать действие. Проверьте результат перед повтором.')
            else: await m.answer('Не удалось обработать действие. Проверьте результат перед повтором.')
        finally:
            if not acknowledged: await ack()

    async def show_profile(m,u):
        profile=Text('Имя в профиле — ', Bold(u.name or 'пока без имени'), '. Роль в семье — ', views.ROLE_NAMES[u.role].lower(), '.')
        if u.role=='child' and u.grade:
            profile += Text(f'\nКласс — {u.grade}.')
        if u.profile_note:
            profile += Text('\nО себе — ', u.profile_note)
        profile += Text('\n\nХочешь другое обращение? Напиши «Зови меня Саша».' if u.role=='child'
                        else '\n\nХотите другое обращение? Напишите «Зови меня Саша».')
        rows=[[('Изменить моё имя','ui:own_name')],[('Изменить заметку' if u.profile_note else 'Записать о себе','ui:profile_note')]]
        if u.profile_note:
            rows.append([('Удалить заметку','ui:profile_note_delete')])
        await m.answer(**profile.as_kwargs(),reply_markup=ui_keyboard(rows) if redis is not None else None)

    async def set_selected_child(m,name):
        async def change(svc):
            if name is None:
                await svc.select_child(None)
                return 'Сбросил выбор школьника.'
            rows=await svc.children()
            wanted=phrases.normalized(name.strip('«»"'))
            matches=[x for x in rows if phrases.normalized(x['label'])==wanted]
            require(len(matches)==1,'Напишите «Покажи школьников» и уточните имя из списка.')
            await svc.select_child(matches[0]['id'])
            return f'Дальше буду показывать дела школьника «{matches[0]["label"]}».'
        await execute(m,change)

    async def rename_selected_child(svc,name):
        stored=await svc.rename_child(name.strip('«»"'))
        return f'Имя школьника сохранено. Буду обращаться «{stored}».'

    async def return_by_description(m,query):
        try:
            async with sessions() as s:
                u,f=await account(m,s); svc=Services(s,u,f)
                review=await svc.review_tasks()
                wanted=phrases.normalized(query.strip(' «»"№'))
                eligible=[x for x in review if x['status']=='done']
                if wanted.isdecimal():
                    matches=[x for x in eligible if str(x['id'])==wanted]
                else:
                    matches=[x for x in eligible if phrases.normalized(x['description'])==wanted]
                require(len(matches)==1,'Откройте «Поручения» и уточните название выполненного поручения.')
                task=matches[0]
            await onboarding.ask(m,'return_task',f'Что нужно доработать в поручении «{task["description"]}»?',
                                 occurrence_id=task['id'],attempt=task.get('attempt',0))
        except DomainError as exc:
            await m.answer(str(exc))

    async def plan_from_text(m,command,query=None):
        from app.agent.plans import Plans, first_pending
        if command=='plans' or not query and command not in ('plan_answer',):
            return await talk(m,'/'+command)
        try:
            async with sessions() as s: u,f=await account(m,s)
            rows=await Plans(sessions,agent.journal,settings).list(u,f)
            matches=[]
            for row in rows:
                idx=first_pending(row.payload)
                if idx is not None and (query is None or query==phrases.normalized(row.payload['steps'][idx]['request'])):
                    matches.append(row)
            if len(matches)!=1:
                await m.answer('Уточните план. После «Продолжи план» можно написать точный текст следующего шага.')
                return await talk(m,'/plans')
            pid=matches[0].id
            if command=='plan_answer':
                return await onboarding.ask(m,'plan_answer','Напишите ответ на вопрос плана.',plan_id=pid)
            await talk(m,f'/{command} {pid}')
        except DomainError as exc:
            await m.answer(str(exc))

    async def conversation(m,text):
        phrase=phrases.normalized(text)
        section=phrases.navigation(phrase)
        raw=await redis.get(prompt_key(m)) if redis is not None else None
        state=json.loads(raw) if raw and raw.startswith('{') else {}
        step=state.get('step')
        if step in ('delete_data','delete_book'):
            if phrase in ('отмена','нет','назад'):
                if step=='delete_data': return await delete_cancel(m)
                await redis.delete(prompt_key(m),f'rag:delete:{m.from_user.id}')
                return await m.answer('Удаление учебника отменено.')
            if not phrases.confirmed(text):
                return await m.answer('Если хотите удалить, напишите «Да, удалить». Чтобы выйти, напишите «Отмена».')
            await redis.delete(prompt_key(m))
            if step=='delete_data': return await delete_confirm(m,state['digest'])
            return await book_delete_confirm(m,state['book_id'])
        if step=='return_task':
            if phrase in ('отмена','назад'): return await onboarding.consume(m,text,state)
            await redis.delete(prompt_key(m))
            return await execute(m,lambda svc:svc.reject_task(state['occurrence_id'],state['attempt'],text),views.action_screen)
        if step=='study_answer':
            if phrase in ('отложи занятие','отложить занятие','отмена','назад'):
                return await pause_study(m)
            lesson=phrases.study_action(phrase)
            if lesson:
                action,target=lesson
                if not target:
                    return await study_action(m,action,state['session_id'])
            elif phrase in ('очисти историю чата','очисти переписку','очистить историю чата','забудь наш разговор'):
                return await forget(m)
            elif section not in ('мои занятия','главное меню'):
                return await study_action(m,'answer',state['session_id'],state['number'],text)
            await clear_study_question(m)
            state={}
        if state.get('step'):
            if state['step']=='plan_answer':
                await redis.delete(prompt_key(m))
                if text.strip().casefold()=='отмена':
                    return await m.answer('Ответ отложен.')
                return await talk(m,f'/plan_answer {state["plan_id"]} {text.strip()}')
            if state['step']=='demo' and text.strip().casefold() not in ('отмена','назад','cancel'):
                if await allow(redis,'demo',m.from_user.id,settings.demo_attempts_per_window,settings.join_window_seconds):
                    await redis.delete(prompt_key(m))
                    await run_demo(m,text.strip())
                else: await m.answer('Слишком много попыток. Попробуйте позже.')
            else: await onboarding.consume(m,text,state)
            return
        if await ui_reply(m,text) or await study_reply(m,text): return
        if phrase in ('демо','открой демо','демонстрация'): return await demo(m)
        async with sessions() as s: u=await s.get(User,m.from_user.id)
        link=INVITE_LINK.fullmatch(text.strip())
        if redis is not None and (link or re.fullmatch(TOKEN,text.strip())):
            return await onboarding.invite(m,link[1] if link else text.strip())
        if not u:
            if phrase in ('я родитель','родитель','я мама','мама','я папа','папа','создать семью','хочу создать семью'):
                return await register(m)
            if phrase in ('я школьник','я школьница','я ученик','я ученица','у меня есть код','меня пригласили','школьник'):
                return await join_help(m)
            return await start(m)
        if phrase in ('как пользоваться','помощь','что ты умеешь','как начать'): return await help_cmd(m)
        if phrase in ('кто ты','кто тебя создал','кто твои создатели','расскажи о себе'):
            return await m.answer(**Text(Bold('🛰️ Я Спутник'), '\nПомогаю вашей семье не терять важное: утром подскажу расписание, '
                                  'днём напомню о делах, а за уроками помогу разобрать трудную тему. Меня создала команда Unicorn.').as_kwargs())
        if phrase in ('кто я','как меня зовут','как ты меня записал','как я записан','как я записана','какая у меня роль','мой профиль'):
            return await show_profile(m,u)
        if redis is not None:
            normalized=' '.join(text.split())
            rename=RENAME_REQUEST.fullmatch(normalized.rstrip('?!.'))
            if rename or phrase in ('как изменить имя','хочу поменять имя','хочу изменить имя'):
                if rename and (rename[1] or rename[2]):
                    return await onboarding.consume(m,rename[1] or rename[2],{'step':'own_name'})
                return await own_name(m)
            alias=NAME_PREFIX.match(normalized)
            if alias and not alias['intro']:
                return await onboarding.consume(m,normalized,{'step':'own_name'})
            note=NOTE_REQUEST.fullmatch(text.strip())
            if note:
                value=note[1].strip(' «»"')
                return await onboarding.save_note(m,value) if value else await onboarding.ask(m,'profile_note',NOTE)
            if phrase in ('удали заметку обо мне','удали мою заметку','удали заметку о себе'):
                return await onboarding.save_note(m,None)
        sections={
            'главное меню':start, 'меню':start, 'расписание':schedule, 'расписание на неделю':schedule,
            'сегодня':today, 'план на сегодня':today, 'что у меня сегодня':today, 'погода':weather_cmd,
            'погода сегодня':weather_cmd, 'погода на сегодня':weather_cmd,
            'покупки':shopping, 'список покупок':shopping, 'общий список покупок':shopping, 'что купить':shopping,
            'поручения':tasks, 'мои поручения':tasks, 'список поручений':tasks,
            'отчет':reports, 'отчеты':reports, 'настройки':preferences, 'напоминания':reminders, 'мои напоминания':reminders,
            'согласования':approvals, 'согласования календаря':approvals, 'запросы на согласование':approvals,
            'школьников':children, 'школьники':children, 'детей':children, 'моя семья':parents_screen, 'моих родителей':parents_screen,
            'учебники':books, 'учебники семьи':books, 'уведомления':notifications, 'мои уведомления':notifications,
            'приглашения':invitations, 'активные приглашения':invitations,
            'помощь с уроками':homework, 'учеба':homework,
        }
        handler=sections.get(section)
        if handler:
            return await handler(m)
        period=re.fullmatch(r'отчет(?:ы)? (?:за )?(день|неделю|месяц|сегодня)',section)
        if period:
            return await reports(m,period={'день':'day','сегодня':'day','неделю':'week','месяц':'month'}[period[1]])
        dates=re.fullmatch(r'отчет (?:за период )?с (\d{4}-\d{2}-\d{2}) по (\d{4}-\d{2}-\d{2})',section)
        if dates:
            return await reports(m,period='custom',dates=dates.groups())
        notice=re.fullmatch(r'(?:(недоставленные|отправленные|ожидающие|отмененные) )?уведомления(?:[ ,·]+страница (\d{1,5}))?',section)
        if notice:
            status={'недоставленные':'failed','отправленные':'sent','ожидающие':'pending','отмененные':'cancelled'}.get(notice[1])
            return await notifications(m,filters=[x for x in (status,notice[2]) if x])
        retry=re.fullmatch(r'повтори(?:ть)? доставку(?: уведомления)?\s+№?\s*(\d{1,10})',phrase)
        if retry:
            return await execute(m,lambda svc:svc.retry_notification(int(retry[1])))
        decision=re.fullmatch(r'(согласуй|одобри|подтверди|отклони) (?:запрос|изменение календаря)\s+№?\s*(\d{1,10})',phrase)
        if decision:
            return await execute(m,lambda svc:svc.approve(int(decision[2]),decision[1]!='отклони'),views.action_screen)
        done_request=re.fullmatch(r'(?:отметь поручение\s+№?\s*(\d{1,10}) выполненным|поручение\s+№?\s*(\d{1,10}) выполнено)',phrase)
        if done_request:
            return await execute(m,lambda svc:svc.done(int(done_request[1] or done_request[2])),views.action_screen)
        task_review=re.fullmatch(r'(подтверди поручение|комментарий к поручению)\s+№?\s*(\d{1,10})(?:\s*[:—]\s*(.+))?',
                                 text.strip(),re.I|re.S)
        if task_review:
            comment=task_review[3] or ''
            oid=int(task_review[2])
            if task_review[1].casefold().startswith('подтверди'):
                return await execute(m,lambda svc:svc.confirm(oid,comment),views.action_screen)
            if comment:
                return await execute(m,lambda svc:svc.comment_task(oid,comment,source_message_id=m.message_id),views.action_screen)
            return await m.answer('Напишите комментарий и название поручения, например «Комментарий к поручению Помыть посуду: Спасибо за помощь».')
        if phrase in ('пригласи школьника','пригласи ребенка','пригласи ученика','пригласить школьника'):
            return await issue_invitation(m,'child')
        if phrase in ('пригласи родителя','пригласи второго родителя','пригласить родителя'):
            return await issue_invitation(m,'parent')
        revocation=re.fullmatch(r'отзови приглашение\s+№?\s*(\d{1,5})',phrase)
        if revocation:
            try:
                raw_invites=await redis.get(f'ui:invites:{m.from_user.id}')
                ids=json.loads(raw_invites) if raw_invites else []
                index=int(revocation[1])-1
                require(0<=index<len(ids),'Сначала напишите «Покажи приглашения», чтобы получить актуальный список.')
                async with sessions.begin() as s:
                    await Accounts(s,settings).revoke(m.from_user.id,ids[index])
                await m.answer('Приглашение отозвано.')
                await refresh_list(m,'invites')
            except DomainError as exc:
                await m.answer(str(exc))
            return
        selected=re.fullmatch(r'выбери (?:школьника|ребенка) (.+)',phrase)
        if selected and u.role=='parent':
            return await set_selected_child(m,selected[1])
        if phrase in ('сбрось выбор школьника','сбросить выбор школьника'):
            return await set_selected_child(m,None)
        renamed=re.fullmatch(r'(?:измени|поменяй) имя (?:школьника|реб[её]нка) на (.+)',text.strip().rstrip('!.?'),re.I)
        if renamed:
            return await execute(m,lambda svc:rename_selected_child(svc,renamed[1]))
        returned=re.fullmatch(r'верни поручение (.+?) на доработку',phrase)
        if returned:
            return await return_by_description(m,returned[1])
        removed=re.fullmatch(r'(?:удали|удалить) учебник\s+(.+)',text.strip().rstrip('!.?'),re.I)
        if removed:
            return await book_delete(m,query=removed[1])
        if phrase in ('удали мой аккаунт','удали мой профиль','удалить аккаунт','удали аккаунт','удали мою семью','удали семью','удалить семью'):
            return await delete_request(m,'family' if 'семью' in phrase else 'account')
        if phrase in ('очисти историю чата','очисти переписку','очистить историю чата','забудь наш разговор'):
            return await forget(m)
        voice_match=re.fullmatch(r'(включи|выключи|отключи|включить|выключить) озвучивание',phrase)
        if voice_match:
            async def change_voice(svc):
                svc.u.voice_reply=voice_match[1].startswith('включ')
                return 'Озвучивание включено.' if svc.u.voice_reply else 'Озвучивание выключено.'
            return await execute(m,change_voice)
        if section in ('мои планы','планы','сохраненные планы'):
            return await plan_from_text(m,'plans')
        if phrase in ('продолжи план с текущей датой','продолжить план с текущей датой'):
            from app.agent.plans import Plans
            async with sessions() as s: _,f=await account(m,s)
            plans=await Plans(sessions,agent.journal,settings).list(u,f)
            if len(plans)==1:
                return await talk(m,f'/plan_resume {plans[0].id} today')
            return await talk(m,'/plans')
        for prefix,command in (('продолжи план','plan_resume'),('отмени план','plan_cancel'),
                               ('пропусти шаг плана','plan_skip'),('ответить на вопрос плана','plan_answer')):
            if phrase==prefix or phrase.startswith(prefix+' '):
                return await plan_from_text(m,command,phrase[len(prefix):].strip(' «»"') or None)
        if u.role=='child':
            if section in ('мои занятия','занятия','учебные сессии'):
                return await study_action(m,'list')
            if phrase in ('отложи занятие','отложить занятие'):
                return await pause_study(m)
            lesson=phrases.study_action(phrase)
            if lesson:
                action,target=lesson
                ident=int(target) if target and re.fullmatch(r'\d{1,10}',target) else None
                return await study_action(m,action,ident,topic=target.strip('«»"') if target and ident is None else None)
        calendar=re.fullmatch(r'(?:покажи\s+)?(?:только\s+)?семейный календарь(?: на (сегодня|завтра|\d{4}-\d{2}-\d{2}))?',phrase)
        if calendar:
            return await family_calendar(m,calendar[1])
        if phrases.is_greeting(text): return await start(m)
        if phrase in ('продолжить','продолжить просьбу','продолжить отложенную просьбу'):
            return await talk(m,'/resume')
        requested=re.fullmatch(r'продолжи(?:ть)? (?:отложенную )?просьбу (.+)',phrase)
        if requested:
            query=requested[1].strip(' «»"')
            flows=await agent.flows.suspended(u)
            matches=[row for row in flows if query in (
                phrases.normalized(row.payload.get('source') or ''),
                phrases.normalized(row.payload.get('remaining') or ''),
                phrases.normalized(row.payload.get('args',{}).get('description') or ''),
                phrases.normalized(row.payload.get('args',{}).get('title') or ''),
            )]
            return await talk(m,f'/resume {matches[0].id}' if len(matches)==1 else '/resume')
        if phrase in ('отложи просьбу','отложить просьбу','отложи диалог'):
            return await talk(m,'/pause')
        if phrase in ('отмени просьбу','отменить просьбу','отмени диалог'):
            return await talk(m,'/cancel')
        new=re.fullmatch(r'(?:новая просьба|новый запрос)\s*[:—]\s*(.+)',text.strip(),re.I|re.S)
        if new:
            return await talk(m,'/new '+new[1])
        await talk(m,text)

    @r.message(F.text)
    async def text_message(m:Message):
        if m.text.startswith('/'): await m.answer('Напишите, что хотите сделать, обычным сообщением. Например, «Покажи поручения».')
        else: await conversation(m,m.text)
    return r
