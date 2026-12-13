"""Read-only regulation foundation. No service calls."""
import math
import re
from itertools import product

def settings(raw):
    if not isinstance(raw,dict): raise ValueError('Invalid regulation settings')
    result={}
    for key,default,maximum in [('reserve',80,100),('grid_limit',200,1000000),('margin',200,1000000)]:
        value=raw.get(key,default)
        if type(value) not in (int,float) or not math.isfinite(value) or not 0<=value<=maximum: raise ValueError('Invalid '+key)
        result[key]=value
    devices=raw.get('devices',{})
    if not isinstance(devices,dict): raise ValueError('Invalid device regulation')
    result['devices']={}
    result['simulation']=raw.get('simulation',False) is True
    result['active']=raw.get('active',False) is True
    used=set()
    for ident,d in devices.items():
        if not isinstance(d,dict): raise ValueError('Invalid device')
        priority=d.get('priority',50)
        if type(priority) is not int or not 1<=priority<=99: raise ValueError('Invalid priority')
        stages=d.get('stages',[])
        if not isinstance(stages,list) or len(stages)>6: raise ValueError('Invalid stages')
        for stage in stages:
            entity=stage.get('entity',''); watts=stage.get('watts')
            if not isinstance(entity,str) or not re.fullmatch(r'switch\.[a-z0-9_]+',entity) or entity in used: raise ValueError('Invalid or duplicate switch')
            if type(watts) is not int or not 1<=watts<=100000: raise ValueError('Invalid stage power')
            used.add(entity)
        mode=d.get('mode','auto')
        if mode not in ('auto','off','manual'): raise ValueError('Invalid mode')
        manual=d.get('manual',[])
        if not isinstance(manual,list) or any(e not in [s['entity'] for s in stages] for e in manual): raise ValueError('Invalid manual stages')
        timing={}
        for k in ('min_run','min_pause','on_delay','off_delay'):
            v=d.get(k,0)
            if type(v) is not int or not 0<=v<=1440: raise ValueError('Invalid timing')
            timing[k]=v
        result['devices'][ident]={'priority':priority,'stages':stages,'mode':mode,'manual':manual,**timing}
    return result

def preview(rows,cfg):
    grid=[r['watts'] for r in rows if r['kind']=='grid']
    batteries=[r for r in rows if r['kind']=='battery']
    if len(grid)!=1 or grid[0] is None: return {'available':None,'reason':'grid_missing'}
    if any(r.get('watts') is None or r.get('charge') is None for r in batteries): return {'available':None,'reason':'battery_missing'}
    if any(r['charge']<cfg['reserve'] or r['watts']>0 for r in batteries): return {'available':0,'reason':'battery_priority'}
    return {'available':max(0,-grid[0]-cfg['margin']),'reason':'simulation'}


def combination(stages,budget):
    choices=[]
    for mask in product((False,True),repeat=len(stages)):
        watts=sum(s['watts'] for s,on in zip(stages,mask) if on)
        if watts<=budget:
            choices.append((watts,-sum(mask),mask))
    watts,_,mask=max(choices)
    return {'watts':watts,'switches':[s['entity'] for s,on in zip(stages,mask) if on]}

def device_preview(rows,cfg):
    result=preview(rows,cfg)
    budget=result['available']
    result['plans']={}
    if budget is None: return result
    for row in sorted(rows,key=lambda r:cfg['devices'].get(r.get('id'),{}).get('priority',50)):
        d=cfg['devices'].get(row.get('id'))
        if not d or row['kind'] not in ('heater_boiler','heater_buffer','heater','load','ev','hp','infrared','ac'): continue
        plan=combination(d['stages'],budget)
        result['plans'][row['id']]=plan
        budget-=plan['watts']
    return result

def relay_plan(rows,cfg,states):
    # Existing controlled load must be added back to measured export.
    result=preview(rows,cfg)
    if result['available'] is None: return None
    if any(v not in ('on','off') for v in states.values()): return None
    grid=next(r['watts'] for r in rows if r['kind']=='grid')
    running=sum(s['watts'] for d in cfg['devices'].values() for s in d['stages'] if states.get(s['entity'])=='on')
    budget=0 if result['reason']=='battery_priority' else max(0,running-grid-cfg['margin'])
    desired=set()
    for d in sorted(cfg['devices'].values(),key=lambda d:d['priority']):
        plan=combination(d['stages'],budget)
        desired.update(plan['switches']); budget-=plan['watts']
    return ([e for e,v in states.items() if v=='on' and e not in desired], [e for e,v in states.items() if v=='off' and e in desired])
