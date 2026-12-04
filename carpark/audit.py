"""Historical projection and reconciliation."""
import json

GROUPS={
    'pallet':{'node','config','pallet','vehicle','plan','instruction','lock','load','batch',
              'grade-evidence'},
    'bay':{'bay','session'},
    'machine':{'machine','component','fault','interruption','order','trial','cycle','test',
               'grade-evidence'},
}


def show(store,group=None,cutoff=None):
    db=store.db
    own_snapshot=not db.in_transaction
    if own_snapshot:
        db.execute('BEGIN')
    try:
        return _show(store,group,cutoff)
    finally:
        if own_snapshot:
            db.rollback()


def _show(store,group,cutoff):
    state=store.state(cutoff)
    entities={k:v.copy() for k,v in state.items() if group is None or k.split(':')[0] in GROUPS[group]}
    for k,v in entities.items():
        if k.startswith('vehicle:'):
            board=next((p for p,b in state.items() if p.startswith('pallet:') and b['vehicle']==k[8:]),None)
            v.update(board=board[7:] if board else None,
                     position=(state[board]['position'] or 'unknown') if board else 'outside',
                     unknown=state[board]['unknown'] if board else None)
    seq=store.db.execute('SELECT coalesce(max(seq),0) FROM command WHERE seq<=coalesce(?,seq)',(cutoff,)).fetchone()[0]
    return {'schema':1,'seq':seq,'entities':entities}


def reconcile(store,cutoff=None):
    db=store.db
    db.execute('BEGIN')
    try:
        result=show(store,cutoff=cutoff)
        seq=result['seq']; replay={}; sources={}
        for n,k,v,raw in db.execute('SELECT seq,key,version,data FROM fact WHERE seq<=? ORDER BY seq,key',(seq,)):
            sources[k]=n
            if raw is None:
                replay.pop(k,None)
            else:
                replay[k]=dict(json.loads(raw),version=v)
        comparisons=[('',store.state(cutoff),replay)]
        if cutoff is None:
            indexes={'occupancy':{},'binding':{},'commitment':{}}
            for key,value in replay.items():
                if key.startswith('pallet:'):
                    if value['position'] is not None:
                        indexes['occupancy']['node:'+value['position']]=key
                    if value['vehicle'] is not None:
                        indexes['binding']['vehicle:'+value['vehicle']]=key
                if key.startswith('lock:'):
                    indexes['commitment'][key[5:]]='plan:'+value['plan']
            comparisons.extend((table+'/',dict(db.execute(f'SELECT * FROM {table}')),expected)
                               for table,expected in indexes.items())
        differences=[]
        for prefix,actual,expected in comparisons:
            for k in sorted(actual.keys()|expected.keys()):
                a,b=actual.get(k),expected.get(k)
                if a!=b:
                    differences.append({'entity':prefix+k,'actual':a,'replayed':b,
                                        'source_seq':sources.get(k if not prefix else b)})
        result.update(ok=not differences,differences=differences,sources=sources)
        return result
    finally:
        db.rollback()


def history(store,cutoff=None):
    rows=store.db.execute('SELECT seq,request,result FROM command WHERE seq<=coalesce(?,seq) ORDER BY seq',(cutoff,))
    return {'commands':[dict(seq=seq,request=json.loads(req),result=json.loads(res)) for seq,req,res in rows]}
