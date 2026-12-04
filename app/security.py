"""Security primitives shared by the Telegram boundary and external model client."""
import re
import json
import logging
from urllib.parse import urlsplit, unquote

# Best-effort DLP: preserve dates, times and opaque application IDs. Never log matches.
_PATTERNS = [
    r'\[\[invite:[0-9a-f]{32}\]\]',
    r'(?i)\b(?:rk_|sk-)[A-Za-z0-9_-]{12,}',
    r'\b\d{7,12}:[A-Za-z0-9_-]{25,}\b',
    r'(?i)/(?:join|demo|delete_confirm)\s+[^\s,;]+',
    r'(?i)\bBearer\s+[A-Za-z0-9_.-]{8,}',
    r'(?i)\b(?:BOT_TOKEN|TEAM_KEY|PASSWORD|API_KEY|DEMO_ACCESS_CODE|DATABASE_URL)\s*[:=]\s*[^\s,;]+',
    r'(?i)\b[\w.+-]+@[\w.-]+\.[a-zа-я]{2,}\b',
    r'(?<!\w)(?:\+\d{1,3}[ -]?)?\(?\d{3}\)?[ -]\d{3}[ -]\d{2}[ -]\d{2}(?!\w)',
    r'(?<![\w.])(?:\+7|8)\d{10}(?![\w.])',
    r'(?i)(?:\b(?:ул(?:ица)?\.?|проспект|переулок|адрес|улице)\s+[^\n,;]{1,70}(?:,\s*(?:дом|д\.)?\s*\d+[а-яa-z]?)?)',
    r'(?<![\w.])[-+]?\d{1,3}\.\d{3,}\s*[,;]\s*[-+]?\d{1,3}\.\d{3,}(?![\w.])',
    r'(?i)\b(?:https?://|postgresql(?:\+asyncpg)?://)[^\s"<>]+',
    r'(?<!\w)\d{4}\s+\d{6}(?!\w)',
]
_PATTERNS = [re.compile(p) for p in _PATTERNS]


def redact_text(value, secrets=()):
    for secret in secrets:
        if secret and len(secret) >= 6:
            value = value.replace(secret, '[скрыто]')
    for pattern in _PATTERNS:
        value = pattern.sub('[скрыто]', value)
    return value


def redact_data(value, secrets=()):
    if isinstance(value, str):
        # Tool content is frequently serialized JSON; preserve the protocol.
        if value.lstrip().startswith(('{', '[')):
            try:
                parsed = json.loads(value)
            except (ValueError, RecursionError):
                pass
            else:
                if isinstance(parsed, (dict, list)):
                    clean=redact_data(parsed, secrets)
                    return value if clean==parsed else json.dumps(clean, ensure_ascii=False,separators=(',',':'))
        return redact_text(value, secrets)
    if isinstance(value, list):
        return [redact_data(v, secrets) for v in value]
    if isinstance(value, dict):
        sensitive = {'telegram_id','user_id','recipient_id','password','token','delivery_ticket','api_key','address','latitude','longitude','coordinates','email','phone'}
        return {k: '[скрыто]' if k.lower() in sensitive else redact_data(v, secrets) for k,v in value.items()}
    return value


def model_secrets(settings):
    values=[getattr(settings,k).get_secret_value() for k in ('bot_token','team_key','demo_access_code','admin_password')]
    for key in ('database_url','redis_url'):
        password=urlsplit(getattr(settings,key)).password
        if password: values.append(unquote(password))
    return tuple(values)


def valid_city(city):
    return (isinstance(city,str) and 1 <= len(city.strip()) <= 100
            and any(c.isalpha() for c in city) and all(c.isalpha() or c in " -'’" for c in city.strip())
            and not re.search(r'(?i)\b(?:улица|ул|адрес|переулок|проспект|координаты|street|avenue|address)\b',city))


# Atomic fixed-window limiter: INCR and expiry cannot be separated by a crash.
_RATE_LUA = """
local n = redis.call('INCR', KEYS[1])
if n == 1 or redis.call('TTL', KEYS[1]) < 0 then redis.call('EXPIRE', KEYS[1], ARGV[1]) end
return n <= tonumber(ARGV[2]) and 1 or 0
"""

async def allow(redis, scope, uid, limit, seconds):
    return bool(await redis.eval(_RATE_LUA, 1, f'security:rate:{scope}:{uid}', seconds, limit))


class SafeLogFilter(logging.Filter):
    """Keep structured technical messages; never emit exception bodies/URLs from transports."""
    def __init__(self, settings):
        super().__init__(); self.secrets=model_secrets(settings)

    def filter(self, record):
        if not record.name.startswith('app.'):
            # Third-party errors may interpolate update payloads, user/chat IDs or credentials.
            record.msg='Внешний компонент: событие уровня '+record.levelname
        else:
            record.msg=redact_text(record.getMessage(),self.secrets)
        record.args=(); record.exc_info=None; record.exc_text=None; record.stack_info=None
        return True
