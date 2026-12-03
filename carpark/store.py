"""Transactional command ledger and versioned entity storage."""
import json
import sqlite3


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


class Refusal(Exception):
    def __init__(self, reason, detail=None):
        self.reason, self.detail = reason, detail


def require(condition, reason, detail=None):
    if not condition:
        raise Refusal(reason, detail)


class Store:
    def __init__(self, path, failpoint=None):
        self.db = sqlite3.connect(path, timeout=.15, isolation_level=None)
        self.db.execute('PRAGMA foreign_keys=ON')
        self.failpoint = failpoint or (lambda point: None)

    def init(self):
        self.db.executescript('''
        BEGIN IMMEDIATE;
        CREATE TABLE IF NOT EXISTS schema_version(version INTEGER PRIMARY KEY CHECK(version=1));
        INSERT OR IGNORE INTO schema_version VALUES(1);
        CREATE TABLE IF NOT EXISTS entity(key TEXT PRIMARY KEY, version INTEGER NOT NULL, data TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS command(seq INTEGER PRIMARY KEY, id TEXT UNIQUE NOT NULL,
            request TEXT NOT NULL, result TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS fact(seq INTEGER REFERENCES command(seq), key TEXT,
            version INTEGER, data TEXT, PRIMARY KEY(seq,key));
        CREATE TABLE IF NOT EXISTS occupancy(node TEXT PRIMARY KEY REFERENCES entity(key),
            pallet TEXT UNIQUE NOT NULL REFERENCES entity(key));
        CREATE TABLE IF NOT EXISTS binding(vehicle TEXT PRIMARY KEY REFERENCES entity(key),
            pallet TEXT UNIQUE NOT NULL REFERENCES entity(key));
        CREATE TABLE IF NOT EXISTS commitment(resource TEXT PRIMARY KEY, plan TEXT NOT NULL REFERENCES entity(key));
        COMMIT;
        ''')

    def state(self, cutoff=None):
        if cutoff is None:
            rows = self.db.execute('SELECT key, version, data FROM entity ORDER BY key')
        else:
            rows = self.db.execute('''SELECT f.key,f.version,f.data FROM fact f JOIN
                (SELECT key,max(seq) seq FROM fact WHERE seq<=? GROUP BY key) h USING(key,seq)
                ORDER BY key''', (cutoff,))
        return {k: dict(json.loads(d), version=v) for k,v,d in rows if d is not None}

    def execute(self, group, action, request):
        from . import bay, dispatch, machine, pallet
        try:
            assert isinstance(request, dict)
            for key in ('id', 'actor'):
                assert isinstance(request[key], str) and request[key].strip()
            assert type(request['time']) is int and request['time'] >= 0
            assert isinstance(request['expected'], dict)
            assert all(type(v) is int and v >= 0 for v in request['expected'].values())
            assert isinstance(request.get('data', {}), dict)
            raw = encode([group, action, request])
        except (AssertionError, KeyError, ValueError, TypeError):
            return {'status': 'input_error', 'reason': 'INVALID_ENVELOPE'}
        try:
            self.db.execute('BEGIN IMMEDIATE')
            previous = self.db.execute('SELECT request,result FROM command WHERE id=?', (request['id'],)).fetchone()
            if previous:
                self.db.rollback()
                return json.loads(previous[1]) if previous[0] == raw else {'status':'rejected','reason':'COMMAND_ID_CONFLICT'}
            before = self.state()
            ctx = Context(before, request)
            seq = self.db.execute('SELECT coalesce(max(seq),0)+1 FROM command').fetchone()[0]
            changes = {}
            try:
                data = request.get('data', {})
                receipt = data.get('receipt') if action in {'arrive','collect','complete-test'} else None
                if receipt is not None:
                    require(isinstance(receipt,str) and receipt.strip(), 'INVALID_RECEIPT')
                receipt_key = f'receipt:{receipt}'
                signature = [group, action, data]
                old = before.get(receipt_key) if receipt is not None else None
                if old:
                    require(old['signature'] == signature, 'RECEIPT_CONFLICT')
                    result = old['result']
                else:
                    ctx.check_expected()
                    modules = {'bay':bay, 'machine':machine, 'pallet':pallet}
                    module = dispatch if group == 'pallet' and action in dispatch.ACTIONS else modules[group]
                    handler = getattr(module, action.replace('-', '_'), None)
                    require(action in module.ACTIONS and handler is not None, 'UNKNOWN_ACTION')
                    output = handler(ctx, **data)
                    changes = ctx.changes()
                    result = {'status':'accepted', 'seq':seq, 'reason':'OK', 'data':output,
                              'versions':{k: v['version'] if v else 0 for k,v in changes.items()}}
                    if receipt is not None:
                        ctx.put(receipt_key, signature=signature, result=result)
                        changes = ctx.changes()
            except Refusal as exc:
                result = {'status':'rejected','seq':seq,'reason':exc.reason,'detail':exc.detail,
                          'versions':{k:before.get(k,{}).get('version',0) for k in ctx.touched}}
                changes = {}
            except (TypeError, ValueError, KeyError, AttributeError, IndexError):
                result = {'status':'input_error', 'seq':seq, 'reason':'INVALID_DATA'}
                changes = {}
            self.db.execute('INSERT INTO command VALUES(?,?,?,?)', (seq,request['id'],raw,encode(result)))
            if changes:
                self.apply(seq, changes, ctx.items)
            self.db.commit()
            return result
        except sqlite3.OperationalError as exc:
            self.db.rollback()
            if getattr(exc, 'sqlite_errorcode', 0) & 255 in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                return {'status':'retry','reason':'LOCK_BUSY'}
            raise
        except BaseException:
            self.db.rollback()
            raise

    def apply(self, seq, changes, items):
        for table in ('occupancy','binding','commitment'):
            self.db.execute(f'DELETE FROM {table}')
        arrival = any(k.startswith('cycle:') for k in changes)
        ordered = sorted(changes, key=lambda key: (not key.startswith('pallet:'),key))
        for k in ordered:
            v = changes[k]
            if v is None:
                self.db.execute('DELETE FROM entity WHERE key=?',(k,))
                version, data = None, None
            else:
                version = v['version']
                data = encode({a:b for a,b in v.items() if a != 'version'})
                self.db.execute('INSERT OR REPLACE INTO entity VALUES(?,?,?)',(k,version,data))
            self.db.execute('INSERT INTO fact VALUES(?,?,?,?)',(seq,k,version,data))
            if arrival and k.startswith('pallet:'):
                self.failpoint('after_position_before_cycle')
        for k,v in items.items():
            if k.startswith('pallet:'):
                if v['position'] is not None:
                    self.db.execute('INSERT INTO occupancy VALUES(?,?)',('node:'+v['position'],k))
                if v['vehicle'] is not None:
                    self.db.execute('INSERT INTO binding VALUES(?,?)',('vehicle:'+v['vehicle'],k))
            if k.startswith('lock:'):
                self.db.execute('INSERT INTO commitment VALUES(?,?)',(k[5:],'plan:'+v['plan']))


