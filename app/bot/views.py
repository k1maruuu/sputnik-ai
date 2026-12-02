from datetime import date, datetime

from aiogram.types import KeyboardButton, ReplyKeyboardMarkup
from aiogram.utils.formatting import Bold, Code, Italic, Text


TODAY = '📅 Сегодня'
TASKS = '📋 Поручения'
SHOPPING = '🛒 Покупки'
HOMEWORK = '📚 Учёба'
SCHEDULE = '🗓 Неделя'
WEATHER = '🌤 Погода'
REPORTS = '📊 Отчёты'
HELP = '❔ Помощь'
REGISTER = 'Создать семью'
HAVE_CODE = 'У меня есть код'

ROLE_NAMES = {'parent': 'Родитель', 'child': 'Школьник'}
CALENDAR_NAMES = {'family': 'Семья', 'school': 'Школа'}
TASK_STATUSES = {
    'active': 'В работе', 'done': 'Выполнено',
    'confirmed': 'Подтверждено', 'skipped': 'Пропущено', 'missed':'Просрочено', 'cancelled':'Отменено',
}
MONTHS = ('января', 'февраля', 'марта', 'апреля', 'мая', 'июня',
          'июля', 'августа', 'сентября', 'октября', 'ноября', 'декабря')
WEEKDAYS = ('Понедельник', 'Вторник', 'Среда', 'Четверг', 'Пятница', 'Суббота', 'Воскресенье')


def _keyboard(*rows, placeholder):
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=label) for label in row] for row in rows],
        resize_keyboard=True,
        input_field_placeholder=placeholder,
    )


START_KEYBOARD = _keyboard((REGISTER, HAVE_CODE), placeholder='Выберите, как начать')


def main_keyboard(role):
    last_row = (REPORTS, HELP) if role == 'parent' else (HELP,)
    return _keyboard(
        (TODAY, TASKS), (SHOPPING, HOMEWORK), (SCHEDULE, WEATHER), last_row,
        placeholder='Напишите сообщение или выберите раздел',
    )


WELCOME = Text(
    Bold('🐰 Зайчик'), '\nСемейное расписание, поручения и помощь с уроками.',
    '\n\nСоздайте семью или войдите по приглашению. Не присылайте адреса и личные документы.',
)
JOIN_HELP = Text(
    Bold('🔑 Вход по приглашению'), '\n\nПопросите код у родителя, который уже создал семью.',
    '\n\n', Bold('Школьник'), '\n', Code('/join КОД 6'), '\nУкажите свой класс от 1 до 11.',
    '\n\n', Bold('Родитель'), '\n', Code('/join КОД'),
)
HELP_SCREEN = Text(
    Bold('❔ Как пользоваться Зайчиком'), '\nНапишите вопрос или отправьте голосовое сообщение.',
    '\n\n', Bold('Быстрый доступ'), '\n/today — сегодня · /schedule — неделя\n',
    '/tasks — поручения · /shopping — покупки\n/homework тема — помощь с уроками\n/study — учебные сессии\n/weather — прогноз',
    '\n\n', Bold('Семья и поручения'), '\n/register_parent — создать семью\n',
    '/join КОД КЛАСС — войти по приглашению\n/done ID — отметить выполнение',
    '\n\n', Bold('Родителю'), '\n/invite — пригласить школьника\n/invite_parent — пригласить родителя\n',
    '/invites — активные приглашения · /revoke_invite ID — отозвать\n/children — список школьников\n/reports — отчёты\n/confirm ID комментарий — подтвердить поручение\n',
    '/approve ID или /reject ID — ответить на запрос по календарю\nДля учебника отправьте PDF.',
    '\n\n', Bold('Незавершенные действия'), '\n/resume — продолжить · /pause — отложить\n/cancel — отменить · /new запрос — начать новый',
    '\n\n', Bold('Настройки'), '\n/voice — озвучивание\n/forget — очистить контекст диалога\n/delete_account — удалить аккаунт\n/delete_family — удалить семью (последний родитель)',
)
HOMEWORK_SCREEN = Text(
    Bold('📚 Помощь с уроками'), '\n\nНапиши тему, которую хочешь разобрать.',
    '\nНапример: «Объясни обыкновенные дроби».\n\n', Code('/homework обыкновенные дроби'), '\n/study — список занятий и продолжение.\n/study_ready ID — начать проверку; /study_cancel ID — отменить.',
)


def _day_label(day):
    return f'{WEEKDAYS[day.weekday()]}, {day.day} {MONTHS[day.month - 1]}'


def _events(events, *, by_date=False):
    if not events:
        return [Text('В расписании пока пусто.')]

    blocks = []
    last_day = None
    for event in events:
        time = datetime.fromisoformat(event['time'])
        date_heading = Text(Bold(_day_label(time.date())), '\n') if by_date and time.date() != last_day else ''
        last_day = time.date()
        details = [CALENDAR_NAMES.get(event['calendar'], event['calendar'])]
        if event.get('source'):
            details.append(event['source'])
        if event.get('child'): details.append(event['child'])
        if 'id' in event:
            details.append(f"№{event['id']}")
        if 'diary_id' in event:
            details.append(f"Дневник №{event['diary_id']}")
        end=datetime.fromisoformat(event['end_time']).strftime('%H:%M') if event.get('end_time') else None
        blocks.append(Text(date_heading, Bold(time.strftime('%H:%M')+('–'+end if end else '')), '  ', event['title'],
                           '\n', Italic(' · '.join(details))))
    return blocks


