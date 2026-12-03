"""Routing policy and factual presentation of committed results."""
import json
from app.agent.tools import TOOLS, READ_ONLY
from app.agent.router import elementary_weather

GROUP_GUIDANCE = {
    'family':'Работай с поручениями, покупками и отчетами через инструменты family.',
    'calendar':'Работай с дневником, календарями, погодой и напоминаниями через calendar.',
    'tutor':'Для обучения используй tutor; не решай домашнее задание за ученика.',
}

LABELS = {'create_task_after_school':'Поручение после уроков создано','set_morning_summary':'Утренняя сводка настроена','prepare_diary_lesson':'Учебная сессия создана','add_shopping_items':'Покупки добавлены','save_diary_lesson':'Урок сохранен','save_diary_homework':'Домашнее задание сохранено','delete_diary_entry':'Запись дневника удалена','get_pending_calendar_changes':'Ожидающие согласования','set_event_reminder':'Напоминание события изменено','edit_reminder':'Напоминание изменено','create_task':'Поручение создано', 'create_calendar_event':'Событие создано',
    'set_reminder':'Напоминание запланировано', 'set_recurring_reminder':'Регулярное напоминание создано',
    'add_to_shopping_list':'Покупка добавлена', 'mark_task_done':'Поручение отмечено',
    'comment_task':'Комментарий сохранен, уведомление в очереди','confirm_task':'Подтверждение поручения', 'change_calendar_event':'Изменение события',
    'approve_calendar_change':'Решение по согласованию', 'change_shopping_item':'Изменение покупки',
    'cancel_task_series':'Серия отменена', 'skip_occurrence':'Экземпляр пропущен',
    'change_recurrence':'Правило повторения изменено', 'cancel_recurring_reminder':'Напоминание отменено',
    'set_city':'Город обновлен', 'get_tasks':'Поручения', 'get_children':'Школьники',
    'get_shopping_list':'Покупки', 'get_calendar_events':'Календарь', 'get_diary_schedule':'Расписание',
    'get_homework':'Домашние задания', 'get_weather':'Погода', 'get_reports':'Отчеты',
    'get_recurring_reminders':'Напоминания', 'get_pending_questions':'Учебная сессия',
    'explain_homework_topic':'Учебная сессия создана', 'evaluate_control_answers':'Результат проверки'}


def choose_model(settings, route, text=''):
    if (route and route.groups==['calendar'] and route.complexity=='simple'
            and route.needs_tools and not route.scenario and elementary_weather(text)
            and settings.router_tools_verified):
        return settings.router_model
    return settings.agent_model


def can_parallel(names):
    return bool(names) and all(name in READ_ONLY for name in names)


