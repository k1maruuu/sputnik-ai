from collections import OrderedDict
from contextlib import asynccontextmanager
import time
import httpx
from app import observability as obs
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


class WeatherClient:
    def __init__(self):
        self.client = None
        self.locations = OrderedDict()

    async def start(self):
        if self.client is None:
            self.client = httpx.AsyncClient(timeout=10, limits=httpx.Limits(max_connections=8, max_keepalive_connections=4))

    async def close(self):
        client, self.client = self.client, None
        self.locations.clear()
        if client is not None:
            await client.aclose()

    @asynccontextmanager
    async def connection(self):
        if self.client is not None:
            yield self.client
        else:
            # Standalone scripts/tests own their short-lived client.
            async with httpx.AsyncClient(timeout=10) as client:
                yield client

    async def location(self, client, city):
        key = city.strip().casefold()
        cached = self.locations.get(key)
        if cached and time.monotonic() - cached[0] < 3600:
            self.locations.move_to_end(key)
            return cached[1]
        r = await client.get('https://geocoding-api.open-meteo.com/v1/search', params={'name':city,'count':1,'language':'ru'})
        r.raise_for_status()
        locations = r.json().get('results', [])
        if not locations:
            raise DomainError('Город не найден.')
        loc = {k: locations[0][k] for k in ('name', 'latitude', 'longitude')}
        if self.client is client:
            self.locations[key] = (time.monotonic(), loc)
            self.locations.move_to_end(key)
            while len(self.locations) > 128:
                self.locations.popitem(last=False)
        return loc


weather_client = WeatherClient()


async def weather(city,day):
    if not valid_city(city): raise DomainError('Укажите название города без адреса.')
    started = time.monotonic()
    status = 'error'
    try:
        async with weather_client.connection() as c:
            loc = await weather_client.location(c, city)
            r=await c.get('https://api.open-meteo.com/v1/forecast',params={
                'latitude':loc['latitude'],'longitude':loc['longitude'],
                'daily':'temperature_2m_min,temperature_2m_max,apparent_temperature_min,apparent_temperature_max,precipitation_probability_max,wind_speed_10m_max',
                'wind_speed_unit':'kmh','timezone':'auto','start_date':day,'end_date':day})
            r.raise_for_status(); d=r.json()['daily']
            def value(key): return (d.get(key) or [None])[0]
            low=value('temperature_2m_min'); high=value('temperature_2m_max'); rain=value('precipitation_probability_max')
            feels=value('apparent_temperature_min'); feels_high=value('apparent_temperature_max'); wind=value('wind_speed_10m_max')
            if low is None and high is None: raise DomainError('Прогноз на эту дату недоступен.')
            status = 'success'
            return {'city':loc['name'],'date':day,'min_c':low,'max_c':high,'feels_min_c':feels,'feels_max_c':feels_high,
                'wind_kmh':wind,'precipitation_probability':rain,'clothes':recommendations(low,feels,rain,wind),'source':'Open-Meteo'}
    except (httpx.HTTPError,ValueError,TypeError,KeyError,IndexError) as exc:
        raise DomainError('Погодная станция пока не отвечает. Загляните в раздел «Погода» чуть позже.') from exc
    finally:
        obs.WEATHER_DURATION.labels(status).observe(time.monotonic() - started)
