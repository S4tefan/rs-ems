from pathlib import Path
import asyncio
import hashlib
import json
import logging
import time
from datetime import timedelta
from homeassistant.helpers.event import async_track_time_interval
from .history import History
from .regulation import device_preview as preview, relay_plan
_LOGGER = logging.getLogger(__name__)
import voluptuous as vol
from homeassistant.components import frontend, websocket_api
from homeassistant.components.http import StaticPathConfig
from homeassistant.helpers.storage import Store
from homeassistant.auth.permissions.const import POLICY_READ, POLICY_CONTROL
from homeassistant.core import Context
from .model import validate, number, totals, cost_values, source_values, ENERGY_FIELDS, effective_access
DOMAIN='smart_ems'
@websocket_api.websocket_command({vol.Required('type'):'smart_ems/read'})
@websocket_api.async_response
async def read(hass,connection,msg):
    runtime=hass.data.get(DOMAIN,{}).get('runtime')
    if not runtime:
        connection.send_error(msg['id'],'unauthorized','Not available'); return
    cfg=runtime['config']; rows=[]
    admin=connection.user.is_admin
    access=effective_access(cfg,connection.user.id,admin)
    can_read=lambda entity: connection.user.is_admin or connection.user.permissions.check_entity(entity, POLICY_READ)
    cfg={**cfg, 'devices':[d for d in cfg['devices'] if can_read(d['power'])]}
    cfg['devices']=[{**d, **{k:'' for k in ('soc', *ENERGY_FIELDS.get(d['kind'],())) if d.get(k) and not can_read(d[k])}} for d in cfg['devices']]
    for key in ('temperature','reserve'):
        if cfg[key] and not can_read(cfg[key]): cfg[key]=''
    for d in cfg['devices']:
        s=hass.states.get(d['power']); soc=hass.states.get(d['soc']) if d['soc'] else None
        w=number(s.state,s.attributes.get('unit_of_measurement')) if s else None
        rows.append({**d,'watts':-w if w is not None and d['invert'] else w,'charge':number(soc.state,soc.attributes.get('unit_of_measurement'),'soc') if soc else None})
    # Configuration visibility is not an entity ACL; Home Assistant still owns entity access.
    result={'config':cfg,'rows':rows,'totals':totals(rows),'access':access}
    if admin:
        result['regulation']=preview(rows,cfg['regulation'])
        if not cfg['regulation']['simulation']: result['regulation'].pop('plans',None)
        result['regulation']['fault']=runtime.get('relay_fault',False)
        result['database_bytes']=runtime.get('database_bytes')
        result['users']=[{'id':u.id,'name':u.name} for u in await hass.auth.async_get_users() if not u.is_admin and not u.system_generated]
    else:
        cfg.pop('regulation',None)
        cfg.pop('access',None)
        cfg.pop('tariffs',None)
    connection.send_result(msg['id'],result)
