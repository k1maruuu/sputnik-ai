"""Opt-in live diagnostics. Uses contest quota; never prints tokens or raw payloads."""
import argparse
import asyncio
import json
import sys
from app.config import Settings
from app.integrations.llm import LLM, UsageTrace, trace_context
from app.agent.tools import TOOLS
from app.agent.prompts import SYSTEM_PROMPT
from app.agent.mcp import definitions
from app.agent.schemas import result_contract

TOOL={'type':'function','function':{'name':'get_demo_value','description':'Return a synthetic demo value','parameters':{'type':'object','properties':{},'additionalProperties':False}}}

async def round_trip(llm,model):
    messages=[{'role':'user','content':'Вызови get_demo_value без аргументов. После результата ответь только его value.'}]
    first=await llm.chat(messages,model=model,tools=[TOOL],max_tokens=128)
    calls=first.tool_calls or []
    if len(calls)!=1 or calls[0].function.name!='get_demo_value' or json.loads(calls[0].function.arguments)!={}: raise ValueError('tool selection')
    messages.append({'role':'assistant','content':first.content or '', 'tool_calls':[c.model_dump() for c in calls]})
    messages.append({'role':'tool','tool_call_id':calls[0].id,'content':'{"value":"ZAYCHIK_4827"}'})
    second=await llm.chat(messages,model=model,tools=[TOOL],max_tokens=128)
    if second.tool_calls or 'ZAYCHIK_4827' not in (second.content or ''): raise ValueError('tool result round-trip')

async def domain_probe(llm, model, name, request, expected, result):
    """Use actual project tool schema, but return synthetic data; never execute a write."""
    tools=all_tools()
    messages=[{'role':'system','content':'Ты тестовый семейный помощник. Вызови нужный инструмент. Дата указана точно. Часовой пояс Asia/Yakutsk. ID ребенка demo-child. После результата ответь только его probe_marker, не вызывай новые инструменты.'},
              {'role':'user','content':request}]
    first=await llm.chat(messages,model=model,tools=tools,max_tokens=256)
    calls=first.tool_calls or []
    if len(calls)!=1 or calls[0].function.name!=name: raise ValueError('domain tool selection')
    args=TOOLS[name].schema.model_validate(json.loads(calls[0].function.arguments)).model_dump(mode='json')
    if any(args.get(k)!=v for k,v in expected.items()): raise ValueError('domain tool arguments')
    if name=='create_calendar_event':
        from datetime import datetime
        from zoneinfo import ZoneInfo
        actual=datetime.fromisoformat(args['starts_at'])
        if actual.tzinfo is None: actual=actual.replace(tzinfo=ZoneInfo('Asia/Yakutsk'))
        if actual!=datetime.fromisoformat('2030-01-02T17:00:00+09:00'): raise ValueError('event time')
    messages.extend([{'role':'assistant','content':first.content or '', 'tool_calls':[c.model_dump() for c in calls]},
        {'role':'tool','tool_call_id':calls[0].id,'content':json.dumps(result_contract(result).model_dump(exclude_none=True),ensure_ascii=False)}])
    second=await llm.chat(messages,model=model,tools=tools,max_tokens=128)
    if second.tool_calls or result['probe_marker'] not in (second.content or ''): raise ValueError('domain tool result round-trip')


def all_tools():
    return [{'type':'function','function':{'name':t['name'],'description':t['description'],'parameters':t['inputSchema']}} for t in definitions('parent')]


async def clarification_probe(llm,model):
    messages=[{'role':'system','content':SYSTEM_PROMPT},
              {'role':'user','content':'Сейчас 2030-01-01. Один связанный ребенок demo-child. Поручи ребенку собрать портфель.'}]
    msg=await llm.chat(messages,model=model,tools=all_tools(),max_tokens=256)
    if msg.tool_calls or not msg.content or '?' not in msg.content:
        raise ValueError('expected clarification without invented date/time')


async def compare_models(llm, large=False):
    """An optional, small paid probe; deltas require exclusive use of the team key."""
    s=llm.settings
    models=[s.agent_model]
    for model in dict.fromkeys(models):
        before=await llm.usage(force=True)
        if not llm.quota_fresh or not before: raise ValueError('fresh quota required')
        before=before.copy()
        trace=UsageTrace(); token=trace_context.set(trace)
        try:
            await llm.chat([{'role':'user','content':'Кратко, одним предложением: что такое обыкновенная дробь?'}],model=model,max_tokens=96)
        finally: trace_context.reset(token)
        after=await llm.usage(force=True)
        if not llm.quota_fresh or not after: raise ValueError('fresh quota required')
        print(model, 'known_usage_tokens:',trace.tokens, 'unknown_usage:',trace.unknown_usage,
              'quota_delta_tokens:',before['remainingTokens']-after['remainingTokens'],
              'quota_delta_requests:',before['remaining']-after['remaining'])
    print('Deltas are indicative; other clients, delayed accounting and retries may affect results.')


