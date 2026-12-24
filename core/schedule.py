from datetime import datetime, time, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

MODES = {'少聊':4, '均衡':7, '多聊':12, '超多聊':30, 'low':4, 'balanced':7, 'high':12, 'very_high':30}
WINDOWS = ('07:30-11:00','11:00-17:00','17:00-22:00')

def normalize_unanswered_policy(value):
    value=str(value or 'pause').strip().lower()
    if value.replace(',', '，') in {'pause','暂停','达到次数后暂停，直到对方发言','达到次数后暂停，直到对方回复或次日零点'}: return 'pause'
    if value in {'progressive','渐进降频','逐步降低联系频率'}: return 'progressive'
    if value in {'off','disabled','关闭','不暂停','不因未回复暂停'}: return 'off'
    return 'pause'

def daily_limit(mode):
    return MODES.get(str(mode).split('（')[0].strip().lower() if str(mode).split('（')[0].strip().lower() in {'low','balanced','high','very_high'} else str(mode).split('（')[0].strip(), 7)

def split_umo(umo):
    parts = str(umo).split(':',2)
    return tuple(parts) if len(parts)==3 and all(parts) else ('','','')

def parse_hhmm(value):
    return time(*map(int, value.split(':')))

def in_period(now, period):
    a,b = map(parse_hhmm, period.split('-'))
    return a <= now.time() < b if a <= b else now.time() >= a or now.time() < b

def windows(cfg):
    return tuple(cfg.get(k,v) for k,v in zip(('morning_window','day_window','evening_window'),WINDOWS))

def bounds(local):
    start = datetime.combine(local.date(),time(),local.tzinfo)
    return start.timestamp(), (start+timedelta(days=1)).timestamp()

@lru_cache(128)
def minutes(day, zone, spans, quiet):
    # Traverse actual instants, not wall-clock offsets (DST folds and gaps).
    start,end = bounds(datetime.combine(day,time(),zone))
    def interval(raw):
        a,b = map(parse_hhmm,raw.split('-'))
        return lambda t: a<=t<b if a<=b else t>=a or t<b
    active = list(map(interval,spans))
    muted = interval(quiet)
    out=[]
    for stamp in range(int(start),int(end),60):
        wall = datetime.fromtimestamp(stamp,zone).time()
        if not muted(wall) and any(f(wall) for f in active): out.append(stamp)
    return tuple(out)

def build_opportunities(day,zone,windows,count,quiet='00:00-00:00',gap=1,after=0):
    if int(count)<=0: return []
    free=[s for s in minutes(day,zone,tuple(windows),quiet) if s>after]
    # Reserve the latest feasible positions, then place each near its quantile.
    latest=[]
    for s in reversed(free):
        if not latest or latest[-1]-s>=gap*60: latest.append(s)
        if len(latest)>=count: break
    n=len(latest)
    result=[]
    for i,cap in enumerate(reversed(latest)):
        target=free[int(len(free)*(i+.5)/n)]
        lower=result[-1]+gap*60 if result else free[0]
        result.append(next(s for s in free if s>=min(cap,max(target,lower))))
    return [datetime.fromtimestamp(s,zone) for s in result]

def reply_policy(cfg):
    policy = normalize_unanswered_policy(cfg.get('unanswered_policy', 'pause'))
    return policy, max(1, int(cfg.get('unanswered_limit', 3)))


def contact_pause(c, cfg):
    if not c.get('enabled', True): return 'admin_paused'
    if c.get('paused'): return 'quiet_request'
    policy, limit = reply_policy(cfg)
    if policy == 'pause' and c['unanswered'] >= limit: return 'unanswered_limit'
    return ''


def cooldown_until(c, seconds, policy):
    multiplier = 2 ** min(c['unanswered'], 5) if policy == 'progressive' else 1
    return c['last_sent'] + seconds * multiplier if c['last_sent'] else 0


def pause_reason(c,cfg,now):
    pause = contact_pause(c, cfg)
    if pause: return pause
    if now-c['last_inbound']<cfg.get('active_minutes',5)*60: return 'recent_chat'
    policy=normalize_unanswered_policy(cfg.get('unanswered_policy','pause'))
    if policy=='off': return ''
    if now < cooldown_until(c, cfg.get('min_interval_minutes',30)*60, policy): return 'min_interval'
    return ''
