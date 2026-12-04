"""Short-lived, actor-bound Telegram questions. Only domain services write profiles."""
import hashlib
import json
import re

from aiogram.utils.formatting import Bold, Text

from app.bot import views
from app.domain.models import User, Family
from app.domain.services import Accounts, Services, DomainError, child_name
from app.security import allow


NAME = 'Как к вам обращаться? Можно написать «Меня зовут Саша» или выбрать псевдоним.'
NOTE = 'Что записать о вас? Подойдёт одна короткая заметка, например «люблю рисовать».'
RENAME_REQUEST = re.compile(
    r'(?:пожалуйста,?\s+)?(?:измени(?:ть)?|поменяй|поменять|смени(?:ть)?|замени(?:ть)?)\s+'
    r'(?:(?:мо[её]|сво[её])\s+)?имя(?:\s+на\s+(.+)|\s*[:—]\s*(.+))?', re.I)
NOTE_REQUEST = re.compile(
    r'(?:запиши(?:те)?|запомни(?:те)?|сохрани(?:те)?),?\s+'
    r'(?:(?:что-нибудь|что-то|заметку|обо мне|о себе|в (?:мой )?профиль)\s*)+[:—,]?\s*(.*)', re.I)
CODE = 'Пришлите одноразовый код или откройте ссылку от родителя. Родитель найдёт её по кнопке «Пригласить школьника».'
GRADE = 'В каком ты классе? Например, «в 6 классе».'
TOKEN = r'[A-Za-z0-9_-]{24}'
INVITE_LINK = re.compile(r'https://t\.me/[A-Za-z0-9_]+\?start=join_(' + TOKEN + r')')
NAME_PREFIX = re.compile(
    r'(?:(?:привет|здравствуйте)[,!]?\s+)?(?:меня зовут|мо[её] имя|зови(?:те)? меня|'
    r'мож(?:ешь|ете) (?:называть|звать) меня|обращай(?:тесь|ся) ко мне как|(?P<intro>я|можно просто))\s*[,—:]?\s+', re.I)
GRADE_WORDS = (
    ('первый', 'первом'), ('второй', 'втором'), ('третий', 'третьем'), ('четвёртый', 'четвёртом'),
    ('пятый', 'пятом'), ('шестой', 'шестом'), ('седьмой', 'седьмом'), ('восьмой', 'восьмом'),
    ('девятый', 'девятом'), ('десятый', 'десятом'), ('одиннадцатый', 'одиннадцатом'),
)
GRADE_BY_WORD = {form.replace('ё','е'): number for number, forms in enumerate(GRADE_WORDS, 1) for form in forms}


def given_name(text):
    request = RENAME_REQUEST.fullmatch(text.strip())
    if request:
        text = request[1] or request[2] or ''
    value = NAME_PREFIX.sub('', text.strip(), count=1).strip().rstrip('.!').strip(' «»"')
    # Accept a name or short nickname. Ask again for unrelated sentences.
    parts = value.split()
    if (not parts or len(parts) > 3 or
            (len(parts) > 1 and not all(part[:1].isupper() for part in parts)) or
            value.casefold() in {'да', 'нет', 'привет', 'помощь', 'почему', 'зачем', 'пока', 'спасибо',
                                 'расписание', 'поручения', 'настройки', 'покупки', 'отмена', 'назад'}):
        raise DomainError(NAME)
    name = child_name(value)
    return name.title() if name.islower() else name


def school_grade(text):
    value = text.strip().casefold().replace('ё','е')
    match = re.fullmatch(r'(?:я\s+)?(?:учусь\s+)?(?:(?:в|во)\s+)?'
                         r'(?:(1[01]|[1-9])(?:[- ]?(?:й|м|ом|ый|[абвг]))?|([а-я]+))'
                         r'(?:\s*класс(?:е)?)?[.!]?', value)
    if not match:
        return None
    return int(match[1]) if match[1] else GRADE_BY_WORD.get(match[2])


def prompt_key(m):
    return f'ui:prompt:{m.from_user.id}'


async def invitation_screen(m, token, role):
    recipient = 'школьнику' if role == 'child' else 'второму родителю'
    try:
        username = (await m.bot.me()).username
    except Exception:
        username = None
    if username:
        body = (f'Перешлите это сообщение {recipient}. Откройте ссылку со своего аккаунта '
                f'и нажмите «Запустить». Я помогу войти в семью.\n\nhttps://t.me/{username}?start=join_{token}')
    else:
        body = f'Перешлите это сообщение {recipient}. Откройте чат со Спутником, нажмите «У меня есть приглашение» и отправьте код отдельным сообщением.\n\n{token}'
    await m.answer(body + '\n\nПриглашение действует 30 минут и подходит для одного человека.', disable_web_page_preview=True)


