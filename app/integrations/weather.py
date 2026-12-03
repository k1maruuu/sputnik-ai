import httpx
from app.domain.services import DomainError
from app.security import valid_city


def recommendations(low,feels,rain,wind):
    values=[v for v in (low,feels) if v is not None]
    cold=min(values) if values else None
    if cold is None: clothes='Проверь температуру перед выходом'
    elif cold<=-30: clothes='Очень сильный мороз: теплая многослойная одежда, утепленная обувь, варежки, шарф, минимум времени на улице; уточни у взрослых, безопасно ли идти в школу'
    elif cold<=-15: clothes='Зимняя одежда, утепленная обувь, шапка и варежки'
    elif cold<5: clothes='Теплая одежда, шапка и перчатки'
    elif cold<15: clothes='Куртка и закрытая обувь'
    else: clothes='Одежда по температуре, легкая куртка при необходимости'
    if wind is not None and wind>=35: clothes+=', защита от сильного ветра'
    if rain is not None and rain>=50: clothes+=', непромокаемая обувь и одежда' if cold is not None and cold<=0 else ', зонт или непромокаемая куртка'
    return clothes


async def weather(city,day):
    if not valid_city(city): raise DomainError('Укажите название города без адреса.')
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            r=await c.get('https://geocoding-api.open-meteo.com/v1/search',params={'name':city,'count':1,'language':'ru'})
            r.raise_for_status(); locations=r.json().get('results',[])
            if not locations: raise DomainError('Город не найден.')
            loc=locations[0]
            r=await c.get('https://api.open-meteo.com/v1/forecast',params={
                'latitude':loc['latitude'],'longitude':loc['longitude'],
                'daily':'temperature_2m_min,temperature_2m_max,apparent_temperature_min,apparent_temperature_max,precipitation_probability_max,wind_speed_10m_max',
                'wind_speed_unit':'kmh','timezone':'auto','start_date':day,'end_date':day})
            r.raise_for_status(); d=r.json()['daily']
            def value(key): return (d.get(key) or [None])[0]
            low=value('temperature_2m_min'); high=value('temperature_2m_max'); rain=value('precipitation_probability_max')
            feels=value('apparent_temperature_min'); feels_high=value('apparent_temperature_max'); wind=value('wind_speed_10m_max')
            if low is None and high is None: raise DomainError('Прогноз на эту дату недоступен.')
            return {'city':loc['name'],'date':day,'min_c':low,'max_c':high,'feels_min_c':feels,'feels_max_c':feels_high,
                'wind_kmh':wind,'precipitation_probability':rain,'clothes':recommendations(low,feels,rain,wind),'source':'Open-Meteo'}
    except (httpx.HTTPError,ValueError,TypeError,KeyError,IndexError) as exc:
        raise DomainError('Погодная станция пока не отвечает. Загляните в раздел «Погода» чуть позже.') from exc
