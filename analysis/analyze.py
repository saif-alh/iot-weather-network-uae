exec(open('load.py').read())
import json, matplotlib; matplotlib.use('Agg'); import matplotlib.pyplot as plt, matplotlib.dates as mdates
plt.rcParams.update({'font.family':'DejaVu Serif','font.size':9,'axes.spines.top':False,'axes.spines.right':False,'figure.dpi':100,'savefig.dpi':220,'axes.titlesize':9.5,'axes.titleweight':'bold'})
COL={'Khalifa City A':'#1f77b4','Al Bahia':'#ff7f0e','Al Bateen Airport':'#2ca02c','Al Karama':'#9467bd','Bench test':'#7f7f7f'}
R={}
# ---------- reliability
rows=[]
for k in W:
    g=fld[fld['loc']==k].sort_values('t'); seq=g.seq.astype(int)
    seg=(seq.diff()<0).cumsum(); exp=int(sum(s.max()-s.min()+1 for _,s in seq.groupby(seg))); rec=int(seq.groupby(seg).nunique().sum())
    rows.append(dict(location=k,start=g.t.min(),end=g.t.max(),hours=round((g.t.max()-g.t.min()).total_seconds()/3600,1),received=rec,expected=exp,
      lost=exp-rec,loss_pct=round(100*(exp-rec)/exp,2),reboots=int(seg.max()),replayed=int((g.replay_delay_s.fillna(0)>0).sum()),
      max_replay_min=round(g.replay_delay_s.max()/60,1),rssi_med=g.rssi_dbm.median(),rssi_p10=g.rssi_dbm.quantile(.1),
      lat_med=round(g.latency_s.median(),2),lat_p95=round(g.latency_s.quantile(.95),2)))
rel=pd.DataFrame(rows); R['rel']=rel.assign(start=rel.start.dt.strftime('%d %b %H:%M'),end=rel.end.dt.strftime('%d %b %H:%M')).to_dict('records')
fs=rel[rel.location!='Bench test']; R['field_total_received']=int(fs.received.sum()); R['field_total_expected']=int(fs.expected.sum()); R['field_hours']=float(fs.hours.sum())
R['all_rows_node']=int(len(node))
# ---------- paired with METAR
met=ref[ref.source=='METAR']
out=[]
for k in SITES:
    g=trimmed(k).set_index('t').sort_index(); a,b=g.index.min(),g.index.max()
    for _,r in met[(met.station==METAR[k])&(met.t>=a)&(met.t<=b)].iterrows():
        w=g.loc[r.t-pd.Timedelta('5min'):r.t+pd.Timedelta('5min')]
        if len(w)<20: continue
        out.append(dict(location=k,t=r.t,ref_T=r.temp_c,node_T=w.temp_c.mean(),bmp_T=w.bmp_temp_c.mean(),ref_RH=r.rh_pct,node_RH=w.rh_pct.mean(),
          ref_Td=r.dewpoint_c,node_Td=w.dewpoint_c.mean(),ref_P=r.qnh_hpa,node_P=w.pressure_msl_hpa.mean(),vis=r.visibility_km))
P=pd.DataFrame(out); P['hour']=P.t.dt.hour; P['period']=np.where(P.hour.between(7,17),'Day (07–17)','Night (18–06)')
P.to_csv('paired.csv',index=False)
def st(x,y):
    d=y-x; return dict(n=int(len(d)),bias=round(d.mean(),2),mae=round(d.abs().mean(),2),rmse=round(float(np.sqrt((d**2).mean())),2),r=round(float(np.corrcoef(x,y)[0,1]),2))