def weather_screen(forecast):
    if forecast is None:
        return [Text(Bold(WEATHER), '\nПрогноз временно недоступен.')]

    temperatures = [f'{value:+g}'.replace('-', '−') for value in (forecast['min_c'], forecast['max_c'])
                    if value is not None]
    temperature = '…'.join(temperatures) + ' °C' if temperatures else 'Температура недоступна'
    rain = forecast['precipitation_probability']
    return [Text(
        Bold(f"{WEATHER} · {forecast['city']}"), '\n', temperature,
        f' · Осадки {rain}%' if rain is not None else '', '\n',
        f"Ощущается от {forecast['feels_min_c']:+g} °C\n" if forecast.get('feels_min_c') is not None else '',
        f"Ветер до {forecast['wind_kmh']:g} км/ч\n" if forecast.get('wind_kmh') is not None else '',
        forecast['clothes'].capitalize(), '\n', Italic(forecast['source']),
    )]


def today_screen(summary):
    day, events, forecast = summary
    first_event, *other_events = _events(events)
    return [Text(Bold(TODAY), '\n', Italic(_day_label(day))),
            Text(Bold('Расписание'), '\n', first_event), *other_events, *weather_screen(forecast)]


def schedule_screen(events):
    return [Text(Bold('🗓 Расписание на неделю')), *_events(events, by_date=True)]


def tasks_screen(tasks):
    if not tasks:
        return [Text(Bold(TASKS), '\n\nНет активных поручений.')]

    blocks = [Text(Bold(TASKS))]
    for task in tasks:
        due = datetime.fromisoformat(task['due']).strftime('%d.%m в %H:%M')
        blocks.append(Text(Bold(task['description'] or 'Поручение'), '\n', Italic(f"№{task['id']} · До {due}")))
    return blocks


def shopping_screen(items):
    if not items:
        return [Text(Bold(SHOPPING), '\n\nСписок пуст. Напишите, что нужно купить.')]

    blocks = [Text(Bold(SHOPPING))]
    for purchased, label in ((False, 'Купить'), (True, 'Куплено')):
        group = [item for item in items if item['purchased'] == purchased]
        for index, item in enumerate(group):
            heading = Text(Bold(label), '\n') if index == 0 else ''
            blocks.append(Text(heading, '• ', item['title'], '  ', Italic(f"№{item['id']}")))
    return blocks


def children_screen(children):
    if not children:
        return [Text(Bold('👥 Школьники'), '\n\nПригласите школьника командой /invite.')]

    blocks = [Text(Bold('👥 Школьники'))]
    for child in children:
        grade = f" · {child['grade']} класс" if child['grade'] is not None else ''
        blocks.append(Text(Bold(child['label']), grade, '\n', Code(child['id'])))
    return blocks


def action_screen(result):
    labels = {
        'done': '✅ Поручение выполнено', 'confirmed': '✅ Поручение подтверждено',
        'approved': '✅ Запрос одобрен', 'rejected': 'Запрос отклонён',
        'expired': 'Срок согласования истёк', 'stale': 'Запрос устарел', 'pending': 'Ожидается согласование',
    }
    return [Text(Bold(labels.get(result['status'],result['status'])), '\n', Italic(f"№{result['id']}"))]


def reports_screen(report):
    blocks = [Text(Bold(REPORTS)), Text(Bold('Поручения'))]
    if not report['tasks']:
        blocks.append(Text('Пока нет поручений.'))
    for task in report['tasks']:
        day = date.fromisoformat(task['day']).strftime('%d.%m.%Y')
        status = TASK_STATUSES.get(task['status'], task['status'])
        blocks.append(Text(Bold(task['description'] or 'Поручение'), '\n', Italic(f"№{task['id']} · {day} · {status}"),
                           '\n' + task['comment'] if task['comment'] else ''))

    blocks.append(Text(Bold('Учебные сессии')))
    if not report['homework']:
        blocks.append(Text('Пока нет завершённых занятий.'))
    for session in report['homework']:
        day = datetime.fromisoformat(session['date']).strftime('%d.%m.%Y %H:%M')
        if not session.get('completion_time_known',True): day+=' (начало; время завершения неизвестно)'
        result = session['result']
        score = f" · Баллы {result['score']}/{result['max_score']}" if 'score' in result and 'max_score' in result else ''
        points = ', '.join(map(str, result.get('points', [])))
        blocks.append(Text(
            Bold(session['topic'] or 'Учебная сессия'), '\n', Italic(f"№{session['id']} · {day}{score}"),
            f'\nПредмет: {session.get("subject") or "не указан"}',
            f'\nИтог: {result["percent"]}%' if 'percent' in result else '',
            f'\nПо вопросам: {points}' if points else '', '\n' + result['feedback'] if result.get('feedback') else '',
            '\nРекомендации: '+result['recommendations'] if result.get('recommendations') else '',
        ))
        for i,(q,a) in enumerate(zip(session.get('questions',[]),session.get('answers',[]))):
            point=result.get('points',[])
            blocks.append(Text(Bold(f'{i+1}. '+q['question']), '\nОтвет: '+a, '\nБаллы: '+str(point[i] if i<len(point) else '—')+'/2'))
    return blocks
