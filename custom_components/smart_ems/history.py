"""Local weighted power aggregates; timestamps are UTC epoch seconds."""
import sqlite3
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from contextlib import closing
from pathlib import Path

class History:
    def __init__(self,path,timezone='UTC'):
        self.path=Path(path)
        self.zone=ZoneInfo(timezone)
    def day_start(self,t):
        return int(datetime.fromtimestamp(t,self.zone).replace(hour=0,minute=0,second=0,microsecond=0).timestamp())
    def day_end(self,t):
        return int((datetime.fromtimestamp(t,self.zone).replace(hour=0,minute=0,second=0,microsecond=0)+timedelta(days=1)).timestamp())
    def bucket_end(self,bucket,res):
        return self.day_end(bucket) if res==86401 else bucket+res
    def selected(self,db,series,start,end):
        rows=db.execute("SELECT bucket,resolution,seconds,watt_seconds,positive_ws,negative_ws FROM samples WHERE series=? AND bucket>=? AND bucket<? ORDER BY bucket,resolution DESC",(series,start,end)).fetchall()
        covered=start
        for bucket,res,duration,w,p,n in rows:
            if res==86400 and self.zone.key!='UTC': continue
            stop=self.bucket_end(bucket,res)
            if bucket<covered or stop>end: continue
            covered=stop
            yield bucket,res,duration,w,p,n
    def write(self, start, end, values):
        with closing(sqlite3.connect(self.path,timeout=10)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS samples (series TEXT, resolution INTEGER, bucket INTEGER, seconds REAL, watt_seconds REAL, positive_ws REAL, negative_ws REAL, minimum REAL, maximum REAL, PRIMARY KEY(series,resolution,bucket))')
            if 0 < end-start <= 20:
                for key,value in values.items():
                    if value is None: continue
                    for resolution in ((60,900,3600,86400) if self.zone.key=='UTC' else (60,900,3600,86400,86401)):
                        t=start
                        while t<end:
                            bucket=self.day_start(t) if resolution==86401 else int(t//resolution)*resolution
                            stop=min(end,self.bucket_end(bucket,resolution)); duration=stop-t
                            db.execute('INSERT INTO samples VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(series,resolution,bucket) DO UPDATE SET seconds=seconds+excluded.seconds,watt_seconds=watt_seconds+excluded.watt_seconds,positive_ws=positive_ws+excluded.positive_ws,negative_ws=negative_ws+excluded.negative_ws,minimum=min(minimum,excluded.minimum),maximum=max(maximum,excluded.maximum)',(key,resolution,bucket,duration,value*duration,max(value,0)*duration,max(-value,0)*duration,value,value))
                            t=stop
            db.execute('CREATE TABLE IF NOT EXISTS peak_quarters (bucket INTEGER PRIMARY KEY, kw REAL NOT NULL)')
            db.execute("INSERT OR REPLACE INTO peak_quarters SELECT bucket,positive_ws/900000.0 FROM samples WHERE series='total:grid' AND resolution=900 AND seconds BETWEEN 899.999 AND 900.001 AND bucket+900<=? AND bucket>=?",(end,int(start//900)*900-900))
            for resolution,days in ((60,7),(900,90),(3600,730)):
                db.execute('DELETE FROM samples WHERE resolution=? AND bucket<?',(resolution,int((end-days*86400)//resolution)*resolution))
        return self.path.stat().st_size

    def chart(self, start, end, period):
        import time
        now=time.time()
        resolution=3600 if period=='day' else 86400
        if period=='day':
            resolution=900 if start>=now-89*86400 else 3600
        with closing(sqlite3.connect(self.path,timeout=10)) as db:
            rows=db.execute("SELECT series,bucket,seconds,watt_seconds,positive_ws,negative_ws FROM samples WHERE resolution=? AND bucket>=? AND bucket<? AND (series IN ('total:pv','total:house','total:grid','total:battery') OR series LIKE 'soc:%') ORDER BY bucket",(resolution,start,end)).fetchall()
            if period!='day':
                rows=[]
                series_keys=[r[0] for r in db.execute("SELECT DISTINCT series FROM samples WHERE series IN ('total:pv','total:house','total:grid','total:battery') OR series LIKE 'soc:%'")]
                day=start
                while day<end:
                    stop=min(end,self.day_end(day))
                    for series in series_keys:
                        sums=[0,0,0,0]
                        for _,_,duration,w,p,n in self.selected(db,series,day,stop):
                            for i,v in enumerate((duration,w,p,n)): sums[i]+=v
                        if sums[0]: rows.append((series,day,*sums))
                    day=stop
        points={}
        soc={}
        for series,bucket,seconds,ws,pos,neg in rows:
            if seconds<=0: continue
            point=points.setdefault(bucket,{'time':bucket})
            divisor=seconds*1000 if period=='day' else 3600000
            if series=='total:grid': point.update(imported=pos/divisor,exported=neg/divisor)
            elif series=='total:battery': point.update(charged=neg/divisor,discharged=pos/divisor)
            elif series.startswith('soc:'): soc.setdefault(bucket,[]).append(ws/seconds)
            else: point[series[6:]]=ws/divisor
        for bucket,values in soc.items():
            points[bucket]['soc']=sum(values)/len(values)
        return {'resolution':resolution,'points':list(points.values()),'energy':self.energy(start,end),'costs':self.costs(start,end),'peaks':self.peaks(start,end)}

    def energy(self,start,end,series_keys=None):
        """Use nonoverlapping retained buckets, never extrapolate missing samples."""
        import time
        now=time.time()
        end=min(end,int(now))
        result={}
        with closing(sqlite3.connect(self.path,timeout=10)) as db:
            for series in (series_keys if series_keys is not None else [r[0] for r in db.execute("SELECT DISTINCT series FROM samples WHERE series LIKE 'total:%'")]):
                seconds=pos=neg=ws=0
                for bucket,res,duration,w,p,n in self.selected(db,series,start,end):
                    seconds+=duration; ws+=w; pos+=p; neg+=n
                if not seconds: continue
                kind=series if series_keys is not None else series[6:]
                vals={'import_today':pos,'export_today':neg} if kind=='grid' else {'charged_today':neg,'discharged_today':pos} if kind=='battery' else {'today':pos if series_keys is not None else ws}
                for key,value in vals.items():
                    result[kind+':'+key]={'kwh':value/3600000,'seconds':seconds,'partial':seconds<max(0,end-start)-20}
        return result

    def peaks(self,start,end):
        with closing(sqlite3.connect(self.path,timeout=10)) as db:
            instant=db.execute("SELECT MAX(maximum) FROM samples WHERE series='total:grid' AND bucket>=? AND bucket<? AND resolution IN (60,900,3600,86400,86401)",(start,end)).fetchone()[0]
            exists=db.execute("SELECT 1 FROM sqlite_master WHERE name='peak_quarters'").fetchone()
            rows=db.execute("SELECT bucket,positive_ws/900000.0 FROM samples WHERE series='total:grid' AND resolution=900 AND seconds BETWEEN 899.999 AND 900.001 AND bucket>=? AND bucket+900<=?",(start,end)).fetchall()
            if exists: rows+=db.execute('SELECT bucket,kw FROM peak_quarters WHERE bucket>=? AND bucket+900<=?',(start,end)).fetchall()
            best=max(rows,key=lambda r:r[1]) if rows else None
            return {'instant_kw':max(0,instant)/1000 if instant is not None else None,'quarter_kw':best[1] if best else None,'quarter_time':best[0] if best else None}

    def costs(self,start,end):
        import time
        end=min(end,int(time.time()))
        result={}
        with closing(sqlite3.connect(self.path,timeout=10)) as db:
            for key in ('import','export'):
                rows=list(self.selected(db,'cost:'+key,start,end))
                seconds=sum(r[2] for r in rows)
                if seconds:
                    result[key]={'eur':sum(r[3] for r in rows)/3600000,'partial':seconds<max(0,end-start)-20}
        return result

    def bills(self, op, item):
        from datetime import date
        from decimal import Decimal, InvalidOperation
        from uuid import uuid4
        import json
        with closing(sqlite3.connect(self.path,timeout=10)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS bills (id TEXT PRIMARY KEY, payload TEXT NOT NULL)')
            if op == 'delete':
                db.execute('DELETE FROM bills WHERE id=?',(item.get('id'),))
            elif op == 'save':
                if item.get('kind') not in ('import','export'): raise ValueError('Invalid type')
                start=date.fromisoformat(item['start']); end=date.fromisoformat(item['end'])
                if end<start: raise ValueError('Invalid dates')
                paid=item.get('paid','')
                if paid: date.fromisoformat(paid)
                energy=Decimal(str(item['energy'])); amount=Decimal(str(item['amount']))
                if not energy.is_finite() or not amount.is_finite() or not 0<energy<=10**9 or abs(amount)>10**9: raise ValueError('Invalid amount')
                ident=item.get('id') or uuid4().hex
                if not isinstance(ident,str) or len(ident)>64: raise ValueError('Invalid id')
                record=dict(id=ident,kind=item['kind'],start=start.isoformat(),end=end.isoformat(),paid=paid,energy=float(energy),amount=float(amount.quantize(Decimal('.01'))),provider=str(item.get('provider',''))[:200],note=str(item.get('note',''))[:1000])
                db.execute('INSERT INTO bills VALUES (?,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload',(ident,json.dumps(record)))
            elif op!='list': raise ValueError('Invalid operation')
            return sorted([json.loads(r[0]) for r in db.execute('SELECT payload FROM bills')],key=lambda r:r['end'],reverse=True)
