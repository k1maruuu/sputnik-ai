"""Closed phrases for Telegram actions that do not need a model."""

import re


def normalized(text):
    return ' '.join(text.casefold().replace('ё','е').strip().rstrip('!.?').split())


def navigation(phrase):
    return re.sub(r'^(?:покажи(?:те)?|открой(?:те)?)\s+(?:мне\s+)?', '', phrase)


def confirmed(text):
    return normalized(text) in {'да', 'подтверждаю', 'да, удалить', 'да, удали'}


STUDY_ACTION = re.compile(
    r'(?P<action>начать проверку|начни проверку|я готова?|объясни по-другому|объясни иначе|'
    r'продолжи(?:ть)? занятие|отмени(?:ть)? занятие)(?:\s+(?:№\s*)?(?P<target>.+))?'
)


def study_action(phrase):
    match=STUDY_ACTION.fullmatch(phrase)
    if not match:
        return None
    action=match['action']
    if action.startswith(('нач','я готов')):
        verb='ready'
    elif action.startswith('объясни'):
        verb='reexplain'
    elif action.startswith('отмен'):
        verb='cancel'
    else:
        verb='resume'
    return verb, match['target']


def is_greeting(text):
    phrase=' '.join(text.casefold().rstrip(' \t\n!.?👋🙂😊').split())
    return phrase in ('прив','привет','приветик','приветствую','хай','здравствуй','здравствуйте',
                      'доброе утро','добрый день','добрый вечер')
