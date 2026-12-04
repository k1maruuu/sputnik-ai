"""Compact callback tokens, bound to flow revision and Telegram actor on server."""
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from app.agent.state import CONFIRMATION_REQUIRED


def _button(text,data):
    if len(data.encode())>64: raise ValueError('Telegram callback exceeds 64 bytes')
    return InlineKeyboardButton(text=text[:64],callback_data=data)


def flow_keyboard(row):
    if not row: return None
    prefix=f'f:{row.id}:{row.revision}:'
    if row.status==CONFIRMATION_REQUIRED:
        buttons=[[_button('✓ Подтвердить',prefix+'confirm'),_button('✕ Отклонить',prefix+'reject')]]
    else:
        buttons=[[_button(c['label'],prefix+str(i))] for i,c in enumerate(row.payload.get('choices',[]))]
        buttons.append([_button('Отложить',prefix+'pause'),_button('Отменить',prefix+'cancel')])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def resume_keyboard(rows):
    buttons=[]
    for row in rows:
        payload=row.payload; args=payload.get('args',{})
        label=args.get('title') or args.get('description') or args.get('topic') or payload.get('source') or payload.get('message') or {
            'get_tasks':'Поручения','get_reports':'Отчеты','mark_task_done':'Отметить поручение',
            'create_task':'Создать поручение','create_calendar_event':'Создать событие','set_reminder':'Напоминание',
            'change_calendar_event':'Изменить событие','change_shopping_item':'Покупка',
        }.get(payload.get('tool'),'Незавершенное действие')
        buttons.append([_button(str(label),f'f:{row.id}:{row.revision}:resume')])
    return InlineKeyboardMarkup(inline_keyboard=buttons) if buttons else None


def approval_keyboard(change_id):
    return InlineKeyboardMarkup(inline_keyboard=[[
        _button('✓ Подтвердить',f'ec:{change_id}:yes'),_button('✕ Отклонить',f'ec:{change_id}:no')]])


def parse_flow_callback(data):
    import re
    match=re.fullmatch(r'f:([0-9a-f]{32}):(\d{1,10}):(confirm|reject|resume|pause|cancel|[0-4])',data or '')
    if not match: raise ValueError('bad callback')
    return match[1],int(match[2]),match[3]


def ui_keyboard(rows):
    return InlineKeyboardMarkup(inline_keyboard=[[_button(label,data) for label,data in row] for row in rows]) if rows else None


def study_keyboard(sid, status='EXPLAINING'):
    rows=[]
    if status=='EXPLAINING':
        rows.extend([[('Начать проверку',f'ui:ready:{sid}')],[('Объясни по-другому',f'ui:explain:{sid}')]])
    if status in ('EXPLAINING','QUESTIONING','EVALUATING','CREATED'):
        rows.extend([[('Продолжить позже','ui:study_later')],[('Отменить занятие',f'ui:study_cancel:{sid}')]])
    return ui_keyboard(rows)


def task_review_keyboard(oid, attempt):
    return ui_keyboard([[('Подтвердить',f'ui:confirm:{oid}:{attempt}'),('На доработку',f'ui:reject:{oid}:{attempt}')]])
