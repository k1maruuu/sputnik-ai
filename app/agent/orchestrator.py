"""Routing policy and factual presentation of committed results."""
import json
from datetime import date, datetime
from app.agent.tools import TOOLS, READ_ONLY, PARALLEL_READS
from app.agent.router import elementary_weather

GROUP_GUIDANCE = {
    'family':'Работай с поручениями, покупками и отчетами через инструменты family.',
    'calendar':'Работай с дневником, календарями, погодой и напоминаниями через calendar.',
    'tutor':'Для обучения используй tutor; не решай домашнее задание за ученика.',
}
REPEATS = {'once':'разово','daily':'каждый день','weekly':'каждую неделю','weekdays':'по выбранным дням'}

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
    return bool(names) and all(name in PARALLEL_READS for name in names)


def render(name, data):
    if name in ('get_latest_task_reminder', 'retry_notification') and isinstance(data, dict):
        return data['message']
    if name == 'set_voice_reply':
        return 'Озвучивание включено.' if data['enabled'] else 'Озвучивание отключено.'
    if name == 'cancel_pending_action':
        return 'Действие отменено.' if data['cancelled_count'] else 'Нет ожидающих подтверждения действий.'
    if name in ('rename_self', 'rename_child'):
        return f"Имя сохранено: {data['name']}."
    if name == 'select_child':
        return 'Школьник выбран.' if data['selected_child'] else 'Выбор школьника сброшен.'
    if name == 'telegram_send_message' and isinstance(data, dict):
        return f"Сообщение для {data['recipient']} поставлено в очередь: «{data['message']}». Отправка пока не подтверждена."
    if name == 'telegram_message_status' and isinstance(data, dict):
        label = {'sent': 'отправлено (прочтение не подтверждено)', 'pending': 'ожидает отправки', 'failed': 'не доставлено', 'cancelled': 'отменено'}.get(data['status'], data['status'])
        return f"Сообщение для {data['recipient']}: {label}."
    if name == 'shopping_batch' and isinstance(data, dict):
        label = {'buy': 'Отмечено купленными', 'unbuy': 'Отмечено некупленными', 'delete': 'Удалено'}[data['action']]
        return f"{label}: {data['affected_count']} позиций. В списке осталось {data['remaining_count']}."
    if name.startswith('study_') and isinstance(data, dict):
        if data.get('status') == 'QUESTIONING':
            return f"Учёба #{data['session_id']} · вопрос {data['number']}/{data['total']}\n{data['question']}"
        if data.get('status') == 'EVALUATING':
            return 'Ответы сохранены. Можно проверить результаты.'
        if data.get('status') == 'CANCELLED':
            return 'Учебная сессия отменена.'
        if data.get('explanation'):
            return data['explanation']
        if 'score' in data:
            return f"Результат: {data['score']}/{data['max_score']}.\n{data.get('feedback','')}"
    label=LABELS.get(name,name)
    if name == 'dialog_action' and isinstance(data,dict) and data.get('flow_id') and not data.get('message'):
        return 'Операция ожидает подтверждения.'
    if isinstance(data,dict) and (data.get('flow_status') or name=='dialog_action'):
        return data.get('message','Ожидается ответ пользователя.')
    if isinstance(data,dict) and 'error' in data: return 'Не выполнено или не подтверждено: '+data['error']
    if isinstance(data,dict) and 'pending_approval' in data:
        return f'Запрос на согласование №{data["pending_approval"]} создан. Само событие пока не изменено.'
    if name=='approve_calendar_change' and isinstance(data,dict):
        labels={'approved':'согласован','rejected':'отклонен','expired':'истек','stale':'устарел'}
        return f'Запрос №{data.get("id")}: {labels.get(data.get("status"),data.get("status"))}.'
    if name in ('reassign_calendar_event','reassign_diary_entry') and isinstance(data,dict) and data.get('to_child'):
        return f"✅ «{data['description']}» ({data['day']}) перенесено: {data['from_child']} → {data['to_child']}."
    if name=='reassign_task' and isinstance(data,dict) and data.get('to_child'):
        return f"✅ Поручение «{data['description']}» переназначено: {data['from_child']} → {data['to_child']}. Срок: с {data['effective_from']} до {data['clock']}. История сохранена у прежнего школьника."
    if name=='get_transferable_tasks' and isinstance(data,list):
        return 'Доступные поручения:\n'+'\n'.join(f"• {x['description']} — {x['child']} ({x['day']} {x['clock']})" for x in data) if data else 'Нет активных поручений.'
    if name in ('create_task','create_task_after_school') and isinstance(data,dict) and data.get('day') and data.get('clock'):
        assignee=f'{data["child"]} · ' if data.get('child') else ''
        lines=['✅ Поручение создано.',f'{assignee}«{data["description"]}»',
               f'Срок · {date.fromisoformat(data["day"]):%d.%m} до {data["clock"]}']
        if data.get('reminder_at'):
            scheduled=datetime.fromisoformat(data['reminder_at'])
            lines.append(f'Напоминание запланировано на {scheduled:%d.%m в %H:%M}.')
        elif 'reminder_at' not in data and data.get('reminder_minutes'):
            lines.append(f'Время напоминания задано за {data["reminder_minutes"]} мин. до срока.')
        elif data.get('reminder_minutes'):
            lines.append('Первое напоминание пока не запланировано.')
        if data.get('recurrence','once')!='once': lines.append('Поручение повторяется.')
        return '\n'.join(lines)
    if name=='create_task' and isinstance(data,dict) and data.get('description'):
        return f'✅ Поручение создано. «{data["description"]}»'
    if name=='set_reminder' and isinstance(data,dict) and data.get('scheduled'):
        return f'⏰ Напоминание запланировано\n{datetime.fromisoformat(data["scheduled"]):%d.%m в %H:%M}.'
    if name in ('set_recurring_reminder','edit_reminder','set_morning_summary') and isinstance(data,dict) and data.get('title'):
        schedule=REPEATS.get(data.get('recurrence'))
        if data.get('time'):
            schedule=f'{schedule or "ежедневно"} в {data["time"]}'
        return f'⏰ {label}\n«{data["title"]}»'+(f' · {schedule}' if schedule else '')
    if name=='create_calendar_event' and isinstance(data,dict) and data.get('time'):
        return f'📅 Событие добавлено\n«{data["title"]}» · {datetime.fromisoformat(data["time"]):%d.%m в %H:%M}'
    if name in ('mark_task_done','confirm_task','skip_occurrence','comment_task') and isinstance(data,dict):
        return {'mark_task_done':'✅ Отметил поручение выполненным.',
                'confirm_task':'✅ Подтвердил выполнение поручения.',
                'skip_occurrence':'Поручение пропущено на выбранный день.',
                'comment_task':'Комментарий сохранён. Уведомление в очереди.'}[name]
    if name=='set_city' and isinstance(data,dict) and data.get('city'):
        return f'🌤 Город семьи обновлён. Показываю прогноз для города «{data["city"]}».'
    if name in ('cancel_task_series','cancel_recurring_reminder','delete_diary_entry') and isinstance(data,dict):
        return label+'.'
    if name=='get_school_plan' and isinstance(data,dict):
        from app.domain.workflows import format_plan
        return format_plan(data)
    if name in ('explain_homework_topic','prepare_diary_lesson') and isinstance(data,dict):
        sources='\n'.join(f'{x["title"]}, стр. {x["page"]}' for x in data.get('sources',[]))
        parts=[data.get('explanation','')]
        parts.append('📖 Источники\n'+sources if sources else 'Материалы учебника не найдены. Объяснение основано на общих знаниях.')
        if data.get('session_id'):
            parts.append('Когда будешь готов, напиши «Начать проверку». Можно попросить «Объясни по-другому».'
                         f'\n[[study:ready:{data["session_id"]}]]')
        return '\n\n'.join(parts)
    if name=='create_invitation' and isinstance(data,dict) and data.get('delivery_ticket'):
        recipient='школьника' if data['role']=='child' else 'второго родителя'
        return f'Приглашение для {recipient} создано.\n[[invite:{data["delivery_ticket"]}]]'
    if name=='get_invitations' and isinstance(data,list):
        return 'Активные приглашения:\n'+'\n'.join(f'{i}. '+('Школьник' if x['role']=='child' else 'Родитель')+f' · до {x["expires_at"]}' for i,x in enumerate(data,1)) if data else 'Активных приглашений нет.'
    if name=='revoke_invitation' and isinstance(data,dict):
        return 'Приглашение отозвано.'
    if name=='get_parents' and isinstance(data,list):
        return 'Родители:\n'+'\n'.join('• '+x['label']+(f" — {x['name']}" if x.get('alias') else '') for x in data) if data else 'Нет связанных родителей.'
    if name=='get_family_members' and isinstance(data,dict):
        labels={'parent':'родитель','child':'школьник'}
        you=data['you']
        lines=[f'Вы — {you["label"]}, {labels[you["role"]]}'+(f', {you["grade"]} класс' if you.get('grade') else '')+'.']
        heading='Связанные родители' if data.get('scope')=='linked_parents' else 'Другие участники семьи в Спутнике'
        if members:=data['members']:
            lines.append(heading+':')
            lines.extend(f'• {x["label"]} — {labels[x["role"]]}'+(f', {x["grade"]} класс' if x.get('grade') else '') for x in members)
        else:
            lines.append('Подключённых родителей пока нет.' if data.get('scope')=='linked_parents' else 'Других доступных участников пока нет.')
        return '\n'.join(lines)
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
        return '📚 Мои занятия\n'+'\n'.join(
            f"• №{x['session_id']} · {x['topic']} · {x['answered']}/{x['total']} [[study:resume:{x['session_id']}]]"
            for x in rows
        )+'\n\nНапиши «Продолжи занятие» и название или номер.' if rows else 'Нет незавершённых занятий. Напиши, что хочешь разобрать.'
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
