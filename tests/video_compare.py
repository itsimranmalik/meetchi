import subprocess, sys
full, fixed, broken = sys.argv[1:4]
def pk(f):
    out=subprocess.run(["ffprobe","-v","error","-show_entries","packet=stream_index,pos,size","-of","csv=p=0",f],capture_output=True,text=True).stdout
    r=[]
    for l in out.split():
        x=[int(v) for v in l.split(',') if v!='']
        if len(x)==3: r.append(x)
    return r
import os
orig=pk(full); fx=pk(fixed)
streams = sorted(set(x[0] for x in orig))
vs = min(streams)
vo=[(p,s) for st,s,p in orig if st==vs]; fv=[(p,s) for st,s,p in fx if st==vs]
shift=fv[0][0]-vo[0][0]
cut = vo[0][0] + (os.path.getsize(broken) - (fv[0][0] - 16 - 0))  # rough
for st in streams:
    o=[(p,s) for t,s,p in orig if t==st]; f=[(p-shift,s) for t,s,p in fx if t==st]
    so=set(o); last=max((p+s for p,s in f), default=0)
    before=[x for x in o if x[0]+x[1] <= last]
    print("  stream %d: %d rebuilt, %d exactly right, original had %d up to that point" % (st, len(f), sum(1 for x in f if x in so), len(before)))
