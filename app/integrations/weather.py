import httpx
from app.domain.services import DomainError
from app.security import valid_city
async def weather(city,day):
    if not valid_city(city): raise DomainError("Укажите название города без адреса.")
    async with httpx.AsyncClient(timeout=10) as c:
        r=await c.get('https://geocoding-api.open-meteo.com/v1/search',params={'name':city,'count':1,'language':'ru'}); r.raise_for_status(); locations=r.json().get('results',[])
        if not locations: raise DomainError('Город не найден.')
        loc=locations[0]
        r=await c.get('https://api.open-meteo.com/v1/forecast',params={'latitude':loc['latitude'],'longitude':loc['longitude'],'daily':'temperature_2m_min,temperature_2m_max,precipitation_probability_max','timezone':'auto','start_date':day,'end_date':day}); r.raise_for_status(); d=r.json()['daily']
        low=d['temperature_2m_min'][0]; high=d['temperature_2m_max'][0]; rain=d['precipitation_probability_max'][0]
        clothes='теплая одежда, шапка и перчатки' if low is not None and low<5 else 'одежда по температуре, легкая куртка при необходимости'
        if rain is not None and rain>=50: clothes+=', зонт или непромокаемая куртка'
        return {'city':loc['name'],'date':day,'min_c':low,'max_c':high,'precipitation_probability':rain,'clothes':clothes,'source':'Open-Meteo'}
