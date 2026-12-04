"""Process-local metrics and allowlisted technical events. No payloads or user IDs."""
import asyncio
import json
import logging
import time
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from uuid import uuid4
from prometheus_client import Counter, Gauge, Histogram

REQUEST_ID = ContextVar('technical_request_id', default=None)
REQUESTS = Counter('zaychik_requests_total', 'Incoming Telegram updates', ['kind'])
LLM_REQUESTS = Counter('zaychik_llm_requests_total', 'HTTP model attempts including retries', ['model', 'endpoint', 'status'])
LLM_TOKENS = Counter('zaychik_llm_tokens_total', 'Reported total tokens only', ['model'])
LLM_UNKNOWN = Counter('zaychik_llm_unknown_usage_total', 'Attempts without reported token usage', ['model'])
LLM_DURATION = Histogram('zaychik_llm_request_duration_seconds', 'Model HTTP attempt duration including slot wait', ['model', 'endpoint'], buckets=(.1,.5,1,2,5,10,30,60,120,300))
AGENT_DURATION = Histogram('zaychik_agent_duration_seconds', 'Agent request duration', buckets=(.1,.5,1,2,5,10,30,60,120,300,600))
TOOLS = Counter('zaychik_tool_calls_total', 'Registry calls and rejected preflight checks', ['tool','status'])
TOOL_DURATION = Histogram('zaychik_tool_duration_seconds', 'Registry execution duration', ['tool'], buckets=(.01,.1,.5,1,2,5,10,30,60,120,300))
ERRORS = Counter('zaychik_errors_total', 'Technical or domain failures by component', ['component'])
NOTIFICATIONS = Counter('zaychik_notifications_total', 'Delivery attempts and terminal transitions', ['status'])
SCENARIOS = Counter('zaychik_scenarios_total', 'Agent request outcomes', ['status'])
QUOTA_TOKENS = Gauge('zaychik_quota_remaining_tokens', 'Last known locally adjusted quota, NaN if unknown')
QUOTA_REQUESTS = Gauge('zaychik_quota_remaining_requests', 'Last known locally adjusted quota, NaN if unknown')
QUOTA_FRESH = Gauge('zaychik_quota_fresh', 'Whether quota is currently considered fresh')
QUOTA_AGE = Gauge('zaychik_quota_observed_timestamp_seconds', 'Unix timestamp of last successful quota fetch')
QUOTA_TOKENS.set(float('nan')); QUOTA_REQUESTS.set(float('nan')); QUOTA_AGE.set(float('nan'))

log = logging.getLogger('app.observability')
_EVENTS = frozenset('history.failed agent.started agent.clarification_required agent.confirmation_required agent.completed agent.failed llm.request llm.response llm.failed tool.selected tool.validated tool.executed tool.failed notification.sent notification.failed notification.cancelled scheduler.started scheduler.completed scheduler.failed service.started service.stopping service.stopped service.failed quota.unavailable quota.invalid_response quota.low llm.retry'.split())
_FIELDS = frozenset('request_id model endpoint status duration_ms tokens_used attempt tool component job'.split())


def event(name, **fields):
    if name not in _EVENTS:
        raise ValueError('Unknown technical event')
    data = {k:v for k,v in fields.items() if k in _FIELDS and v is not None}
    if REQUEST_ID.get(): data['request_id'] = REQUEST_ID.get()
    log.log(logging.WARNING if name.endswith('.failed') else logging.INFO, name, extra={'technical': data})


class JsonFormatter(logging.Formatter):
    def format(self, record):
        # Never serialize arbitrary messages, args, exceptions, or third-party extras.
        name = record.msg if record.name == log.name and record.msg in _EVENTS else 'component.log'
        data = {'timestamp': datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
                'level': record.levelname, 'event': name, 'logger': record.name}
        if name != 'component.log':
            data.update({k:v for k,v in getattr(record,'technical',{}).items() if k in _FIELDS})
        return json.dumps(data, ensure_ascii=False)


def configure_logging():
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(logging.WARNING)
    log.setLevel(logging.INFO)
    for name in ('uvicorn','uvicorn.error','uvicorn.access'):
        logger = logging.getLogger(name)
        logger.handlers.clear(); logger.propagate = True


@contextmanager
def request_scope():
    token = REQUEST_ID.set(REQUEST_ID.get() or uuid4().hex)
    try: yield
    finally: REQUEST_ID.reset(token)


def quota_snapshot(values, fresh, *, observed=False):
    QUOTA_FRESH.set(int(fresh))
    QUOTA_TOKENS.set(values['remainingTokens'] if values else float('nan'))
    QUOTA_REQUESTS.set(values['remaining'] if values else float('nan'))
    if observed: QUOTA_AGE.set(time.time())


class Drain:
    """Stop accepting work, then allow in-flight async operations to settle."""
    def __init__(self):
        self.accepting = True
        self.tasks = set()

    async def run(self, fn, *args, **kwargs):
        if not self.accepting: return
        task = asyncio.current_task()
        self.tasks.add(task)
        try: return await fn(*args, **kwargs)
        finally: self.tasks.discard(task)

    async def close(self, timeout):
        self.accepting = False
        if not self.tasks: return True
        _, pending = await asyncio.wait(set(self.tasks), timeout=timeout)
        for task in pending: task.cancel()
        if pending:
            _, remaining = await asyncio.wait(pending, timeout=5)
            if remaining: event('service.failed', component='shutdown', status='cancel_timeout')
        return not pending
