import asyncio, io, json, secrets, hashlib, re
from datetime import datetime,timedelta
from zoneinfo import ZoneInfo
from aiogram import Router, F
from aiogram.enums import ChatType
from aiogram.filters import Command, CommandStart
from aiogram.types import Message, BufferedInputFile, CallbackQuery, ForceReply
from aiogram.utils.formatting import Bold, Code, Text, as_list
from sqlalchemy import select
from app.bot import views
from app.bot.keyboards import flow_keyboard, resume_keyboard, parse_flow_callback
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
    if redis is not None:
        middleware=SecurityMiddleware(settings,sessions,redis)
        r.message.outer_middleware(middleware); r.callback_query.outer_middleware(middleware)
    async def account(m,s):
        u=await s.get(User,m.from_user.id); require(u,'Сначала /start или /join КОД КЛАСС.'); f=await s.get(Family,u.family_id); return u,f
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
            async with sessions.begin() as s: await Accounts(s,settings).register_parent(m.from_user.id,m.from_user.first_name,settings.default_city,settings.timezone)
            screen = Text(Bold('🐰 Семья создана'), '\n\nПригласите школьника командой /invite.')
            await m.answer(**screen.as_kwargs(), reply_markup=views.main_keyboard('parent'))
        except DomainError as e: await m.answer(str(e))
    @r.message(Command('invite','invite_parent'))
    async def invite(m:Message):
        try:
            role='parent' if (m.text or '').split()[0].split('@')[0]=='/invite_parent' else 'child'
            async with sessions.begin() as s: token=await Accounts(s,settings).invite(m.from_user.id,role)
            command = f'/join {token} 6' if role == 'child' else f'/join {token}'
            screen = Text(Bold('🔑 Приглашение в семью'), '\nДействует 30 минут. Передайте только члену семьи.',
                          '\n\n', Code(command), '\nУкажите класс школьника вместо 6.' if role == 'child' else '')
            await m.answer(**screen.as_kwargs())
        except DomainError as e: await m.answer(str(e))
    @r.message(Command('join'))
    async def join(m:Message):
        try:
            parts=args(m).split(); require(1<=len(parts)<=2,'Используйте /join КОД КЛАСС.'); grade=int(parts[1]) if len(parts)==2 else None; require(grade is None or 1<=grade<=11,'Класс от 1 до 11.')
            async with sessions.begin() as s: role=await Accounts(s,settings).join(m.from_user.id,m.from_user.first_name,parts[0],grade)
            screen = Text(Bold('🐰 Вы в семье'), '\nРоль — ', views.ROLE_NAMES[role], '.')
            await m.answer(**screen.as_kwargs(), reply_markup=views.main_keyboard(role))
        except (ValueError,DomainError) as e: await m.answer(str(e))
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
                keys=[k for uid in members for k in (f'chat:{uid}',f'security:delete:{uid}',f'rag:delete:{uid}')]
                await redis.delete(*keys)  # fail closed before committing DB erasure
            await m.answer('Данные удалены из приложения. /start')
        except DomainError as e: await m.answer(str(e))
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
        elif args(m): await talk(m,'Выберите поручение.',direct_tool=('mark_task_done',{},args(m)))
        else: await talk(m,"Выберите поручение.",direct_tool=("mark_task_done",{}))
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
                return await m.answer('Формат: /reports [ID школьника] [day|week|month|custom YYYY-MM-DD YYYY-MM-DD]')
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
        try:
            code=settings.demo_access_code.get_secret_value()
            require(settings.demo_mode and len(code)>=12 and code!='change-this-demo-code' and secrets.compare_digest(args(m),code),'Демо отключено или неверный код.')
            async with sessions.begin() as s:
                u=await s.get(User,m.from_user.id)
                if not u:
                    fid=await Accounts(s,settings).register_parent(m.from_user.id,'Родитель',settings.default_city,settings.timezone,demo=True)
                    u=await s.get(User,m.from_user.id); f=await s.get(Family,fid)
                    token=await Accounts(s,settings).invite(u.id,'child')
                    result=f'Демосемья создана. Подключите отдельный аккаунт школьника: /join {token} 6. Затем повторите /demo с кодом для заполнения данных.'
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
    async def send_agent_result(m,u,result,show_suspended=False):
        row=await agent.flows.active(u)
        await answer(m,result,flow_keyboard(row) if row and flow_prompt(row) in result else None)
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
                result=await agent.run(u,f,text,history,request_id=f"telegram:{m.chat.id}:{m.message_id}",direct_tool=direct_tool)
                row=await agent.flows.active(u)
                waiting=bool(row and flow_prompt(row) in result) or 'Ожидается решение родителя.' in result
                if waiting or text.startswith(('/new','/pause','/cancel','/forget')):
                    # Incomplete intent lives in PostgreSQL, never resurrect it from Redis history.
                    await redis.delete(key)
                elif not text.startswith('/'):
                    history=(history+[{'role':'user','content':redact_text(text,model_secrets(settings))},{'role':'assistant','content':redact_text(result,model_secrets(settings))}])[-8:]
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
                await answer(m,'Учебные сессии:\n'+'\n'.join(f"№{x['session_id']} · {x['topic']} · {x['answered']}/{x['total']} · /study_resume {x['session_id']}" for x in rows) if rows else 'Нет незавершённых занятий. /homework тема')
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
            elif status=='EXPLAINING':
                sources='\n'.join(f"{x['title']}, стр. {x['page']}" for x in result.get('sources',[]))
                await answer(m,(result.get('explanation') or 'Старое объяснение не сохранено.')+('\nНайденные материалы учебников:\n'+sources if sources else '\nМатериалы учебника не найдены или недоступны; объяснение основано на общих знаниях модели.')+f'\n\nГотов? /study_ready {sid}\nДругое объяснение: /study_explain {sid}\nОтмена: /study_cancel {sid}')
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
                require(len(parts)==3); await study_action(m,'answer',sid,int(parts[1]),parts[2]); return
            require(len(parts)==1)
        except (ValueError,IndexError,DomainError):
            await m.answer('Формат: /study_answer ID НОМЕР ОТВЕТ или /study_resume ID.'); return
        await study_action(m,{'/study_ready':'ready','/study_resume':'resume','/study_explain':'reexplain','/study_cancel':'cancel'}[command],sid)

    async def study_reply(m,text):
        quoted=m.reply_to_message
        if not quoted or not quoted.from_user or quoted.from_user.id!=m.bot.id: return False
        match=re.match(r'^Учёба #(\d+) · вопрос (\d+)/\d+\n',quoted.text or '')
        if not match: return False
        await study_action(m,'answer',int(match[1]),int(match[2]),text); return True

    @r.message(Command('homework'))
    @r.message(F.text == views.HOMEWORK)
    async def homework(m:Message):
        if args(m): await talk(m,'Помоги разобраться в теме: '+args(m),direct_tool=('explain_homework_topic',{'topic':args(m)}))
        else: await m.answer(**views.HOMEWORK_SCREEN.as_kwargs())
    @r.message(F.voice)
    async def voice(m:Message):
        try:
            async with sessions() as s: await account(m,s)
            require(m.voice.duration<=120 and m.voice.file_size is not None and m.voice.file_size<=settings.max_voice_bytes,'Голосовое сообщение слишком большое.')
            data=io.BytesIO(); await m.bot.download(m.voice,destination=data); require(len(data.getvalue())<=settings.max_voice_bytes); text=await llm.transcribe(data.getvalue())
            if not await study_reply(m,text): await talk(m,text)
        except DomainError as e: await m.answer(str(e))
        except Exception: await m.answer('Не удалось распознать голосовое сообщение.')
    @r.message(Command('books'))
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
    @r.message(F.text)
    async def text_message(m:Message):
        if m.text.startswith('/'): await m.answer('Неизвестная команда. /help')
        elif not await study_reply(m,m.text): await talk(m,m.text)
    return r
