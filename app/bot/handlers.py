import asyncio, io, json, secrets
from datetime import datetime,timedelta
from zoneinfo import ZoneInfo
from aiogram import Router, F
from aiogram.enums import ChatType
from aiogram.filters import Command, CommandStart
from aiogram.types import Message, ReplyKeyboardMarkup, KeyboardButton, BufferedInputFile
from sqlalchemy import select
from app.domain.models import User,Family,Task,Event
from app.domain.services import Accounts,Services,DomainError,require
from app.integrations.weather import weather

HELP='''🐰 Я Зайчик! Пишите или отправляйте голосовые сообщения.
/today — расписание и погода
/schedule — неделя
/tasks — поручения
/done ID — выполнить
/shopping — покупки
/homework тема — помощь с уроками
/weather — прогноз
/reports — отчеты (родитель)
/children — список детей с ID
/invite — пригласить школьника
/invite_parent — пригласить родителя
/join КОД КЛАСС — вступить (класс 1–11 для школьника)
/confirm ID комментарий — подтвердить
/approve ID или /reject ID — решение по календарю
/voice — включить/выключить озвучивание
/forget — очистить контекст диалога
Родитель может загрузить PDF учебника.'''
KEYBOARD=ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text='/today'),KeyboardButton(text='/tasks')],[KeyboardButton(text='/shopping'),KeyboardButton(text='/homework')],[KeyboardButton(text='/schedule'),KeyboardButton(text='/weather')]],resize_keyboard=True)

def args(m): return (m.text or '').partition(' ')[2].strip()
def display(data):
    if not data: return 'Пока ничего нет.'
    if isinstance(data,list):
        return '\n'.join(' • '+ ' | '.join(f'{k}: {v}' for k,v in x.items()) for x in data)
    if isinstance(data,dict):
        if 'tasks' in data and 'homework' in data: return 'Поручения:\n'+display(data['tasks'])+'\nУчебные сессии:\n'+display(data['homework'])
        return '\n'.join(f'{k}: {v}' for k,v in data.items())
    return str(data)

async def answer(m,text):
    for i in range(0,len(text),3800): await m.answer(text[i:i+3800])