@websocket_api.websocket_command({vol.Required('type'):'smart_ems/save',vol.Required('config'):dict,vol.Optional('device_action'):dict})
@websocket_api.async_response
async def save(hass,connection,msg):
    runtime=hass.data.get(DOMAIN,{}).get('runtime')
    if not runtime:
        connection.send_error(msg['id'],'unauthorized','Not available'); return
    try:
        async with runtime['lock']:
            old=runtime['config']
            if connection.user.is_admin:
                cfg=validate(msg['config'])
            else:
                action=msg.get('device_action',{})
                op=action.get('op'); ident=action.get('id'); device=action.get('device',{})
                access=effective_access(old,connection.user.id)
                if op not in ('add','edit','delete') or not access[op]: raise ValueError('Permission denied')
                existing=next((d for d in old['devices'] if d['id']==ident),None)
                if (op=='add') == bool(existing): raise ValueError('Invalid device operation')
                def readable(d):
                    return all(connection.user.permissions.check_entity(d[k],POLICY_READ) for k in ('power','soc',*ENERGY_FIELDS.get(d['kind'],())) if d.get(k))
                if existing and not readable(existing): raise ValueError('Permission denied')
                devices=[d for d in old['devices'] if d['id']!=ident]
                if op!='delete':
                    if not isinstance(device,dict) or device.get('id')!=ident: raise ValueError('Invalid device')
                    devices.append(device)
                cfg=validate({**old,'devices':devices})
                if op!='delete' and not readable(next(d for d in cfg['devices'] if d['id']==ident)): raise ValueError('Permission denied')
            if cfg['regulation']['devices'] != old['regulation']['devices']:
                cfg['regulation']['active']=False
                for item in cfg['regulation']['devices'].values():
                    for stage in item['stages']:
                        if hass.states.get(stage['entity']) is None:
                            raise ValueError('Unknown switch: '+stage['entity'])
            previous={d['id']:d for d in old['devices']}
            def check(entity, before, units):
                if not entity or entity == before: return
                state=hass.states.get(entity)
                if state is None or state.attributes.get('unit_of_measurement') not in units:
                    raise ValueError('Invalid entity or unit: '+entity)
            if cfg['reserve'] and cfg['reserve'] != old.get('reserve'):
                state=hass.states.get(cfg['reserve'])
                if state is None or not isinstance(state.attributes.get('options'), (list,tuple)):
                    raise ValueError('Invalid reserve entity')
            check(cfg['temperature'],old.get('temperature'),('°C','°F','K'))
            for d in cfg['devices']:
                before=previous.get(d['id'],{})
                check(d['power'],before.get('power'),('W','kW','MW'))
                check(d['soc'],before.get('soc'),('%',))
                for key in ENERGY_FIELDS.get(d['kind'],()):
                    units = ('°C',) if key.startswith('temp_') or key in ('supply','return_temp') else {'cop':(None,'','1'),'long_cop':(None,'','1'),'thermal':('W','kW','MW'),'flow':('L/min','l/min','m³/h')}.get(key,('Wh','kWh','MWh'))
                    check(d[key],before.get(key),units)
            await runtime['store'].async_save(cfg)
            runtime['config']=cfg
    except (ValueError,TypeError,OSError) as exc:
        connection.send_error(msg['id'],'invalid_config',str(exc)); return
    except Exception as exc:
        _LOGGER.exception('RS EMS storage save failed')
        connection.send_error(msg['id'],'storage_error',str(exc)); return
    connection.send_result(msg['id'])
@websocket_api.websocket_command({vol.Required('type'):'smart_ems/reserve',vol.Required('option'):str})
@websocket_api.async_response
async def reserve(hass,connection,msg):
    runtime=hass.data.get(DOMAIN,{}).get('runtime')
    cfg=runtime['config'] if runtime else {}
    user=connection.user
    entity=cfg.get('reserve')
    if not entity or not effective_access(cfg,user.id,user.is_admin)['reserve'] or not (user.is_admin or user.permissions.check_entity(entity,POLICY_CONTROL)):
        connection.send_error(msg['id'],'unauthorized','Permission denied'); return
    state=hass.states.get(entity)
    if not state or msg['option'] not in state.attributes.get('options',[]):
        connection.send_error(msg['id'],'invalid_option','Invalid option'); return
    try:
        await hass.services.async_call(entity.split('.')[0],'select_option',{'entity_id':entity,'option':msg['option']},blocking=True,context=Context(user_id=user.id))
    except Exception as exc:
        connection.send_error(msg['id'],'service_error',str(exc)); return
    connection.send_result(msg['id'])
@websocket_api.websocket_command({vol.Required('type'):'smart_ems/chart',vol.Required('start'):int,vol.Required('end'):int,vol.Required('period'):vol.In(('day','week','month','year'))})
@websocket_api.async_response
async def chart(hass,connection,msg):
    runtime=hass.data.get(DOMAIN,{}).get('runtime')
    user=connection.user
    if not runtime or not effective_access(runtime['config'],user.id,user.is_admin)['statistics'] or (not user.is_admin and not all(user.permissions.check_entity(d['power'],POLICY_READ) for d in runtime['config']['devices'])):
        connection.send_error(msg['id'],'unauthorized','Permission denied'); return
    start,end=msg['start'],msg['end']
    if not 0<end-start<=367*86400:
        connection.send_error(msg['id'],'invalid_range','Invalid range'); return
    try:
        result=await hass.async_add_executor_job(runtime['history'].chart,start,end,msg['period'])
        if effective_access(runtime['config'],user.id,user.is_admin)['consumers']:
            devices=[d for d in runtime['config']['devices'] if d['kind'] in ('ev','hp','heater','load','heater_boiler','heater_buffer','infrared','ac')]
            keys=['power:'+d['power']+(':-' if d['invert'] else ':+') for d in devices]
            values=await hass.async_add_executor_job(runtime['history'].energy,start,end,keys)
            sources=['pv','battery','grid','generator','unknown']
            source_keys=['source:'+k[6:]+':'+src for k in keys for src in sources]
            origin=await hass.async_add_executor_job(runtime['history'].energy,start,end,source_keys)
            meter_keys=['meter:'+d['consumption'] for d in devices if d.get('consumption') and (user.is_admin or user.permissions.check_entity(d['consumption'],POLICY_READ))]
            measured=await hass.async_add_executor_job(runtime['history'].energy,start,end,meter_keys)
            result['consumers']=[{'id':d['id'],'name':d['name'],'energy':measured.get('meter:'+d.get('consumption','')+':today') if d.get('consumption') and measured.get('meter:'+d['consumption']+':today') and not measured['meter:'+d['consumption']+':today']['partial'] else values.get(k+':today'),'sources':{src:origin.get('source:'+k[6:]+':'+src+':today') for src in sources}} for d,k in zip(devices,keys)]
        if not user.is_admin and any(t['mode']=='sensor' and not user.permissions.check_entity(t['entity'],POLICY_READ) for t in runtime['config']['tariffs'].values()): result.pop('costs',None)
        connection.send_result(msg['id'],result)
    except Exception:
        connection.send_error(msg['id'],'history_error','History unavailable')