class Context:
    def __init__(self, before, request):
        from copy import deepcopy
        self.before, self.items = before, deepcopy(before)
        self.id, self.actor, self.time = (request[k] for k in ('id','actor','time'))
        self.expected = request['expected']
        self.touched = set(self.expected)

    def check_expected(self):
        for k,v in self.expected.items():
            require(self.before.get(k,{}).get('version',0) == v, 'STALE_VERSION', k)

    def get(self, key):
        self.touched.add(key)
        require(key in self.items,'NOT_FOUND',key)
        return self.items[key]

    def put(self, key, **fields):
        fields.pop('version', None)
        self.touched.add(key)
        self.items[key] = dict(fields, version=self.before.get(key,{}).get('version',0)+1)
        return self.items[key]

    def update(self, key, **fields):
        return self.put(key, **(self.get(key) | fields))

    def create(self, key, **fields):
        require(key not in self.items,'ALREADY_EXISTS',key)
        return self.put(key, **fields)

    def changes(self):
        return {k:self.items.get(k) for k in sorted(self.before.keys() | self.items.keys())
                if self.before.get(k) != self.items.get(k)}

    def group(self, prefix):
        return {k.split(':',1)[1]:v for k,v in self.items.items() if k.startswith(prefix+':')}

    def evidence(self, **fields):
        return dict(fields, actor=self.actor, time=self.time, evidence=self.id)