def render(name, data):
    label=LABELS.get(name,name)
    if isinstance(data,dict) and (data.get('flow_status') or name=='dialog_action'):
        return data.get('message','Ожидается ответ пользователя.')
    if isinstance(data,dict) and 'error' in data: return f'Не выполнено или не подтверждено ({name}): {data["error"]}'
    if isinstance(data,dict) and 'pending_approval' in data:
        return f'Запрос на согласование №{data["pending_approval"]} создан. Само событие пока не изменено.'
    if name=='approve_calendar_change' and isinstance(data,dict):
        labels={'approved':'согласован','rejected':'отклонен','expired':'истек','stale':'устарел'}
        return f'Запрос №{data.get("id")}: {labels.get(data.get("status"),data.get("status"))}.'
    if name=='get_school_plan' and isinstance(data,dict):
        from app.domain.workflows import format_plan
        return format_plan(data)
    if name in ('explain_homework_topic','prepare_diary_lesson') and isinstance(data,dict):
        sources='\n'.join(f'{x["title"]}, стр. {x["page"]}' for x in data.get('sources',[]))
        return f'{data.get("explanation", "")}\n\nСессия №{data.get("session_id")}\nКогда будешь готов: /study_ready {data.get("session_id")}\nДругое объяснение: /study_explain {data.get("session_id")}'+ ('\nНайденные материалы учебников:\n'+sources if sources else '\nМатериалы учебника не найдены или недоступны; объяснение основано на общих знаниях модели.')
    if name=='get_parents' and isinstance(data,list):
        return 'Родители:\n'+'\n'.join('• '+x['label']+(f" — {x['name']}" if x.get('alias') else '') for x in data) if data else 'Нет связанных родителей.'
    if name=='set_parent_alias' and isinstance(data,dict):
        return f"Обращение сохранено: {data['label']}."
    if name=='get_children' and isinstance(data,list):
        return 'Школьники:\n'+'\n'.join('• '+x['label']+(f" — {x['grade']} класс" if x.get('grade') else '') for x in data) if data else 'Нет подключённых школьников.'
    if name=='get_tasks' and isinstance(data,list):
        if not data: return 'Нет активных поручений.'
        return 'Поручения:\n'+'\n'.join('• '+(x.get('description') or 'Поручение')+(f" — от: {x['author']}" if x.get('author') else '')+(f"; до {x['due']}" if x.get('due') else '') for x in data)
    if name=='get_shopping_list' and isinstance(data,list):
        if not data: return 'Список покупок пуст.'
        groups=[]
        for purchased,title in ((False,'Нужно купить'),(True,'Уже куплено')):
            items=[x['title']+(f" (добавил(а): {x['author']})" if x.get('author') else '') for x in data if x['purchased']==purchased]
            if items: groups.append(title+':\n'+'\n'.join('• '+x for x in items))
        return '\n\n'.join(groups)
    if name=='get_weather' and isinstance(data,dict):
        temp=' … '.join(f'{v:+g}' for v in (data.get('min_c'),data.get('max_c')) if v is not None)
        lines=[f'Погода в городе {data["city"]} на {data["date"]}: '+(temp+' °C' if temp else 'температура недоступна')]
        if data.get('precipitation_probability') is not None: lines.append(f'Вероятность осадков: {data["precipitation_probability"]}%.')
        if data.get('feels_min_c') is not None: lines.append(f'Ощущается от {data["feels_min_c"]:+g} °C.')
        if data.get('wind_kmh') is not None: lines.append(f'Ветер до {data["wind_kmh"]:g} км/ч.')
        lines.append(data['clothes']); return '\n'.join(lines)
    if name in ('add_shopping_items','add_to_shopping_list') and isinstance(data,dict):
        items=data.get('items') or [data]
        return '🛒 Добавлено:\n'+'\n'.join(f"• {x['title']}" for x in items)
    if name=='change_shopping_item' and isinstance(data,dict) and data.get('title'):
        return ('Куплено: ' if data['action']=='buy' else 'Удалено: ')+data['title']
    if name=='get_reports' and isinstance(data,dict):
        from app.bot.views import reports_screen
        return '\n\n'.join(block.render()[0] for block in reports_screen(data))
    if name=='get_pending_questions' and isinstance(data,dict):
        rows=data.get('sessions',[])
        return 'Учебные сессии:\n'+'\n'.join(f"№{x['session_id']} · {x['topic']} · {x['answered']}/{x['total']} · /study_resume {x['session_id']}" for x in rows) if rows else 'Нет незавершённых занятий. /homework тема'
    if name=='evaluate_control_answers' and isinstance(data,dict):
        return f'Результат: {data.get("score")}/{data.get("max_score")}\n{data.get("feedback", "")}'
    if isinstance(data,dict):
        fields={'description':'описание','title':'название','time':'время','scheduled':'время','id':'ID','task_id':'ID поручения','status':'статус','action':'действие','city':'город','recurrence':'повторение','active':'активно','effective_from':'с даты'}
        return label+': '+', '.join(f'{fields.get(k,k)}: {v}' for k,v in data.items())
    if isinstance(data,list):
        if not data: return label+': нет записей.'
        return label+':\n'+'\n'.join('• '+', '.join(str(v) for v in x.values()) if isinstance(x,dict) else '• '+str(x) for x in data)
    return label+': '+json.dumps(data,ensure_ascii=False,default=str)


def receipt_answer(results, reason=''):
    if any(n=='set_parent_alias' and isinstance(d,dict) and 'label' in d for n,d in results):
        results=[(n,d) for n,d in results if n!='get_parents']
    lines=[render(name,data) for name,data in results]
    if reason: lines.append(reason)
    return '\n\n'.join(lines) or 'Не удалось завершить запрос. Уточните его или повторите позже.'
