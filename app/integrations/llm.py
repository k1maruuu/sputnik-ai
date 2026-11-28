import json
import asyncio
import httpx
from openai import AsyncOpenAI
from app.domain.services import DomainError

class LLM:
    def __init__(self,settings):
        self.settings=settings
        self.client=AsyncOpenAI(base_url=settings.api_base_url,api_key=settings.team_key.get_secret_value() or 'missing',timeout=45,max_retries=1)
        self.slots=asyncio.Semaphore(6)
    async def chat(self,messages,model=None,tools=None):
        kwargs={'model':model or self.settings.agent_model,'messages':messages,'max_tokens':1500}
        if tools: kwargs['tools']=tools; kwargs['tool_choice']='auto'
        async with self.slots: return (await self.client.chat.completions.create(**kwargs)).choices[0].message
    async def json(self,messages,model=None):
        msg=await self.chat(messages,model=model); raw=(msg.content or '').strip()
        if raw.startswith('```'): raw=raw.split('\n',1)[-1].rsplit('```',1)[0].strip()
        try: return json.loads(raw)
        except (ValueError,TypeError): raise DomainError('Модель вернула некорректный формат. Попробуйте еще раз.')
    async def embed(self,texts):
        async with self.slots:
            r=await self.client.embeddings.create(model=self.settings.embedding_model,input=texts)
        return [x.embedding for x in sorted(r.data,key=lambda x:x.index)]
    async def transcribe(self,data):
        # Telegram OGG/Opus -> WAV, without shell interpolation
        proc=await asyncio.create_subprocess_exec('ffmpeg','-nostdin','-loglevel','error','-i','pipe:0','-t','120','-ac','1','-ar','16000','-f','wav','pipe:1',stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE)
        try: wav,_=await asyncio.wait_for(proc.communicate(data),20)
        except asyncio.TimeoutError: proc.kill(); await proc.wait(); raise DomainError('Не удалось преобразовать аудио.')
        if proc.returncode: raise DomainError('Не удалось прочитать аудио.')
        async with httpx.AsyncClient(timeout=60) as c:
            r=await c.post(self.settings.api_base_url+'/audio/transcriptions',headers={'Authorization':'Bearer '+self.settings.team_key.get_secret_value()},data={'model':self.settings.stt_model},files={'file':('voice.wav',wav,'audio/wav')}); r.raise_for_status(); return r.json()['text']
    async def speech(self,text):
        async with httpx.AsyncClient(timeout=60) as c:
            r=await c.post(self.settings.api_base_url+'/audio/speech',headers={'Authorization':'Bearer '+self.settings.team_key.get_secret_value()},json={'model':self.settings.tts_model,'input':text[:2000],'voice':self.settings.tts_voice,'response_format':'wav'}); r.raise_for_status(); return r.content