V={'T':('ref_T','node_T'),'RH':('ref_RH','node_RH'),'Td':('ref_Td','node_Td'),'P':('ref_P','node_P')}
R['acc']={v:{k:st(g[rc],g[nc]) for k,g in P.groupby('location',sort=False)} for v,(rc,nc) in V.items()}
R['acc_all']={v:st(P[rc],P[nc]) for v,(rc,nc) in V.items()}
R['bias_period']={k:{p:dict(n=len(h),T=round((h.node_T-h.ref_T).mean(),2),RH=round((h.node_RH-h.ref_RH).mean(),2)) for p,h in g.groupby('period')} for k,g in P.groupby('location',sort=False)}
R['bmp_minus_sht']=round((P.bmp_T-P.node_T).mean(),2)
# ---------- calibration
cal=P[P.location=='Khalifa City A']; C={}
for v in ['T','RH','P']:
    rc,nc=V[v]; b,a=np.polyfit(cal[nc],cal[rc],1); off=(cal[rc]-cal[nc]).mean()
    C[v]=dict(slope=round(b,3),intercept=round(a,2),offset=round(off,2),sites={})
    for k,g in P.groupby('location',sort=False):
        C[v]['sites'][k]=dict(raw=st(g[rc],g[nc])['rmse'],linear=st(g[rc],a+b*g[nc])['rmse'],offset=st(g[rc],g[nc]+off)['rmse'])
R['cal']=C
# ---------- site climate summary
site=[]
for k in SITES:
    g=trimmed(k)
    site.append(dict(location=k,T_mean=round(g.temp_c.mean(),1),T_min=round(g.temp_c.min(),1),T_max=round(g.temp_c.max(),1),RH_mean=round(g.rh_pct.mean(),1),RH_min=round(g.rh_pct.min(),1),RH_max=round(g.rh_pct.max(),1),
      HI_max=round(g.heat_index_c.max(),1),Td_mean=round(g.dewpoint_c.mean(),1),P_mean=round(g.pressure_msl_hpa.mean(),1)))
R['site']=site
# ---------- dust
D={}
for k in SITES:
    g=trimmed(k); v=g.dust_raw_mv
    h=g.set_index('t').dust_raw_mv.resample('1h',label='right',closed='right').mean()
    e=ref[(ref.source=='EAD')&(ref.station==EAD[k])].set_index('t')
    j=pd.concat([h.rename('mv'),e.pm25,e.pm10],axis=1,join='inner').dropna()
    D[k]=dict(n=int(len(v)),floor_share=round(float((v<=315).mean()*100),1),above400=round(float((v>400).mean()*100),2),median=float(v.median()),max=float(v.max()),
      lib_zero=round(float((g.dust_ugm3==0).mean()*100),1),hours=int(len(j)),r_pm25=round(float(j.corr().loc['mv','pm25']),2) if len(j)>3 else None,
      pm25_min=float(j.pm25.min()) if len(j) else None,pm25_max=float(j.pm25.max()) if len(j) else None,pm25_mean=round(float(j.pm25.mean()),1) if len(j) else None)
R['dust']=D
# EAD over each window
R['ead']={k:{'pm25_mean':round(float(ref[(ref.source=='EAD')&(ref.station==EAD[k])&(ref.t>=W[k][0])&(ref.t<=W[k][1])].pm25.mean()),1),
             'pm10_mean':round(float(ref[(ref.source=='EAD')&(ref.station==EAD[k])&(ref.t>=W[k][0])&(ref.t<=W[k][1])].pm10.mean()),1),
             'pm25_max':float(ref[(ref.source=='EAD')&(ref.station==EAD[k])&(ref.t>=W[k][0])&(ref.t<=W[k][1])].pm25.max())} for k in SITES}
# ---------- visibility
R['vis']={st_:dict(n=int(len(g)),below10=int((g.visibility_km<10).sum()),min=float(g.visibility_km.min())) for st_,g in met.groupby('station')}
vm=P.copy(); R['vis_rh']=dict(corr_ref=round(float(np.corrcoef(vm.vis,vm.ref_RH)[0,1]),2),corr_node=round(float(np.corrcoef(vm.vis,vm.node_RH)[0,1]),2),n=int(len(vm)),
   rh_node_lowvis=round(float(vm[vm.vis<10].node_RH.mean()),1),rh_node_clear=round(float(vm[vm.vis>=10].node_RH.mean()),1),n_low=int((vm.vis<10).sum()))
# visibility vs EAD PM (hourly, matched to nearest METAR on the hour)
vv=[]
for k in SITES:
    e=ref[(ref.source=='EAD')&(ref.station==EAD[k])&(ref.t>=W[k][0])&(ref.t<=W[k][1])].set_index('t')
    m=met[(met.station==METAR[k])&(met.t>=W[k][0])&(met.t<=W[k][1])].set_index('t')
    j=pd.concat([e.pm25,e.pm10,m.visibility_km,m.rh_pct],axis=1,join='inner').dropna(); j['loc']=k; vv.append(j)
