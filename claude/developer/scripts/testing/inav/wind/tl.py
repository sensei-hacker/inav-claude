import csv,sys,glob
for n in sys.argv[1:]:
    f=[x for x in glob.glob(n+'/*.01.csv')][0]
    rows=list(csv.DictReader(open(f)))
    keys=[k for k in rows[0] if k.strip().startswith('wind[')]
    print(n,keys,len(rows))
    t0=float(rows[0]['time (us)'])
    last=None;ch=[]
    for r in rows:
        v=tuple(float(r[k]) for k in keys)
        if v!=last: ch.append(((float(r['time (us)'])-t0)/1e6,v)); last=v
    for t,v in ch[::max(1,len(ch)//25)]: print(f"  t={t:7.1f}  wind xyz cm/s={v}")
    print("  final:",ch[-1], "n changes",len(ch))
