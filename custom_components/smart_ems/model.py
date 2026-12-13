if __package__:
    from .regulation import settings as regulation_settings
else:
    from regulation import settings as regulation_settings
from collections.abc import Mapping
import math,re
KINDS={'pv','battery','grid','ev','hp','heater','load','heater_boiler','heater_buffer','infrared','ac','house','generator','heater_boiler','heater_buffer','infrared','ac'}
ENERGY_FIELDS={"pv":("today",),"grid":("import_today","export_today"),"battery":("charged_today","discharged_today"),"house":("today",),"generator":("today",)}
ENERGY_FIELDS.update({k:("consumption",) for k in ("ev","hp","heater","load","heater_boiler","heater_buffer","infrared","ac")})
ENERGY_FIELDS["hp"]+=("cop","long_cop","thermal","flow","supply","return_temp")
TEMPERATURE_FIELDS={'heater_boiler':('temp_top','temp_middle','temp_bottom'),'heater_buffer':('temp_top','temp_upper','temp_middle','temp_lower','temp_bottom'),'infrared':('temp_room',),'ac':('temp_room',)}
for kind, fields in TEMPERATURE_FIELDS.items(): ENERGY_FIELDS[kind]+=fields
DEFAULT_ACCESS=dict(flow=True,daily=True,statistics=True,consumers=True,reserve=True,add=False,edit=False,delete=False)
def access_config(raw):
    if not isinstance(raw, Mapping): raise ValueError('Invalid access configuration')
    def flags(value, defaults):
        if not isinstance(value, Mapping) or any(k not in DEFAULT_ACCESS or type(v) is not bool for k,v in value.items()): raise ValueError('Invalid permissions')
        return {**defaults, **value}
    global_flags=flags(raw.get('global',{}),DEFAULT_ACCESS)
    users=raw.get('users',{})
    if not isinstance(users,Mapping): raise ValueError('Invalid users')
    return {'global':global_flags,'users':{str(k):flags(v,{}) for k,v in users.items()}}
def effective_access(cfg,user_id,admin=False):
    a=cfg.get('access',access_config({}))
    return dict.fromkeys(DEFAULT_ACCESS,True) if admin else {**a['global'],**a['users'].get(user_id,{})}
STATISTICS_FLAGS = dict.fromkeys(("tiles", "autarky", "self_consumption", "costs", "peaks", "energy", "battery", "bills", "consumers"), True)
def statistics_config(raw):
    if not isinstance(raw, Mapping) or any(k not in STATISTICS_FLAGS or type(v) is not bool for k,v in raw.items()):
        raise ValueError("Invalid statistics settings")
    return {**STATISTICS_FLAGS, **raw}
def validate(raw):
    if not isinstance(raw, Mapping): raise ValueError('Invalid configuration')
    lang=raw.get('language','de'); theme=raw.get('theme','auto')
    if lang not in ('de','en') or theme not in ('auto','light','dark'): raise ValueError('Invalid preferences')
    devices=raw.get('devices',[])
    if not isinstance(devices,list): raise ValueError('Invalid devices')
    out=[]; ids=set(); powers=set()
    for d in devices:
        if not isinstance(d,Mapping): raise ValueError('Invalid device')
        name=d.get('name',''); kind=d.get('kind'); power=d.get('power',''); ident=d.get('id',''); soc=d.get('soc','')
        if not isinstance(name,str) or not name.strip() or len(name)>100 or kind not in KINDS: raise ValueError('Invalid name or type')
        if not isinstance(ident,str) or not ident or ident in ids: raise ValueError('Duplicate device ID')
        if not isinstance(power,str) or not re.fullmatch(r'sensor\.[a-z0-9_]+',power) or power in powers: raise ValueError('Invalid or duplicate power sensor')
        if not isinstance(soc,str) or (soc and not re.fullmatch(r'sensor\.[a-z0-9_]+',soc)): raise ValueError('Invalid SOC sensor')
        if kind in ('grid','house') and any(x['kind']==kind for x in out): raise ValueError('Only one main meter per type')
        invert=d.get('invert',False)
        if type(invert) is not bool: raise ValueError('Invalid sign')
        energy={}
        for key in ENERGY_FIELDS.get(kind,()):
            value=d.get(key, "")
            if not isinstance(value,str) or (value and not re.fullmatch(r"sensor\.[a-z0-9_]+",value)): raise ValueError("Invalid energy sensor")
            energy[key]=value
        out.append(dict(**energy,id=ident,name=name.strip(),kind=kind,power=power,soc=soc if kind=='battery' else '',invert=invert)); ids.add(ident); powers.add(power)
    temperature=raw.get('temperature','')
    if not isinstance(temperature,str) or (temperature and not re.fullmatch(r'sensor\.[a-z0-9_]+',temperature)): raise ValueError('Invalid temperature sensor')
    reserve=raw.get('reserve','')
    if not isinstance(reserve,str) or (reserve and not re.fullmatch(r'(input_select|select)\.[a-z0-9_]+',reserve)): raise ValueError('Invalid reserve entity')
    return dict(regulation=regulation_settings(raw.get("regulation",{})),statistics_display=statistics_config(raw.get("statistics_display",{})),tariffs=validate_tariffs(raw.get("tariffs",{})),language=lang,theme=theme,devices=out,temperature=temperature,reserve=reserve,access=access_config(raw.get("access",{})))
