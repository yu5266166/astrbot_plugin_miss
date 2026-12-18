import aiohttp, asyncio, time
class OpenMeteo:
 def __init__(self): self.cache={}
 async def get(self,city):
  city=str(city or '').strip()
  if not city: return '', 'weather_not_configured'
  if city in self.cache and self.cache[city][0]>time.time(): return self.cache[city][1], 'weather_cached'
  try:
   async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as s:
    async with s.get('https://geocoding-api.open-meteo.com/v1/search',params={'name':city,'count':1,'language':'zh','format':'json'}) as r:
     if r.status!=200: return '', 'weather_unavailable'
     places=(await r.json()).get('results') or []
    if not places: return '', 'weather_city_not_found'
    place=places[0]
    async with s.get('https://api.open-meteo.com/v1/forecast',params={'latitude':place['latitude'],'longitude':place['longitude'],'current':'temperature_2m,apparent_temperature,precipitation,weather_code','daily':'temperature_2m_max,temperature_2m_min,precipitation_probability_max','forecast_days':1,'timezone':'auto'}) as r:
     if r.status!=200: return '', 'weather_unavailable'
     data=await r.json()
    current=data.get('current',{}); daily=data.get('daily',{})
    summary=f"Open-Meteo {place.get('name',city)}；当前 {current.get('temperature_2m')}°C，体感 {current.get('apparent_temperature')}°C，降水 {current.get('precipitation')}mm；今日最高/最低 {((daily.get('temperature_2m_max') or [''])[0])}/{((daily.get('temperature_2m_min') or [''])[0])}°C，降水概率 {((daily.get('precipitation_probability_max') or [''])[0])}%"
    self.cache[city]=(time.time()+1800,summary); return summary,'weather_ok'
  except asyncio.TimeoutError: return '', 'weather_timeout'
  except Exception: return '', 'weather_error'