class Onboarding:
    def __init__(self, sessions, redis, settings):
        self.sessions, self.redis, self.settings = sessions, redis, settings

    async def ask(self, m, step, prompt, **fields):
        await self.redis.set(prompt_key(m), json.dumps({'step': step, **fields}, ensure_ascii=False), ex=900)
        await m.answer(prompt + '\n\nЧтобы выйти, напишите «отмена».')

    async def finished(self, m, name, role, created=False):
        if self.redis is not None:
            await self.redis.delete(prompt_key(m))
        await views.sync_commands(m, role, getattr(self.settings, 'demo_mode', False))
        title = 'Семья создана' if created else 'Вы в семье'
        hint = ('Нажмите «Пригласить школьника», чтобы подключить ребёнка. '
                'А пока можно написать «Добавь хлеб в покупки».'
                if role == 'parent' else 'Попробуй спросить «Какие у меня уроки завтра?» или нажми «Расписание».')
        await m.answer(**Text(Bold(title), f'\nПриятно познакомиться, {name}! Роль — {views.ROLE_NAMES[role]}.\n\n{hint}').as_kwargs(),
                       reply_markup=views.main_keyboard(role))

    async def invite(self, m, token):
        async with self.sessions() as s:
            if await s.get(User, m.from_user.id):
                await m.answer('Вы уже в семье. Откройте приглашение с аккаунта участника, которого приглашают.')
                return
        if not await allow(self.redis, 'join', m.from_user.id, self.settings.join_attempts_per_window, self.settings.join_window_seconds):
            await m.answer('Слишком много попыток. Попробуйте позже.')
            return
        try:
            if not re.fullmatch(TOKEN, token):
                raise DomainError('Не узнаю это приглашение. Откройте ссылку от родителя или пришлите код целиком.')
            digest = hashlib.sha256(token.encode()).hexdigest()
            async with self.sessions() as s:
                role = await Accounts(s, self.settings).invite_role(digest)
        except DomainError as exc:
            await self.ask(m, 'code', str(exc))
            return
        await self.ask(m, 'join_name', 'Приглашение принято. ' + NAME, digest=digest, role=role)

    async def consume(self, m, text, state):
        step = state['step']
        phrase = text.strip().casefold().rstrip('.!?')
        if phrase in ('отмена', 'назад', 'cancel'):
            await self.redis.delete(prompt_key(m))
            async with self.sessions() as s:
                u = await s.get(User, m.from_user.id)
            await m.answer('Хорошо, остановимся. Выберите, что сделать дальше.',
                           reply_markup=views.main_keyboard(u.role) if u else views.START_KEYBOARD)
            return
        if step == 'code':
            if phrase in ('нет кода', 'у меня нет кода', 'где взять код', 'помощь'):
                await m.answer(CODE)
                return
            link = INVITE_LINK.fullmatch(text.strip())
            await self.invite(m, link[1] if link else text.strip())
            return
        if step == 'profile_note':
            return await self.save_note(m, text)
        if phrase in ('помощь','зачем','почему','что делать','как пользоваться'):
            hint = ('Класс нужен, чтобы подбирать примеры для твоего уровня. '+GRADE
                    if step == 'join_grade' else 'Так я смогу обращаться по имени. Подойдёт вымышленное имя. '+NAME)
            await m.answer(hint)
            return
        uid = m.from_user.id
        try:
            if step == 'join_grade':
                grade = school_grade(text)
                if grade is None:
                    await m.answer('Подойдёт число от 1 до 11. ' + GRADE)
                    return
                name = state['name']
            else:
                grade, name = None, given_name(text)
            if step == 'join_name' and state['role'] == 'child':
                await self.ask(m, 'join_grade', f'Приятно познакомиться, {name}! {GRADE}', name=name, digest=state['digest'])
                return
            async with self.sessions.begin() as s:
                accounts = Accounts(s, self.settings)
                if step == 'parent_name':
                    await accounts.register_parent(uid, name, self.settings.default_city, self.settings.timezone)
                    role = 'parent'
                elif step == 'own_name':
                    u = await s.get(User, uid)
                    if not u:
                        raise DomainError('Для начала откройте /start.')
                    await Services(s, u, await s.get(Family, u.family_id)).rename_self(name)
                    role = u.role
                else:
                    role = await accounts.join_by_digest(uid, name, state['digest'], grade)
        except DomainError as exc:
            await m.answer(str(exc))
            return
        if step == 'own_name':
            await self.redis.delete(prompt_key(m), f'chat:{uid}')
            await m.answer(f'Запомнил, {name}! Так я буду к вам обращаться.', reply_markup=views.main_keyboard(role))
        else:
            await self.finished(m, name, role, created=step == 'parent_name')

    async def save_note(self, m, note):
        try:
            async with self.sessions.begin() as s:
                u = await s.get(User, m.from_user.id)
                if not u:
                    raise DomainError('Откройте /start, чтобы создать профиль.')
                await Services(s, u, await s.get(Family, u.family_id)).save_profile_note(note)
        except DomainError as exc:
            await m.answer(str(exc))
            return
        await self.redis.delete(prompt_key(m))
        message = ('Сохранил заметку. Её можно посмотреть фразой «Мой профиль».'
                   if note is not None else 'Заметка о себе удалена.')
        await m.answer(message, reply_markup=views.main_keyboard(u.role))