VV=pd.concat(vv); R['vis_pm']=dict(n=int(len(VV)),r_pm25=round(float(VV.corr(numeric_only=True).loc['visibility_km','pm25']),2),r_pm10=round(float(VV.corr(numeric_only=True).loc['visibility_km','pm10']),2),r_rh=round(float(VV.corr(numeric_only=True).loc['visibility_km','rh_pct']),2))
# 30 Nov event
ev=trimmed('Khalifa City A').set_index('t').loc['2026-11-30 03:00':'2026-11-30 10:30']
R['event30']=dict(rh_max=round(ev.rh_pct.max(),1),T_min=round(ev.temp_c.min(),1),td_dep_min=round((ev.temp_c-ev.dewpoint_c).min(),1))
# ---------- survey
s=pd.read_csv('survey_responses.csv'); cols=s.columns
S={'n':len(s)}
for i,key in [(2,'freq'),(4,'Tacc'),(5,'RHacc'),(6,'delay'),(7,'conf_cal'),(8,'conf_ver'),(9,'ease'),(10,'use'),(11,'trust')]:
    S[key]=s[cols[i]].astype(str).value_counts().to_dict()
for i,key in [(7,'conf_cal'),(8,'conf_ver'),(9,'ease')]:
    S[key+'_median']=float(s[cols[i]].median()); S[key+'_mean']=round(float(s[cols[i]].mean()),2); S[key+'_top2']=int((s[cols[i]]>=4).sum())
var=s[cols[3]].dropna().str.split(';').explode().str.strip().value_counts(); S['vars']=var.to_dict()
S['comments']=int(s[cols[12]].dropna().astype(str).str.strip().str.lower().isin(['no','.','none']).__invert__().sum())
S['first']=str(s[cols[0]].iloc[0]); S['last']=str(s[cols[0]].iloc[-1])
R['survey']=S
json.dump(R,open('results.json','w'),indent=1,default=str)

# ================= FIGURES =================
def save(f,name): f.savefig(f'fig/{name}.png',bbox_inches='tight',facecolor='white'); plt.close(f)
# Fig A: reliability
f,ax=plt.subplots(1,2,figsize=(6.4,2.6))
r=rel[rel.location!='Bench test']; y=np.arange(len(r))
ax[0].barh(y,r.loss_pct,color=[COL[k] for k in r.location]); ax[0].set_yticks(y,r.location); ax[0].invert_yaxis(); ax[0].set_xlabel('Readings lost (%)'); ax[0].set_title('Packet loss by site')
for i,(v,rc,ex) in enumerate(zip(r.loss_pct,r.received,r.expected)): ax[0].text(v+0.01,i,f'{rc:,}/{ex:,}',va='center',fontsize=7.5)
ax[0].set_xlim(0,0.75)
ax[1].barh(y,r.rssi_med+100,left=-100,color=[COL[k] for k in r.location]); ax[1].set_yticks(y,['']*len(y)); ax[1].invert_yaxis(); ax[1].set_xlabel('Median Wi-Fi signal (dBm)'); ax[1].set_title('Signal strength at the node')
ax[1].set_xlim(-100,-40)
for i,v in enumerate(r.rssi_med): ax[1].text(v+1,i,f'{v:.0f} dBm',va='center',fontsize=7.5)
save(f,'fig_reliability')
# Fig B: temperature time series
f,axs=plt.subplots(2,2,figsize=(6.6,4.6))
for ax,k in zip(axs.flat,SITES):
    g=trimmed(k).set_index('t').temp_c.resample('5min').mean()
    m=met[(met.station==METAR[k])&(met.t>=g.index.min())&(met.t<=g.index.max())]
    ax.plot(g.index,g.values,color=COL[k],lw=1,label='Node (SHT31)')
    ax.step(m.t,m.temp_c,where='mid',color='black',lw=0.9,label=f'{METAR[k]} METAR')
    ax.set_title(k); ax.set_ylabel('°C'); ax.xaxis.set_major_formatter(mdates.DateFormatter('%d %b\n%H:%M',tz=g.index.tz)); ax.xaxis.set_major_locator(mdates.AutoDateLocator(maxticks=4)); ax.legend(fontsize=7,frameon=False)
