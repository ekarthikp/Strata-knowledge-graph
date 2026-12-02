import json,collections,statistics as st
S=json.load(open('/tmp/aosp/scores_r4r6.json'))
T={}
for l in open('/tmp/aosp/tokens.tsv'):
    p=l.split('\t')
    if len(p)>=2 and p[1].strip().isdigit(): T[p[0]]=int(p[1])
VOID={'sonnet-A-H05-r3','sonnet-A-H10-r3','sonnet-A-H06-r3','opus-B-H08-r3'}
def grp(model,arm,reps):
    return {k:v for k,v in S.items() if v['model']==model and v['arm']==arm and v['rep'] in reps and k not in VOID}
def agg(g):
    m=lambda f:st.mean(f(v,k) for k,v in g.items())
    return dict(n=len(g),score=m(lambda v,k:v['score']),wall=m(lambda v,k:v['wall_s']),read=m(lambda v,k:v['chars_read']),
                tok=st.mean(T[k] for k in g if k in T))
R13=['r1','r2','r3'];R46=['r4','r5','r6']
for model in ['sonnet','opus']:
    print(model)
    for lab,arm,reps in [('A r1-3',  'A',R13),('B r1-3','B',R13),('B r4-6','B',R46)]:
        a=agg(grp(model,arm,reps));print(f"  {lab}: n={a['n']} score {a['score']:.3f} wall {a['wall']:.0f}s read {a['read']/1000:.1f}k tok {a['tok']/1000:.1f}k")
    for r in R46:
        a=agg(grp(model,'B',[r]));print(f"   {r}: score {a['score']:.3f} wall {a['wall']:.0f} read {a['read']/1000:.1f}k tok {a['tok']/1000:.1f}k")
    print('  per-question  A(r1-3) | B(r1-3) | B(r4-6)  score / read k')
    for q in [f'H{i:02d}' for i in range(1,11)]:
        row=[]
        for arm,reps in [('A',R13),('B',R13),('B',R46)]:
            g={k:v for k,v in grp(model,arm,reps).items() if v['qid']==q}
            row.append(f"{st.mean(v['score'] for v in g.values()):.2f}/{st.mean(v['chars_read'] for v in g.values())/1000:5.1f} [{','.join(f'{v['score']:.2f}' for v in g.values())}]")
        print('  ',q,' | '.join(row))