def number(value,unit,kind='power'):
    try: n=float(value)
    except (ValueError,TypeError): return None
    if not math.isfinite(n): return None
    if kind=='soc': return n if unit=='%' and 0<=n<=100 else None
    factor={'W':1,'kW':1000,'MW':1000000}.get(unit)
    return n*factor if factor is not None and math.isfinite(n*factor) else None
def totals(rows):
    result={}
    for kind in ('pv','battery','grid','house','generator'):
        values=[r['watts'] for r in rows if r['kind']==kind]
        result[kind]=sum(values) if values and all(v is not None for v in values) else None
    if result['house'] is None and not any(r['kind']=='house' for r in rows) and all(result[k] is not None for k in ('pv','battery','grid')):
        if not any(r['kind']=='generator' for r in rows) or result['generator'] is not None:
            result['house']=result['pv']+result['battery']+result['grid']+(result['generator'] or 0)
    return result


def source_values(rows):
    """Proportional AC bus estimate, not physical tracing."""
    t=totals(rows)
    kinds=('pv','battery','grid','generator')
    valid=all(t[k] is not None or not any(r['kind']==k for r in rows) for k in kinds)
    valid=valid and any(r['kind']=='grid' for r in rows)
    supply={k:max(0,t[k] or 0) for k in kinds}
    sinks=max(0,-(t['grid'] or 0))+max(0,-(t['battery'] or 0))
    total=sum(supply.values()); house=t['house']
    loads=[r for r in rows if r['kind'] in ('ev','hp','heater','load','heater_boiler','heater_buffer','infrared','ac')]
    valid=valid and house is not None and house>=0 and total>0 and all(r['watts'] is not None for r in loads)
    valid=valid and sum(max(0,r['watts'] or 0) for r in loads)<= (house or 0)+1
    denominator=max(total,(house or 0)+sinks,1)
    result={}
    for r in loads:
        if r['watts'] is None: continue
        w=max(0,r['watts']); key='source:'+r['power']+(':-' if r['invert'] else ':+')+':'
        parts={k:w*supply[k]/denominator if valid else 0 for k in kinds}
        parts['unknown']=max(0,w-sum(parts.values()))
        result.update({key+k:v for k,v in parts.items()})
    return result


def validate_tariffs(raw):
    if not isinstance(raw, Mapping): raise ValueError('Invalid tariffs')
    result={}
    for key in ('import','export'):
        v=raw.get(key,{})
        if not isinstance(v,Mapping): raise ValueError('Invalid tariff')
        mode=v.get('mode','off'); entity=v.get('entity',''); unit=v.get('unit','eur')
        if mode not in ('off','fixed','sensor') or unit not in ('eur','cent'): raise ValueError('Invalid tariff mode')
        if not isinstance(entity,str) or (mode=='sensor' and not re.fullmatch(r'sensor\.[a-z0-9_]+',entity)): raise ValueError('Invalid price sensor')
        try: price=float(v.get('price',0))
        except (ValueError,TypeError): raise ValueError('Invalid price')
        if not math.isfinite(price): raise ValueError('Invalid price')
        result[key]=dict(mode=mode,entity=entity,unit=unit,price=price)
    return result

def tariff_rate(config, states):
    if config['mode']=='off': return None
    if config['mode']=='sensor':
        state=states.get(config['entity'])
        if state is None: return None
        value=state.state
    else: value=config['price']
    try: rate=float(value)/(100 if config['unit']=='cent' else 1)
    except (ValueError,TypeError): return None
    return rate if math.isfinite(rate) else None

def cost_values(grid, tariffs, states):
    if grid is None: return {}
    result={}
    for key,power in [('import',max(grid,0)),('export',max(-grid,0))]:
        rate=tariff_rate(tariffs[key],states)
        if rate is not None: result['cost:'+key]=power*rate
    return result
