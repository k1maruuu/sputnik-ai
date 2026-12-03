from datetime import date, datetime
import re

from aiogram.types import KeyboardButton, ReplyKeyboardMarkup
from aiogram.utils.formatting import Bold, Code, Italic, Text


TODAY = '📅 Сегодня'
TASKS = '📋 Поручения'
SHOPPING = '🛒 Покупки'
HOMEWORK = '📚 Учёба'
SCHEDULE = '🗓 Расписание'
WEATHER = '🌤 Погода'
REPORTS = '📊 Отчёты'
HELP = '❔ Помощь'
CHILDREN = '👥 Школьники'
PARENTS = '👨‍👩‍👧 Моя семья'
BOOKS = '📚 Учебники'
REMINDERS = '⏰ Напоминания'
SETTINGS = '⚙️ Настройки'
BACK = '↩ Главное меню'
REGISTER = 'Я родитель · создать семью'
HAVE_CODE = 'У меня есть приглашение'
INVITE = 'Пригласить школьника'

ROLE_NAMES = {'parent': 'Родитель', 'child': 'Школьник'}
CALENDAR_NAMES = {'family': 'Семья', 'school': 'Школа'}
TASK_STATUSES = {
    'active': 'В работе', 'done': 'Выполнено',
    'confirmed': 'Подтверждено', 'skipped': 'Пропущено', 'missed':'Просрочено', 'cancelled':'Отменено', 'commented':'Комментарий отправлен в очередь',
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
    rows=[(TODAY,SCHEDULE),(TASKS,SHOPPING)]
    rows.extend([(CHILDREN,REPORTS),(INVITE,),(REMINDERS,BOOKS)] if role=='parent' else [(HOMEWORK,REMINDERS),(PARENTS,)])
    rows.extend([(WEATHER,SETTINGS),(HELP,)])
    return _keyboard(*rows,
        placeholder='Напишите сообщение или выберите раздел',
    )


WELCOME = Text(
    Bold('🛰️ Спутник на связи'), '\nЯ сопровождаю вашу семью в повседневных делах: напомню о важном, покажу уроки и помогу разобраться в новой теме.',
    '\n\nДавайте познакомимся. Напишите «Я родитель» или «Меня пригласили».',
)
JOIN_HELP = Text(
    Bold('🔑 Вход по приглашению'), '\n\nПопросите код у родителя, который уже создал семью.',
    '\nОткройте ссылку из приглашения или пришлите код сюда отдельным сообщением. Я помогу заполнить профиль.',
)


def help_screen(role, *, detailed=False):
    examples = ('«Поручи Саше собрать портфель сегодня к 19:00»\n«Покажи отчёт за неделю»\n«Пригласи родителя»'
                if role=='parent' else '«Какие уроки завтра?»\n«Объясни, что такое дробь»\n«Я собрал портфель»')
    screen = Text(Bold('🛰️ Как пользоваться Спутником'), '\nНапишите обычным сообщением или пришлите голосовое.',
                  '\n\n', Bold('Попробуйте написать'), '\n', examples,
                  '\n\n«Добавь яблоки в покупки»\n«Напомни мне завтра в 8:00 взять форму»')
    if detailed:
        screen += Text('\n\n', Bold('Семейные дела'), '\n«Семейный календарь на завтра»\n«Покажи согласования»\n«Покажи учебники»',
                       '\n\n', Bold('Вернуться к делу'), '\n«Продолжить»\n«Покажи мои планы»\n«Мои занятия»',
                       '\n\n', Bold('Настройки'), '\n«Мой профиль»\n«Покажи уведомления»\n«Включи озвучивание»\n«Очисти историю чата»')
    return screen


def agent_screen(text):
    """Create Telegram entities while leaving quoted user text and markup literal."""
    blocks = []
    for paragraph in text.split('\n\n'):
        lines=paragraph.split('\n')
        heading=lines[0]
        if len(heading)<=76 and len(lines)>1 and (heading.endswith(':') or heading.startswith(('🛰️','📋','📅','🛒','🌤','✅','📚','⏰'))):
            blocks.append(Text(Bold(heading), '\n', '\n'.join(lines[1:])))
        else:
            parts=re.split(r'(\*\*[^*\n]{1,120}\*\*)', paragraph)
            blocks.append(Text(*(Bold(part[2:-2]) if index%2 else part for index,part in enumerate(parts))))
    return blocks
HOMEWORK_SCREEN = Text(
    Bold('📚 Помощь с уроками'), '\n\nНапиши тему, которую хочешь разобрать.',
    '\nНапример: «Объясни обыкновенные дроби».',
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
        if event.get('author'): details.append('Создал(а): '+event['author'])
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


def family_calendar_screen(events):
    return [Text(Bold('🗓 Семейный календарь')), *_events(events, by_date=True)]


def tasks_screen(tasks):
    if not tasks:
        return [Text(Bold(TASKS), '\n\nНет активных поручений.')]

    blocks = [Text(Bold(TASKS))]
    for task in tasks:
        due = datetime.fromisoformat(task['due']).strftime('%d.%m в %H:%M')
        blocks.append(Text(Bold(task['description'] or 'Поручение'), '\nОт: '+task['author'] if task.get('author') else '', '\n', Italic(f"№{task['id']} · До {due} · {('На проверке' if task.get('status')=='done' else 'На доработке' if task.get('attempt') else 'В работе')}")))
    return blocks


def shopping_screen(items):
    if not items:
        return [Text(Bold(SHOPPING), '\n\nСписок пуст. Напишите, что нужно купить.')]

    blocks = [Text(Bold(SHOPPING))]
    for purchased, label in ((False, 'Купить'), (True, 'Куплено')):
        group = [item for item in items if item['purchased'] == purchased]
        for index, item in enumerate(group):
            heading = Text(Bold(label), '\n') if index == 0 else ''
            blocks.append(Text(heading, '• ', item['title'], ' · '+item['author'] if item.get('author') else '', '  ', Italic(f"№{item['id']}")))
    return blocks


def children_screen(children):
    if not children:
        return [Text(Bold('👥 Школьники'), '\n\nПока никто не подключился. Нажмите «Пригласить школьника» и перешлите ему ссылку.')]

    blocks = [Text(Bold('👥 Школьники'))]
    for child in children:
        grade = f" · {child['grade']} класс" if child['grade'] is not None else ''
        blocks.append(Text(Bold(child['label']), grade))
    return blocks


def parents_screen(rows):
    if not rows: return [Text(Bold(PARENTS), '\nНет связанных родителей.')]
    return [Text(Bold(PARENTS)), *[Text(Bold(x['label']), ' · '+x['name'] if x.get('alias') else '') for x in rows],
            Text('Если хочешь изменить обращение, напиши, кого и как теперь называть.')]


def action_screen(result):
    labels = {
        'active': 'Поручение возвращено на доработку', 'done': '✅ Поручение выполнено', 'confirmed': '✅ Поручение подтверждено',
        'approved': '✅ Запрос одобрен', 'rejected': 'Запрос отклонён',
        'commented': 'Комментарий сохранен, уведомление в очереди', 'expired': 'Срок согласования истёк', 'stale': 'Запрос устарел', 'pending': 'Ожидается согласование',
    }
    return [Text(Bold(labels.get(result['status'],result['status'])), '\n', Italic(f"№{result['id']}"))]


def reports_screen(report):
    blocks = [Text(Bold(REPORTS))]
    if report.get('period'):
        period=report['period']; blocks.append(Text(f'{period["start"]} — {period["end"]}'))
    blocks.append(Text(Bold('Поручения')))
    if not report['tasks']:
        blocks.append(Text('Пока нет поручений.'))
    for task in report['tasks']:
        day = date.fromisoformat(task['day']).strftime('%d.%m.%Y')
        status = 'На доработке' if task['status']=='active' and task.get('attempt') else TASK_STATUSES.get(task['status'], task['status'])
        blocks.append(Text(Bold(task['description'] or 'Поручение'), '\nОт: '+task['author'] if task.get('author') else '', '\n', Italic(f"№{task['id']} · {day} · {status}"),
                           '\nВыполнено: '+task['completed_at'] if task.get('completed_at') else '',
                           '\nПодтверждено: '+task['confirmed_at'] if task.get('confirmed_at') else '',
                           '\nКомментарий при подтверждении: '+task['comment'] if task['comment'] else ''))
        for c in task.get('comments',[]):
            blocks.append(Text('Комментарий · '+c.get('author','Родитель')+' · '+c['date']+'\n'+c['text']))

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
    if 'notifications' in report:
        blocks.extend(notifications_screen(report['notifications'], history=True))
    if 'statistics' in report:
        stats=report['statistics']; percent=stats['completion_percent']
        blocks.append(Text(Bold('Регулярные поручения'),
                           f"\nВыполнено: {stats['completed']}\nПросрочено: {stats['overdue']}\nНе выполнено в срок: {stats['missed']}\nПропущено по решению родителя: {stats['skipped']}\nОжидает срока: {stats['active']}",
                           '\nПроцент выполнения: '+(str(percent)+'%' if percent is not None else 'нет данных'),
                           '\nОтмененные, явно пропущенные и еще не наступившие сроки не входят в расчет.'))
    return blocks


def notifications_screen(rows,history=False):
    blocks=[Text(Bold('История уведомлений' if history else 'Мои уведомления (до 30 на странице)'))]
    labels={'pending':'Ожидает отправки','sent':'Отправлено','failed':'Не доставлено','cancelled':'Отменено'}
    if not history: blocks.append(Text('Можно написать «Покажи недоставленные уведомления» или указать страницу.'))
    if not rows: blocks.append(Text('Нет уведомлений.'))
    kinds={'task_reminder':'Напоминание о поручении','task_done':'Разовое поручение выполнено',
           'recurring_done':'Регулярное поручение выполнено','task_confirmed':'Подтверждение поручения',
           'task_comment':'Комментарий родителя','shopping_done':'Покупка выполнена','homework_report':'Учебный отчет',
           'calendar_request':'Запрос согласования','calendar_result':'Результат согласования',
           'calendar_reminder':'Календарное напоминание','personal_reminder':'Личное напоминание'}
    for n in rows:
        blocks.append(Text(Bold(f"№{n['id']} · {labels.get(n['status'],n['status'])}"),
                           '\n'+kinds.get(n.get('kind'),'Другое'),
                           '\n'+re.sub(r'\n/approve \d+ или /reject \d+$','',n['text']), f"\nПопыток: {n['attempts']}",
                           '\nСоздано: '+n['created_at'] if n.get('created_at') else '',
                           '\nОтправлено: '+n['sent_at'] if n.get('sent_at') else '',
                           '\nПоследняя попытка: '+n['last_attempt_at'] if n.get('last_attempt_at') else '',
                           '\nЗавершено: '+n['terminal_at'] if n.get('terminal_at') and not n.get('sent_at') else '',
                           '\nНапишите «Повтори доставку №'+str(n['id'])+'».' if n['status']=='failed' and not history else ''))
    return blocks