async def main(audio=False, quota_only=False, large=False, compare=False, stage2=False):
    s=Settings(); llm=LLM(s); failed=[]
    if not s.team_key.get_secret_value(): raise SystemExit('TEAM_KEY missing')
    async def check(label, fn):
        try: await fn(); print(label, 'PASS'); return True
        except Exception as exc: print(label,'FAIL',type(exc).__name__); failed.append(label); return False
    try:
        async def usage():
            data=await llm.usage(force=True)
            if data is None: raise ValueError('usage')
            print('remaining:',data['remaining'],'remainingTokens:',data['remainingTokens'], 'mode:',await llm.budget_mode())
        await check('quota',usage)
        if quota_only: return int(bool(failed))
        if stage2:
            for model in [s.agent_model]:
                await check(model+' stage2 clarification',lambda m=model:clarification_probe(llm,m))
                await check(model+' stage2 calendar contract',lambda m=model:domain_probe(llm,m,'get_calendar_events','Покажи семейный календарь на 2030-01-02.',{'day':'2030-01-02','calendar':'family'},{'probe_marker':'STAGE2_CALENDAR','synthetic':True}))
            return int(bool(failed))
        if compare:
            await check('model quota comparison',lambda:compare_models(llm,large))
            return int(bool(failed))
        async def models():
            data=await llm._request('GET','models',timeout=s.llm_timeout,metered=False)
            ids={m['id'] for m in data['data']}
            missing=set([s.agent_model,s.embedding_model,s.stt_model,s.tts_model])-ids
            if missing: print('Not listed:',', '.join(sorted(missing))); raise ValueError('models')
        await check('models',models)
        tools_ok=await check(s.agent_model+' tool round-trip',lambda:round_trip(llm,s.agent_model))
        # Actual Family/Calendar schemas: verify read and write parameter selection without touching DB.
        cases=[
            ('get_calendar_events','Покажи только семейный календарь на 2030-01-02.',{'day':'2030-01-02','calendar':'family'}),
            ('create_calendar_event','Создай семейное событие Прогулка на 2030-01-02T17:00:00+09:00.',{'calendar':'family','title':'Прогулка'}),
            ('get_shopping_list','Покажи семейный список покупок.',{}),
            ('create_task','Создай разовое поручение Собрать портфель ребенку demo-child на 2030-01-02 в 17:00.',{'day':'2030-01-02','clock':'17:00','child_id':'demo-child','description':'Собрать портфель','recurrence':'once'}),
        ]
        for i,(name,request,expected) in enumerate(cases):
            ok=await check(s.agent_model+' '+name,lambda n=name,r=request,e=expected,i=i:domain_probe(llm,s.agent_model,n,r,e,{'probe_marker':f'ZAYCHIK_DOMAIN_{i}','synthetic':True}))
            tools_ok=tools_ok and ok
        ok=await check(s.agent_model+' stage2 clarification',lambda:clarification_probe(llm,s.agent_model)); tools_ok=tools_ok and ok
        model_list=[s.agent_model]
        for model in dict.fromkeys(model_list):
            async def structured(m=model):
                data=await llm.json([{'role':'user','content':'Верни только JSON {"ok":true}'}],m,max_tokens=64)
                if data.get('ok') is not True: raise ValueError('JSON')
            ok=await check(model+' JSON',structured)
            if model==s.agent_model: tools_ok=tools_ok and ok
        print('AGENT_TOOLS_VERIFIED='+str(tools_ok).lower())
        async def embed():
            v=await llm.embed(['Тест']); print('dimension:',len(v[0]))
        await check('embeddings',embed)
        if audio:
            async def speech():
                wav=await llm.speech('Проверка синтеза речи.'); text=await llm.transcribe(wav)
                if not text.strip(): raise ValueError('empty STT')
            await check('TTS → STT',speech)
        else: print('Audio: SKIP (use --audio)')
    finally: await llm.client.aclose()
    return int(bool(failed))

if __name__=='__main__':
    p=argparse.ArgumentParser(); p.add_argument('--audio',action='store_true'); p.add_argument('--quota-only',action='store_true'); p.add_argument('--large',action='store_true'); p.add_argument('--compare-models',action='store_true'); p.add_argument('--stage2',action='store_true'); a=p.parse_args()
    sys.exit(asyncio.run(main(a.audio,a.quota_only,a.large,a.compare_models,a.stage2)))