f.tight_layout(); save(f,'fig_temp_series')
# Fig C: scatter
f,axs=plt.subplots(1,3,figsize=(6.8,2.5))
for ax,(v,lab) in zip(axs,[('T','Temperature (°C)'),('RH','Relative humidity (%)'),('P','Sea-level pressure (hPa)')]):
    rc,nc=V[v]
    for k,g in P.groupby('location',sort=False): ax.scatter(g[rc],g[nc],s=7,alpha=.7,color=COL[k],label=k,lw=0)
    lo=min(P[rc].min(),P[nc].min()); hi=max(P[rc].max(),P[nc].max()); ax.plot([lo,hi],[lo,hi],'k--',lw=.8)
    ax.set_xlabel('Airport (METAR)'); ax.set_ylabel('Node'); ax.set_title(lab)
axs[0].legend(fontsize=6.5,frameon=False,loc='upper left',markerscale=1.5); f.tight_layout(); save(f,'fig_scatter')
# Fig D: calibration transfer
f,axs=plt.subplots(1,3,figsize=(6.8,2.5))
for ax,(v,lab) in zip(axs,[('T','Temperature RMSE (°C)'),('RH','Humidity RMSE (%)'),('P','Pressure RMSE (hPa)')]):
    sites=list(C[v]['sites']); x=np.arange(len(sites)); w=.27
    for j,(kk,c,nm) in enumerate([('raw','#999999','Uncorrected'),('offset','#4c72b0','Offset'),('linear','#dd8452','Linear fit')]):
        ax.bar(x+(j-1)*w,[C[v]['sites'][s_][kk] for s_ in sites],w,color=c,label=nm)
    ax.set_xticks(x,[{'Khalifa City A':'Khalifa\n(fit)','Al Bahia':'Bahia','Al Bateen Airport':'Bateen\nAirport','Al Karama':'Karama'}[s_] for s_ in sites],fontsize=7); ax.set_title(lab)
axs[0].legend(fontsize=7,frameon=False); f.tight_layout(); save(f,'fig_calibration')
# Fig E: bias by hour
f,ax=plt.subplots(figsize=(6.2,2.6))
for k,g in P.groupby('location',sort=False):
    h=(g.node_T-g.ref_T).groupby(g.hour).mean(); ax.plot(h.index,h.values,'o-',ms=3,lw=1,color=COL[k],label=k)
ax.axhline(0,color='k',lw=.6); ax.set_xlabel('Hour of day (UAE time)'); ax.set_ylabel('Node − airport (°C)'); ax.set_xticks(range(0,24,3)); ax.set_title('Temperature difference by hour of day'); ax.legend(fontsize=7,frameon=False,ncol=2)
save(f,'fig_bias_hour')
# Fig F: dust
f,axs=plt.subplots(1,2,figsize=(6.8,2.6),gridspec_kw={'width_ratios':[1,1.5]})
for k in SITES:
    v=trimmed(k).dust_raw_mv.clip(upper=400); axs[0].hist(v,bins=np.arange(312,402,2),histtype='step',color=COL[k],label=k,lw=1.1)
