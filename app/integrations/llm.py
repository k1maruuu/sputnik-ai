"""Contest OpenAI-compatible transport. Never log response bodies or credentials."""
import asyncio
import io
import wave
import json
import logging
import time
from contextvars import ContextVar
from dataclasses import dataclass, field
import httpx
from pydantic import BaseModel, ValidationError, Field
from app.domain.services import DomainError
from app.agent.budget import quota_mode
from app.security import redact_data, redact_text, model_secrets

log = logging.getLogger(__name__)

class LLMError(DomainError):
    def __init__(self, message, *, fallback=False):
        super().__init__(message)
        self.fallback = fallback

class Function(BaseModel):
    name: str
    arguments: str

class Call(BaseModel):
    id: str = Field(min_length=1)
    type: str = 'function'
    function: Function

class Message(BaseModel):
    content: str | None = None
    tool_calls: list[Call] | None = None

@dataclass
class UsageTrace:
    models: list[str] = field(default_factory=list)
    requests: int = 0
    tokens: int = 0
    unknown_usage: int = 0
    modes: list[str] = field(default_factory=list)
    by_model: dict[str, dict[str, int]] = field(default_factory=dict)

trace_context: ContextVar[UsageTrace | None] = ContextVar('llm_trace', default=None)

class LLM:
    def __init__(self, settings, *, transport=None):
        self.settings = settings
        self.client = httpx.AsyncClient(base_url=settings.api_base_url.rstrip('/')+'/',
            headers={'Authorization': 'Bearer '+settings.team_key.get_secret_value()}, transport=transport)
        self.slots = asyncio.Semaphore(settings.llm_concurrency)
        self.quota_lock = asyncio.Lock()
        self.quota = None
        self.quota_at = float('-inf')
        self.quota_fresh = False

    async def usage(self, *, force=False):
        async with self.quota_lock:
            if not force and time.monotonic()-self.quota_at < self.settings.quota_cache_seconds:
                return self.quota
            try:
                data = await self._request('GET', 'usage', timeout=self.settings.llm_timeout, metered=False)
                if not isinstance(data, dict): raise ValueError()
                values = {k: data.get(k) for k in ('remainingTokens', 'remaining')}
                if not all(type(v) is int and v >= 0 for v in values.values()): raise ValueError()
                self.quota = values
                self.quota_fresh = True
            except LLMError as exc:
                if not exc.fallback: raise
                self.quota_fresh = False
                log.warning('quota.unavailable')
            except ValueError:
                self.quota_fresh = False
                log.warning('quota.invalid_response')
            self.quota_at = time.monotonic()
            return self.quota

    def _mode(self):
        mode = quota_mode(self.settings, self.quota)
        # Do not enable the reserve model on stale or unknown quota data.
        if not self.quota_fresh and mode in ('normal','economy'): return 'unknown'
        return mode

    async def budget_mode(self):
        await self.usage()
        return self._mode()

    async def _reserve(self, *, model=None, payload=None):
        await self.usage()
        async with self.quota_lock:
            if self.quota is not None:
                if min(self.quota.values()) <= 0:
                    raise LLMError('Конкурсная квота GigaChat исчерпана.')
                if self.quota['remainingTokens'] <= self.settings.quota_warn_tokens or self.quota['remaining'] <= self.settings.quota_warn_requests:
                    log.warning('quota.low tokens=%s requests=%s', self.quota['remainingTokens'], self.quota['remaining'])
            mode = self._mode()
            if model == self.settings.tutor_model and model not in (self.settings.agent_model, self.settings.router_model):
                if not self.settings.large_model_enabled or mode != 'normal':
                    raise LLMError('Резервная большая модель отключена политикой квоты.')
            trace = trace_context.get()
            if trace and trace.requests >= self.settings.agent_max_llm_requests:
                raise LLMError('Достигнут лимит запросов модели для одного действия.')
            if trace and (not trace.modes or trace.modes[-1] != mode): trace.modes.append(mode)
            if self.quota is not None:
                if payload is not None and type(payload.get('max_tokens')) is int:
                    payload['max_tokens'] = min(payload['max_tokens'], self.quota['remainingTokens'])
                self.quota['remaining'] -= 1

    async def _request(self, method, path, *, timeout, metered=True, binary=False, **kwargs):
        for attempt in range(self.settings.llm_retries+1):
            if metered: await self._reserve(model=(kwargs.get('json') or kwargs.get('data') or {}).get('model'), payload=kwargs.get('json'))
            trace = trace_context.get() if metered else None
            model_stats = None
            if trace:
                trace.requests += 1
                model = (kwargs.get('json') or kwargs.get('data') or {}).get('model')
                if model:
                    trace.models.append(model)
                    model_stats = trace.by_model.setdefault(model, {'requests':0,'tokens':0,'unknown_usage':0})
                    model_stats['requests'] += 1
            status = None
            delay = min(8, 2**attempt)
            try:
                async with self.slots:
                    async with asyncio.timeout(timeout):
                        r = await self.client.request(method, path, timeout=httpx.Timeout(timeout, connect=self.settings.llm_connect_timeout), **kwargs)
                status = r.status_code
                if status < 400:
                    try: data = r.content if binary else r.json()
                    except ValueError: raise LLMError('GigaChat вернул некорректный ответ.', fallback=True)
                    usage = data.get('usage') if isinstance(data, dict) else None
                    tokens = usage.get('total_tokens') if isinstance(usage, dict) else None
                    if metered:
                        if type(tokens) is int and tokens >= 0:
                            async with self.quota_lock:
                                if self.quota: self.quota['remainingTokens'] = max(0, self.quota['remainingTokens']-tokens)
                            if trace: trace.tokens += tokens
                            if model_stats is not None: model_stats['tokens'] += tokens
                        else:
                            self.quota_at = float('-inf')
                            if trace: trace.unknown_usage += 1
                            if model_stats is not None: model_stats['unknown_usage'] += 1
                    return data
                if status in (401, 403): raise LLMError('Нет доступа к конкурсному API GigaChat. Проверьте ключ и разрешения.')
                if status not in (408, 429, 500, 502, 503, 504):
                    raise LLMError('GigaChat отклонил запрос или модель недоступна.', fallback=True)
                retry_after = r.headers.get('Retry-After')
                if retry_after:
                    try:
                        wait = float(retry_after)
                        if wait > 30: raise LLMError('GigaChat временно ограничил запросы. Повторите позже.')
                        delay = max(delay, wait)
                    except ValueError: pass
            except (httpx.TransportError, TimeoutError): pass
            log.warning('llm.retry endpoint=%s status=%s attempt=%s', path, status, attempt+1)
            if trace: trace.unknown_usage += 1
            if model_stats is not None: model_stats['unknown_usage'] += 1
            # At low/unknown quota allow at most one retry, never use retries as a cascade.
            retries = min(self.settings.llm_retries,1) if metered and self._mode() in ('critical','unknown') else self.settings.llm_retries
            if attempt >= retries: break
            await asyncio.sleep(delay)
        raise LLMError('GigaChat временно недоступен или достигнут лимит запросов.', fallback=status != 429)

    async def chat(self, messages, model=None, tools=None, max_tokens=1500, timeout=None):
        model = model or self.settings.agent_model
        # Preserve full tool results; stop rather than silently dropping facts or IDs.
        if len(json.dumps([messages, tools], ensure_ascii=False)) > self.settings.agent_max_context_chars:
            raise LLMError('Контекст запроса слишком большой. Разделите его на несколько действий.')
        # Do not alter the developer-supplied system policy or tool protocol IDs.
        secrets=model_secrets(self.settings)
        sanitized=[]
        for message in messages:
            item=dict(message)
            if item.get('role')!='system' and item.get('content') is not None:
                item['content']=redact_data(item['content'],secrets)
            if item.get('tool_calls'):
                item['tool_calls']=[{**c,'function':{**c['function'],'arguments':redact_data(c['function']['arguments'],secrets)}} for c in item['tool_calls']]
            sanitized.append(item)
        kwargs = {'model':model, 'messages':sanitized, 'max_tokens':max_tokens}
        if tools: kwargs.update(tools=tools, tool_choice='auto')
        data = await self._request('POST','chat/completions',json=kwargs,
            timeout=timeout or (self.settings.tutor_timeout if model == self.settings.tutor_model else self.settings.llm_timeout))
        try:
            msg = Message.model_validate(data['choices'][0]['message'])
            if not msg.content and not msg.tool_calls: raise ValueError()
            if msg.tool_calls and (len({c.id for c in msg.tool_calls}) != len(msg.tool_calls) or any(c.type!='function' for c in msg.tool_calls)): raise ValueError()
            return msg
        except (KeyError, IndexError, TypeError, ValueError, ValidationError):
            raise LLMError('Модель вернула некорректный ответ.', fallback=True)

    async def json(self,messages,model=None,max_tokens=1500,timeout=None):
        msg=await self.chat(messages,model=model,max_tokens=max_tokens,timeout=timeout)
        raw=(msg.content or '').strip()
        if raw.startswith('```'): raw=raw.split('\n',1)[-1].rsplit('```',1)[0].strip()
        try:
            data=json.loads(raw)
            if not isinstance(data,dict): raise ValueError()
            return data
        except (ValueError,TypeError): raise LLMError('Модель вернула некорректный JSON.', fallback=True)

    async def embed(self,texts):
        data=await self._request('POST','embeddings',json={'model':self.settings.embedding_model,'input':[redact_text(t,model_secrets(self.settings)) for t in texts]},timeout=self.settings.llm_timeout)
        try:
            rows=sorted(data['data'],key=lambda x:x['index'])
            if [x['index'] for x in rows]!=list(range(len(texts))): raise ValueError()
            vectors=[x['embedding'] for x in rows]
            if not vectors or not vectors[0] or any(len(v)!=len(vectors[0]) or any(type(n) not in (int,float) for n in v) for v in vectors): raise ValueError()
            return vectors
        except (KeyError, TypeError, ValueError): raise LLMError('Некорректный ответ Embeddings.')

    async def transcribe(self,data):
        if not data: raise DomainError('Голосовое сообщение пустое.')
        proc=await asyncio.create_subprocess_exec('ffmpeg','-nostdin','-loglevel','error','-i','pipe:0','-t','120','-ac','1','-ar','16000','-f','wav','pipe:1',stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE)
        try: wav,_=await asyncio.wait_for(proc.communicate(data),20)
        except (TimeoutError, asyncio.CancelledError) as exc:
            if proc.returncode is None: proc.kill()
            await proc.wait()
            if isinstance(exc, asyncio.CancelledError): raise
            raise DomainError('Не удалось преобразовать аудио.')
        if proc.returncode: raise DomainError('Не удалось прочитать аудио.')
        try:
            with wave.open(io.BytesIO(wav),'rb') as audio:
                if not audio.readframes(1): raise DomainError('В голосовом сообщении нет аудио.')
        except (wave.Error,EOFError) as exc:
            raise DomainError('Не удалось прочитать аудио.') from exc
        result=await self._request('POST','audio/transcriptions',data={'model':self.settings.stt_model},files={'file':('voice.wav',wav,'audio/wav')},timeout=self.settings.audio_timeout)
        if not isinstance(result,dict) or not isinstance(result.get('text'),str) or not result['text'].strip(): raise DomainError('Не удалось распознать речь.')
        return result['text'].strip()

    async def speech(self,text):
        data=await self._request('POST','audio/speech',json={'model':self.settings.tts_model,'input':redact_text(text[:2000],model_secrets(self.settings)),'voice':self.settings.tts_voice,'response_format':'wav'},timeout=self.settings.audio_timeout,binary=True)
        if not data.startswith(b'RIFF') or data[8:12]!=b'WAVE': raise DomainError('Некорректный ответ синтеза речи.')
        return data