@websocket_api.websocket_command({vol.Required('type'):'smart_ems/bills',vol.Required('op'):vol.In(('list','save','delete')),vol.Optional('item',default={}):dict})
@websocket_api.async_response
async def bills(hass,connection,msg):
    runtime=hass.data.get(DOMAIN,{}).get('runtime')
    if not runtime or not connection.user.is_admin:
        connection.send_error(msg['id'],'unauthorized','Permission denied'); return
    try:
        result=await hass.async_add_executor_job(runtime['history'].bills,msg['op'],msg['item'])
        connection.send_result(msg['id'],result)
    except Exception:
        connection.send_error(msg['id'],'invalid_bill','Invalid bill or storage error')

async def async_setup_entry(hass,entry):
    data=hass.data.setdefault(DOMAIN,{})
    store=Store(hass,1,'smart_ems.new.'+entry.entry_id)
    cfg=validate(await store.async_load() or {})
    root = Path(__file__).parent
    def panel_revision():
        version = json.loads((root / 'manifest.json').read_text())['version']
        digest = hashlib.sha256((root / 'panel.js').read_bytes()).hexdigest()[:16]
        return version.replace('.', '-') + '-' + digest
    revision = await hass.async_add_executor_job(panel_revision)
    panel_url = f'/smart_ems_new/panel-{revision}.js'
    if panel_url not in data.get('panel_urls', set()):
        await hass.http.async_register_static_paths([StaticPathConfig(panel_url, str(root / 'panel.js'), False)])
        data.setdefault('panel_urls', set()).add(panel_url)
    if not data.get('registered'):
        await hass.http.async_register_static_paths([StaticPathConfig('/smart_ems_new/panel.js',str(Path(__file__).parent/'panel.js'),False),StaticPathConfig('/smart_ems_new/logo.webp',str(Path(__file__).parent/'logo.webp'),False)])
        websocket_api.async_register_command(hass,read)
        websocket_api.async_register_command(hass,save)
        websocket_api.async_register_command(hass,reserve)
        websocket_api.async_register_command(hass,chart)
        websocket_api.async_register_command(hass,bills)
        data['registered']=True
    data['runtime']={'store':store,'config':cfg,'lock':asyncio.Lock()}
    runtime=data['runtime']
    history=History(hass.config.path('.storage','smart_ems.db'),hass.config.time_zone)
    runtime['history']=history
    previous=None
    counters={}
    async def record(now):
        nonlocal previous
        if runtime.get('recording'): return
        runtime['recording']=True
        try:
            timestamp=time.time(); values={}; rows=[]
            for d in runtime['config']['devices']:
                state=hass.states.get(d['power'])
                w=number(state.state,state.attributes.get('unit_of_measurement')) if state else None
                if w is not None and d['invert']: w=-w
                values['power:'+d['power']+(':-' if d['invert'] else ':+')]=w
                rows.append({**d,'watts':w})
                if d['soc']:
                    state=hass.states.get(d['soc'])
                    values['soc:'+d['soc']]=number(state.state,state.attributes.get('unit_of_measurement'),'soc') if state else None
            values.update({'total:'+k:v for k,v in totals(rows).items() if k in ('pv','grid','house','battery','generator')})
            values.update(source_values(rows))
            values.update(cost_values(values.get('total:grid'),runtime['config']['tariffs'],hass.states))
            old=previous; previous=(timestamp,values)
            if old and 0<timestamp-old[0]<=20:
                for d in runtime['config']['devices']:
                    entity=d.get('consumption')
                    if not entity: continue
                    state=hass.states.get(entity)
                    try:
                        val=float(state.state)*{'Wh':.001,'kWh':1,'MWh':1000}[state.attributes['unit_of_measurement']]
                        if not __import__('math').isfinite(val) or val<0: raise ValueError()
                    except (AttributeError,KeyError,ValueError,TypeError):
                        counters.pop(entity,None); continue
                    prior=counters.get(entity); counters[entity]=(timestamp,val)
                    if prior and prior[0]==old[0] and val>=prior[1]:
                        old[1]['meter:'+entity]=(val-prior[1])*3600000/(timestamp-old[0])
            else: counters.clear()
            start=old[0] if old else timestamp
            runtime['database_bytes']=await hass.async_add_executor_job(history.write,start,timestamp,old[1] if old else {})
        except Exception:
            _LOGGER.exception('RS EMS history recording failed')
        finally:
            runtime['recording']=False
    async def regulate(now):
        if runtime['lock'].locked(): return
        async with runtime['lock']:
            cfg=runtime['config']; reg=cfg['regulation']
            if not reg['active'] or runtime.get('relay_fault'): return
            try:
                # Only resistive heating is enabled in this first active release.
                ids={d['id'] for d in cfg['devices'] if d['kind'] in ('heater_boiler','heater_buffer','heater')}
                reg={**reg,'devices':{k:v for k,v in reg['devices'].items() if k in ids}}
                rows=[]
                for d in cfg['devices']:
                    state=hass.states.get(d['power']); soc=hass.states.get(d['soc']) if d['soc'] else None
                    w=number(state.state,state.attributes.get('unit_of_measurement')) if state else None
                    rows.append({**d,'watts':-w if w is not None and d['invert'] else w,'charge':number(soc.state,soc.attributes.get('unit_of_measurement'),'soc') if soc else None})
                entities=[s['entity'] for d in reg['devices'].values() for s in d['stages']]
                states={e:hass.states.get(e).state if hass.states.get(e) else None for e in entities}
                plan=relay_plan(rows,reg,states)
                if plan is None: return
                off,on=plan
                # Conservative timing: observe state age and require stable demand.
                pending=runtime.setdefault('relay_pending',{})
                now_ts=now.timestamp()
                wanted={e:'off' for e in off}|{e:'on' for e in on}
                for e in list(pending):
                    if e not in wanted or pending[e][0]!=wanted[e]: pending.pop(e)
                for e,target in wanted.items(): pending.setdefault(e,(target,now_ts))
                def ready(e,target):
                    d=next(d for d in reg['devices'].values() if any(s['entity']==e for s in d['stages']))
                    state=hass.states.get(e)
                    age=now_ts-state.last_changed.timestamp()
                    return age>=60*d['min_run' if target=='off' else 'min_pause'] and now_ts-pending[e][1]>=60*d['off_delay' if target=='off' else 'on_delay']
                if off and not all(ready(e,'off') for e in off): return
                if not off: on=[e for e in on if ready(e,'on')]
                # Separate off and on cycles; verify actual state before adding load.
                for e in off or on:
                    if not reg['active']: break
                    target='off' if off else 'on'
                    await hass.services.async_call('switch','turn_'+target,{'entity_id':e},blocking=True)
                    state=hass.states.get(e)
                    if not state or state.state!=target: raise RuntimeError('Relay confirmation missing: '+e)
            except Exception:
                runtime['relay_fault']=True
                _LOGGER.exception('RS EMS relay control stopped; restart required')
    runtime['cancel_relay']=async_track_time_interval(hass,regulate,timedelta(seconds=60))
    runtime['cancel_record']=async_track_time_interval(hass,record,timedelta(seconds=10))
    await record(None)
    frontend.async_register_built_in_panel(hass,'custom',sidebar_title='RS EMS',sidebar_icon='mdi:lightning-bolt',frontend_url_path='smart-ems',require_admin=False,config={'_panel_custom':{'name':'smart-ems-new-panel','module_url':panel_url,'embed_iframe':False,'trust_external':False}})
    return True
async def async_unload_entry(hass,entry):
    frontend.async_remove_panel(hass,'smart-ems')
    runtime=hass.data[DOMAIN].pop('runtime',None)
    if runtime:
        runtime['cancel_record'](); runtime['cancel_relay']()
        async with runtime['lock']: pass
    return True
