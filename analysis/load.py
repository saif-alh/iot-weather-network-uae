import io, pandas as pd, numpy as np
p='export/weather_all.csv'
txt=open(p).read().replace('\r\n','\n')
tabs=[]
for b in [b for b in txt.split('\n\n') if b.strip()]:
    lines=[l for l in b.split('\n') if not l.startswith('#')]
    df=pd.read_csv(io.StringIO('\n'.join(lines)),low_memory=False)
    tabs.append(df.drop(columns=[c for c in ['Unnamed: 0','result','table','_start','_stop'] if c in df]))
allm=pd.concat(tabs,ignore_index=True)
allm['t']=pd.to_datetime(allm['_time'],utc=True,format='ISO8601').dt.tz_convert('Asia/Dubai')
node=allm[allm._measurement=='node'].dropna(axis=1,how='all').copy()
ref=allm[allm._measurement=='reference'].dropna(axis=1,how='all').copy()
link=allm[allm._measurement=='link'].dropna(axis=1,how='all').copy()
sup=pd.read_csv('ead_khadija_supplement.csv',comment='#')
sup['t']=pd.to_datetime(sup.time_local).dt.tz_localize('Asia/Dubai'); sup['source']='EAD'; sup['station']=sup.station
ref=pd.concat([ref,sup[['t','source','station','pm25','pm10','aqi']]],ignore_index=True)
T=lambda s: pd.Timestamp(s,tz='Asia/Dubai')
W={'Bench test':(T('2026-11-29 02:06'),T('2026-11-29 14:33')),
   'Khalifa City A':(T('2026-11-29 17:35'),T('2026-11-30 16:47')),
   'Al Bahia':(T('2026-11-30 17:54'),T('2026-12-01 01:25')),
   'Al Bateen Airport':(T('2026-12-01 16:19'),T('2026-12-03 18:29')),
   'Al Karama':(T('2026-12-03 19:17'),T('2026-12-04 18:15'))}
n=node.sort_values('t').drop_duplicates(['t','seq']).copy(); n['loc']=None
for k,(a,b) in W.items(): n.loc[(n.t>=a)&(n.t<=b),'loc']=k
fld=n.dropna(subset=['loc']).copy()
METAR={'Khalifa City A':'OMAA','Al Bahia':'OMAA','Al Bateen Airport':'OMAD','Al Karama':'OMAD'}
EAD={'Khalifa City A':'EAD_KhalifaCity','Al Bahia':'EAD_KhalifaCity','Al Bateen Airport':'EAD_KhalifaSchool','Al Karama':'EAD_KhadijaSchool'}
SITES=['Khalifa City A','Al Bahia','Al Bateen Airport','Al Karama']
def trimmed(k):
    a,b=W[k]; return fld[(fld['loc']==k)&(fld.t>=a+pd.Timedelta('15min'))&(fld.t<=b-pd.Timedelta('15min'))]
