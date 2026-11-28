"""Run inside container: python -m scripts.check_api. Never print credentials."""
import asyncio,json,httpx
from app.config import Settings
async def main():
    s=Settings(); key=s.team_key.get_secret_value()
    if not key: raise SystemExit('TEAM_KEY missing')
    async with httpx.AsyncClient(base_url=s.api_base_url+'/',headers={'Authorization':'Bearer '+key},timeout=60) as c:
        for endpoint in ('models','usage'):
            r=await c.get(endpoint); r.raise_for_status(); data=r.json()
            print(endpoint, json.dumps([{'id':x.get('id'),'endpoint':x.get('endpoint')} for x in data.get('data',[])] if endpoint=='models' else {k:data.get(k) for k in ('remainingTokens','remaining')},ensure_ascii=False))
        tool={'type':'function','function':{'name':'get_time','description':'Return local time','parameters':{'type':'object','properties':{}}}}
        r=await c.post('chat/completions',json={'model':s.agent_model,'messages':[{'role':'user','content':'Вызови инструмент get_time, не отвечай без инструмента.'}],'tools':[tool],'tool_choice':'auto','max_tokens':128}); print('tool calling HTTP',r.status_code); r.raise_for_status(); print('tool_calls:',bool(r.json()['choices'][0]['message'].get('tool_calls')))
        r=await c.post('embeddings',json={'model':s.embedding_model,'input':['Тест']}); r.raise_for_status(); print('embedding dimension:',len(r.json()['data'][0]['embedding']))
if __name__=='__main__': asyncio.run(main())
