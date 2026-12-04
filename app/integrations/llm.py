"""Contest OpenAI-compatible transport. Never log response bodies or credentials."""
import asyncio
import io
import wave
import json
import time
from contextvars import ContextVar
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
import httpx
from pydantic import BaseModel, ValidationError, Field
from app.domain.services import DomainError
from app.agent.budget import quota_mode
from app.security import redact_data, redact_text, model_secrets
from app import observability as obs

def protocol_failure(model, endpoint):
    obs.ERRORS.labels('llm_protocol').inc()
    obs.event('llm.failed', model=model, endpoint=endpoint, status='invalid_response')

class LLMError(DomainError):
    def __init__(self, message, *, fallback=False, invalid_response=False):
        super().__init__(message)
        self.fallback = fallback
        self.invalid_response = invalid_response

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
            headers={'Authorization': 'Bearer '+settings.team_key.get_secret_value()}, transport=transport,
            # One extra connection is reserved for the single-flight quota refresh.
            limits=httpx.Limits(max_connections=settings.llm_concurrency+1, max_keepalive_connections=settings.llm_concurrency+1))
        self.slots = asyncio.Semaphore(settings.llm_concurrency)
        self.quota_lock = asyncio.Lock()
        self.quota = None
        self.quota_at = float('-inf')
        self.quota_fresh = False

    async def usage(self, *, force=False):
        if not force and time.monotonic()-self.quota_at < self.settings.quota_cache_seconds:
            return self.quota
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
                obs.quota_snapshot(self.quota, True, observed=True)
            except LLMError as exc:
                self.quota_fresh = False
                obs.quota_snapshot(self.quota, False)
                if not exc.fallback: raise
                obs.event('quota.unavailable')
            except ValueError:
                self.quota_fresh = False
                obs.quota_snapshot(self.quota, False)
                obs.event('quota.invalid_response')
            self.quota_at = time.monotonic()
            return self.quota

    def _mode(self):
        mode = quota_mode(self.settings, self.quota)
        # Do not enable the reserve model on stale or unknown quota data.
        if not self.quota_fresh and mode in ('normal','economy'): return 'unknown'
        return mode

    def cached_budget_mode(self):
        # Never trigger network I/O before the agent invalidates old approvals.
        if time.monotonic() - self.quota_at >= self.settings.quota_cache_seconds:
            return 'unknown'
        return self._mode()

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
                    obs.event('quota.low')
            mode = self._mode()
            trace = trace_context.get()
            if trace and trace.requests >= self.settings.agent_max_llm_requests:
                raise LLMError('Достигнут лимит запросов модели для одного действия.')
            if trace and (not trace.modes or trace.modes[-1] != mode): trace.modes.append(mode)
            if self.quota is not None:
                if payload is not None and type(payload.get('max_tokens')) is int:
                    payload['max_tokens'] = min(payload['max_tokens'], self.quota['remainingTokens'])
                self.quota['remaining'] -= 1
                obs.quota_snapshot(self.quota, self.quota_fresh)

    @asynccontextmanager
    async def _http_slot(self, path, metered):
        if not metered:
            # /usage is single-flight under quota_lock. It must not wait for a
            # model slot whose holder is itself waiting for the quota refresh.
            yield
            return
        queued = time.monotonic()
        try:
            async with asyncio.timeout(self.settings.llm_queue_timeout):
                await self.slots.acquire()
        except TimeoutError:
            raise LLMError('Очередь запросов GigaChat занята. Повторите позже.') from None
        finally:
            obs.LLM_QUEUE.labels(path).observe(time.monotonic() - queued)
        try:
            yield
        finally:
            self.slots.release()

    async def _request(self, method, path, *, timeout, metered=True, binary=False, **kwargs):
        for attempt in range(self.settings.llm_retries+1):
            async with self._http_slot(path, metered):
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
                model = (kwargs.get('json') or kwargs.get('data') or {}).get('model') or 'quota'
                started = time.monotonic()
                status = None
                outcome = 'error'
                reported_tokens = None
                obs.event('llm.request', model=model, endpoint=path, attempt=attempt+1)
                delay = min(8, 2**attempt)
                try:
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
                                reported_tokens = tokens
                                obs.quota_snapshot(self.quota, self.quota_fresh)
                                if trace: trace.tokens += tokens
                                if model_stats is not None: model_stats['tokens'] += tokens
                                prompt, completion = usage.get('prompt_tokens'), usage.get('completion_tokens')
                                # Never estimate missing usage or infer one part from the other.
                                if all(type(v) is int and v >= 0 for v in (prompt, completion)) and prompt + completion == tokens:
                                    obs.LLM_TOKEN_PARTS.labels(model, 'input').inc(prompt)
                                    obs.LLM_TOKEN_PARTS.labels(model, 'output').inc(completion)
                                    if model_stats is not None:
                                        for key, value in (('prompt_tokens', prompt), ('completion_tokens', completion), ('split_calls', 1)):
                                            model_stats[key] = model_stats.get(key, 0) + value
                            else:
                                async with self.quota_lock:
                                    self.quota_at = float('-inf')
                                    self.quota_fresh = False
                                    obs.quota_snapshot(self.quota, False)
                        outcome = 'success'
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
                except asyncio.CancelledError:
                    outcome = 'cancelled'
                    raise
                finally:
                    duration = time.monotonic()-started
                    obs.LLM_REQUESTS.labels(model,path,outcome).inc()
                    obs.LLM_DURATION.labels(model,path).observe(duration)
                    if metered:
                        if reported_tokens is None:
                            obs.LLM_UNKNOWN.labels(model).inc()
                            if trace: trace.unknown_usage += 1
                            if model_stats is not None: model_stats['unknown_usage'] += 1
                        else: obs.LLM_TOKENS.labels(model).inc(reported_tokens)
                    if outcome != 'success': obs.ERRORS.labels('llm').inc()
                    obs.event('llm.response' if outcome == 'success' else 'llm.failed', model=model,
                              endpoint=path, status=status if status is not None else outcome,
                              duration_ms=int(duration*1000), tokens_used=reported_tokens, attempt=attempt+1)
            # At low/unknown quota allow at most one retry, never use retries as a cascade.
            retries = min(self.settings.llm_retries,1) if metered and self._mode() in ('critical','unknown') else self.settings.llm_retries
            if attempt >= retries: break
            obs.event('llm.retry', endpoint=path, status=status, attempt=attempt+1)
            await asyncio.sleep(delay)
        raise LLMError('GigaChat временно недоступен или достигнут лимит запросов.', fallback=status != 429)

    async def chat(self, messages, model=None, tools=None, max_tokens=1500, timeout=None):
        model = model or self.settings.agent_model
        if model != self.settings.agent_model:
            raise LLMError('Единственная разрешенная модель генерации — AGENT_MODEL.')
        # Preserve full tool results; stop rather than silently dropping facts or IDs.
        context_chars = len(json.dumps([messages, tools], ensure_ascii=False, separators=(',', ':')))
        obs.LLM_CONTEXT_CHARS.observe(context_chars)
        if context_chars > self.settings.agent_max_context_chars:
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
            timeout=timeout or self.settings.llm_timeout)
        try:
            msg = Message.model_validate(data['choices'][0]['message'])
            if not msg.content and not msg.tool_calls: raise ValueError()
            if msg.tool_calls and (len({c.id for c in msg.tool_calls}) != len(msg.tool_calls) or any(c.type!='function' for c in msg.tool_calls)): raise ValueError()
            return msg
        except (KeyError, IndexError, TypeError, ValueError, ValidationError):
            protocol_failure(model, 'chat/completions')
            raise LLMError('Модель вернула некорректный ответ.', fallback=True, invalid_response=True)

    async def json(self,messages,model=None,max_tokens=1500,timeout=None):
        msg=await self.chat(messages,model=model,max_tokens=max_tokens,timeout=timeout)
        raw=(msg.content or '').strip()
        if raw.startswith('```'): raw=raw.split('\n',1)[-1].rsplit('```',1)[0].strip()
        try:
            data=json.loads(raw)
            if not isinstance(data,dict): raise ValueError()
            return data
        except (ValueError,TypeError):
            protocol_failure(model or self.settings.agent_model, 'chat/completions')
            raise LLMError('Модель вернула некорректный JSON.', fallback=True, invalid_response=True)

    async def embed(self,texts):
        data=await self._request('POST','embeddings',json={'model':self.settings.embedding_model,'input':[redact_text(t,model_secrets(self.settings)) for t in texts]},timeout=self.settings.llm_timeout)
        try:
            rows=sorted(data['data'],key=lambda x:x['index'])
            if [x['index'] for x in rows]!=list(range(len(texts))): raise ValueError()
            vectors=[x['embedding'] for x in rows]
            if not vectors or not vectors[0] or any(len(v)!=len(vectors[0]) or any(type(n) not in (int,float) for n in v) for v in vectors): raise ValueError()
            return vectors
        except (KeyError, TypeError, ValueError):
            protocol_failure(self.settings.embedding_model, 'embeddings')
            raise LLMError('Некорректный ответ Embeddings.')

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
        if not isinstance(result,dict) or not isinstance(result.get('text'),str) or not result['text'].strip():
            protocol_failure(self.settings.stt_model, 'audio/transcriptions')
            raise DomainError('Не удалось распознать речь.')
        return result['text'].strip()

    async def speech(self,text):
        data=await self._request('POST','audio/speech',json={'model':self.settings.tts_model,'input':redact_text(text[:2000],model_secrets(self.settings)),'voice':self.settings.tts_voice,'response_format':'wav'},timeout=self.settings.audio_timeout,binary=True)
        if not data.startswith(b'RIFF') or data[8:12]!=b'WAVE':
            protocol_failure(self.settings.tts_model, 'audio/speech')
            raise DomainError('Некорректный ответ синтеза речи.')
        return data