def build_router(settings,sessions,agent,llm,rag,redis):
    r=Router(); r.message.filter(F.chat.type==ChatType.PRIVATE)
    async def account(m,s):
        u=await s.get(User,m.from_user.id); require(u,'Сначала /start или /join КОД КЛАСС.'); f=await s.get(Family,u.family_id); return u,f
    async def execute(m,fn):
        try:
            async with sessions.begin() as s:
                u,f=await account(m,s); result=await fn(Services(s,u,f))
            if result is not None: await answer(m,display(result))
        except DomainError as e: await m.answer(str(e))
        except (ValueError,TypeError): await m.answer('Проверьте формат команды. /help')
        except Exception: await m.answer('Сервис временно недоступен. Попробуйте еще раз.')
    @r.message(CommandStart())
    async def start(m:Message):
        async with sessions() as s: u=await s.get(User,m.from_user.id)
        if u: await m.answer('🐰 Привет! Чем помочь?',reply_markup=KEYBOARD)
        else: await m.answer('🐰 Зайчик — семейный помощник. Родитель: /register_parent. Школьник: попросите родителя создать приглашение и отправьте /join КОД КЛАСС. Не присылайте адреса и личные документы.')
    @r.message(Command('register_parent'))
    async def register(m:Message):
        try:
            async with sessions.begin() as s: await Accounts(s).register_parent(m.from_user.id,m.from_user.first_name,settings.default_city,settings.timezone)
            await m.answer('Семья создана. /invite — код для школьника.',reply_markup=KEYBOARD)
        except DomainError as e: await m.answer(str(e))
    @r.message(Command('invite','invite_parent'))
    async def invite(m:Message):
        try:
            role='parent' if (m.text or '').split()[0].split('@')[0]=='/invite_parent' else 'child'
            async with sessions.begin() as s: token=await Accounts(s).invite(m.from_user.id,role)
            await m.answer(f'Код действует 30 минут. Передайте только члену семьи:\n/join {token}'+(' 6' if role=='child' else ''))
        except DomainError as e: await m.answer(str(e))
    @r.message(Command('join'))
    async def join(m:Message):
        try:
            parts=args(m).split(); require(1<=len(parts)<=2,'Используйте /join КОД КЛАСС.'); grade=int(parts[1]) if len(parts)==2 else None; require(grade is None or 1<=grade<=11,'Класс от 1 до 11.')
            async with sessions.begin() as s: role=await Accounts(s).join(m.from_user.id,m.from_user.first_name,parts[0],grade)
            await m.answer(f'Вы присоединились к семье. Роль: {role}.',reply_markup=KEYBOARD)
        except (ValueError,DomainError) as e: await m.answer(str(e))
    @r.message(Command('help'))
    async def help_cmd(m:Message): await m.answer(HELP)
    @r.message(Command('children'))
    async def children(m:Message): await execute(m,lambda svc:svc.children())
    @r.message(Command('tasks'))
    async def tasks(m:Message): await execute(m,lambda svc:svc.tasks(args(m) or None))
    @r.message(Command('shopping'))
    async def shopping(m:Message): await execute(m,lambda svc:svc.shopping())
    @r.message(Command('done'))
    async def done(m:Message):
        if args(m).isdigit(): await execute(m,lambda svc:svc.done(int(args(m))))
        elif args(m): await talk(m,'Отметить выполненным поручение: '+args(m))
        else: await execute(m,lambda svc:svc.tasks())
    @r.message(Command('confirm'))
    async def confirm(m:Message):
        ident,_,comment=args(m).partition(' ')
        await execute(m,lambda svc:svc.confirm(int(ident),comment))
    @r.message(Command('approve','reject'))
    async def approve(m:Message): await execute(m,lambda svc:svc.approve(int(args(m)),(m.text or '').split()[0].split('@')[0]=='/approve'))
    @r.message(Command('reports'))
    async def reports(m:Message): await execute(m,lambda svc:svc.reports(args(m) or None))
    @r.message(Command('schedule'))
    async def schedule(m:Message):
        async def get(svc):
            events=await svc.events(svc.today.isoformat(),7)
            for i in range(7): events.extend(await agent.registry.diary.schedule(svc.today+timedelta(days=i)))
            return sorted(events,key=lambda e:e['time'][:16])
        await execute(m,get)
    @r.message(Command('weather'))
    async def weather_cmd(m:Message): await execute(m,lambda svc:weather(svc.f.city,svc.today.isoformat()))
    @r.message(Command('today'))
    async def today(m:Message):
        async def get(svc):
            events=await svc.events(svc.today.isoformat())
            events.extend(await agent.registry.diary.schedule(svc.today)); events.sort(key=lambda e:e['time'][:16])
            try: forecast=display(await weather(svc.f.city,svc.today.isoformat()))
            except Exception: forecast='Погода временно недоступна.'
            return 'Расписание:\n'+display(events)+'\nПогода:\n'+forecast
        await execute(m,get)
    @r.message(Command('voice'))
    async def voice_setting(m:Message):
        async def toggle(svc): svc.u.voice_reply=not svc.u.voice_reply; return 'Озвучивание '+('включено' if svc.u.voice_reply else 'выключено')
        await execute(m,toggle)
    @r.message(Command('forget'))
    async def forget(m:Message):
        await redis.delete(f'chat:{m.from_user.id}'); await m.answer('Контекст диалога очищен. Семейные данные и отчеты сохранены.')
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
    async def talk(m,text):
        if not text.strip(): await m.answer('Не удалось распознать запрос.'); return
        if len(text)>4000: await m.answer('Запрос слишком длинный (максимум 4000 символов).'); return
        key=f'chat:{m.from_user.id}'
        try:
            async with sessions() as s: u,f=await account(m,s)
            # Prevent overlapping tool loops by the same Telegram user, even across callbacks.
            async with redis.lock(f'lock:{m.from_user.id}',timeout=300,blocking_timeout=1):
                history=json.loads(await redis.get(key) or '[]')
                result=await asyncio.wait_for(agent.run(u,f,text,history),240)
                history=(history+[{'role':'user','content':text},{'role':'assistant','content':result}])[-8:]
                await redis.set(key,json.dumps(history,ensure_ascii=False),ex=86400)
            await answer(m,result)
            if u.voice_reply:
                try: await m.answer_audio(BufferedInputFile(await llm.speech(result),filename='zaychik.wav'))
                except Exception: await m.answer('Озвучивание временно недоступно.')
        except DomainError as e: await m.answer(str(e))
        except Exception: await m.answer('Не удалось завершить запрос. Если он изменял данные, проверьте их перед повтором. /help')
    @r.message(Command('homework'))
    async def homework(m:Message):
        if args(m): await talk(m,'Помоги разобраться в теме: '+args(m))
        else: await m.answer('Напиши тему, например: /homework обыкновенные дроби')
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