axs[0].set_yscale('log'); axs[0].set_xlabel('Raw sensor output (mV)'); axs[0].set_ylabel('Readings (log scale)'); axs[0].set_title('Dust sensor output'); axs[0].legend(fontsize=6.5,frameon=False)
k='Al Karama'; g=trimmed(k).set_index('t').dust_raw_mv.resample('1h',label='right',closed='right').mean(); e=ref[(ref.source=='EAD')&(ref.station==EAD[k])&(ref.t>=g.index.min())&(ref.t<=g.index.max())]
axs[1].plot(g.index,g.values,color=COL[k],lw=1.1,label='Node, hourly mean (mV)'); axs[1].set_ylabel('Node output (mV)'); a2=axs[1].twinx(); a2.plot(e.t,e.pm25,'k--',lw=1,label='EAD PM2.5'); a2.set_ylabel('EAD PM2.5 (µg/m³)'); a2.spines['top'].set_visible(False)
axs[1].set_title('Al Karama: node vs EAD Khadija School'); axs[1].xaxis.set_major_formatter(mdates.DateFormatter('%d %b\n%H:%M',tz=g.index.tz)); axs[1].xaxis.set_major_locator(mdates.AutoDateLocator(maxticks=4))
h1,l1=axs[1].get_legend_handles_labels(); h2,l2=a2.get_legend_handles_labels(); axs[1].legend(h1+h2,l1+l2,fontsize=6.5,frameon=False,loc='upper right')
f.tight_layout(); save(f,'fig_dust')
# Fig G: visibility event 30 Nov
f,ax=plt.subplots(figsize=(6.4,2.6))
a,b=T('2026-11-29 22:00'),T('2026-11-30 14:00'); m=met[(met.station=='OMAA')&(met.t>=a)&(met.t<=b)]
g=trimmed('Khalifa City A').set_index('t').loc[a:b].rh_pct.resample('5min').mean()
ax.step(m.t,m.visibility_km,where='mid',color='black',lw=1.2,label='Zayed International Airport (OMAA) visibility'); ax.set_ylabel('Visibility (km)'); ax.set_ylim(0,11)
a2=ax.twinx(); a2.plot(g.index,g.values,color=COL['Khalifa City A'],lw=1.1,label='Node humidity (%)'); a2.set_ylabel('Node RH (%)'); a2.spines['top'].set_visible(False)
e=ref[(ref.source=='EAD')&(ref.station=='EAD_KhalifaCity')&(ref.t>=a)&(ref.t<=b)]; a2.plot(e.t,e.pm25/ (e.pm25.max()/100) if len(e) else [],alpha=0)
ax.xaxis.set_major_formatter(mdates.DateFormatter('%H:%M',tz=g.index.tz)); ax.xaxis.set_major_locator(mdates.HourLocator(byhour=range(0,24,2),tz=g.index.tz)); ax.set_xlabel('29–30 November 2026 (UAE time)'); ax.set_title('Morning low-visibility event, 30 November (Khalifa City A)')
h1,l1=ax.get_legend_handles_labels(); h2,l2=a2.get_legend_handles_labels(); ax.legend(h1+h2[:1],l1+l2[:1],fontsize=7,frameon=False,loc='lower left')
save(f,'fig_visibility')
# Fig H: survey
f,axs=plt.subplots(2,2,figsize=(6.6,4.4))
def hb(ax,d,order,title):
    vals=[d.get(o,0) for o in order]; y=np.arange(len(order)); ax.barh(y,vals,color='#4c72b0'); ax.set_yticks(y,order,fontsize=7.5); ax.invert_yaxis(); ax.set_title(title)
    for i,v in enumerate(vals): ax.text(v+0.4,i,str(v),va='center',fontsize=7.5)
    ax.set_xlim(0,max(vals)*1.2)
hb(axs[0,0],S['Tacc'],['±0.5 °C','±1 °C','±2 °C','±3 °C or more'],'Acceptable temperature error')
hb(axs[0,1],S['RHacc'],['±2 %','±5 %','±10 %','±15 % or more'],'Acceptable humidity error')
hb(axs[1,0],S['delay'],['Real-time (0–1 minute)','2-5 minutes','5-10 minutes','More than 10 minutes'],'Longest acceptable delay')
x=np.arange(1,6); w=.4
axs[1,1].bar(x-w/2,[S['conf_cal'].get(str(i),0) for i in x],w,label='Shows calibration info',color='#4c72b0'); axs[1,1].bar(x+w/2,[S['conf_ver'].get(str(i),0) for i in x],w,label='Shows source/verification',color='#dd8452')
axs[1,1].set_xticks(x); axs[1,1].set_xlabel('Confidence (1 = low, 5 = high)'); axs[1,1].set_title('Confidence in data'); axs[1,1].legend(fontsize=7,frameon=False)
f.tight_layout(); save(f,'fig_survey')
print(json.dumps({k:R[k] for k in ['acc_all','cal','dust','vis','vis_rh','vis_pm','event30','ead','bias_period','bmp_minus_sht','field_total_received','field_total_expected','field_hours']},indent=0,default=str)[:6000])
