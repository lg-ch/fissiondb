"""Bounded administrative schema/document queries; no vector search or facets."""
from contextlib import ExitStack
import base64
import datetime as dt
import hashlib
import hmac
import json
import sqlite3
import struct
import time

from .mapping import IndexMapping
from .query import compile_filter, _unbound_where
from . import _ordered_meta as ordered

MAX_STEPS = 2_000_000
MAX_SECONDS = 5.0
MAX_RESPONSE_BYTES = 2 * 1024**2


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def schema_fields(indexes):
    grouped = {}
    ids = [row['id'] for row in indexes]
    for row in indexes:
        for name, spec in (row['mapping'] or {}).get('fields', {}).items():
            grouped.setdefault(name, []).append((row['id'], spec))
    result = []
    for name, occurrences in sorted(grouped.items()):
        present = [key for key, _ in occurrences]
        types = sorted({spec['type'] for _, spec in occurrences})
        result.append(dict(name=name, type=types[0] if len(types)==1 else None,
            types=types, indexes=present, missing_indexes=[key for key in ids if key not in present],
            compatible=len(present)==len(ids) and len({_json(spec) for _, spec in occurrences})==1))
    return result


def mappings(catalog, pattern='*'):
    """Read small headers/mappings only: never open an index or scan documents."""
    rows = []
    for entry in catalog.resolve(pattern, maximum=256):
        mapped = (entry.path/'collection.json').is_file()
        mapping = catalog._mapping(entry) if mapped else None
        dim = mapping.dimensions if mapping else None
        encoding = None
        error = None
        try:
            if mapped:
                from ._cascade_query import read_header
                # Collections use the canonical cascade subdirectory. Only its
                # 96-byte header is read; this is format verification, not a scan.
                encoding = read_header(entry.path/'cascade')
                if encoding['dimensions'] != dim:
                    raise ValueError('Mapping and cascade dimensions differ')
            else:
                with (entry.path/'meta.txt').open() as stream:
                    tokens = stream.read(4096).split()
                dim = int(tokens[8] if len(tokens)>8 else tokens[1])
        except (OSError, ValueError, IndexError) as exc:
            encoding = None
            error = str(exc)
        rows.append(dict(id=entry.id, name=entry.name, state=entry.state,
            engine='collection' if mapped else 'legacy', dimensions=dim,
            model=mapping.model if mapping else None,
            mapping=mapping.to_dict() if mapping else None,
            encoding=encoding, encoding_verified=encoding is not None, error=error))
    return dict(index_pattern=pattern, indexes=rows, fields=schema_fields(rows),
        scope=dict(source='persisted mappings and bounded headers; no document scan',
                   legacy='Original metadata types/model are unknown', maximum_indexes=256))


def _decode_key(value, kind):
    bits = int.from_bytes(value, 'big')
    if kind == 'float64':
        raw = bits ^ (1<<63) if bits & (1<<63) else ~bits & ((1<<64)-1)
        return struct.unpack('>d', raw.to_bytes(8, 'big'))[0]
    return bits - (1<<63)


def intersect_filters(parts, mapping):
    """AND clauses without replacing an earlier chip/operator or losing int64."""
    clean = [mapping.validate_where(part) for part in parts]
    fields = set().union(*(part.keys() for part in clean))
    result = {}
    for field in fields:
        conditions = [part[field] for part in clean if field in part]
        kind = mapping.fields[field].type
        if kind in ordered.KINDS:
            lo = hi = None
            li = ui = False
            for condition in conditions:
                low, low_inclusive, high, high_inclusive = ordered.bounds(condition, kind)
                if low is not None:
                    if lo is None or low > lo: lo, li = low, low_inclusive
                    elif low == lo: li = li and low_inclusive
                if high is not None:
                    if hi is None or high < hi: hi, ui = high, high_inclusive
                    elif high == hi: ui = ui and high_inclusive
            merged = {}
            if lo is not None: merged['gte' if li else 'gt'] = _decode_key(lo, kind)
            if hi is not None: merged['lte' if ui else 'lt'] = _decode_key(hi, kind)
            result[field] = merged
        else:
            allowed = None
            for condition in conditions:
                if 'exists' in condition: continue
                values = [condition['eq']] if 'eq' in condition else condition['in']
                allowed = values if allowed is None else [value for value in allowed if value in values]
            result[field] = {'exists':True} if allowed is None else {'in':allowed}
    return mapping.validate_where(result)


def filter_source(where):
    """Serialize the normalized conjunction as the same bounded public DSL."""
    operators = {'eq':'=','gt':'>','gte':'>=','lt':'<','lte':'<='}
    clauses = []
    for field,conditions in sorted(where.items()):
        if not conditions or conditions == {'exists':True}:
            clauses.append('EXISTS('+field+')')
        else:
            for op,value in sorted(conditions.items()):
                if op == 'in':
                    clauses.append(field+' IN ('+', '.join(_json(v) for v in value)+')')
                else:
                    clauses.append(field+' '+operators[op]+' '+_json(value))
    result = ' AND '.join(clauses)
    # Reserve space for FROM/SEARCH/LIMIT when Discover transfers this fragment
    # to the Console. No values are rounded, dropped or rewritten as parameters.
    if len(result.encode())>15*1024:
        raise ValueError('Combined filter exceeds the 15 KiB normalized DSL budget')
    return result


def _parts(request, decode_json):
    parameters = request.get('parameters', {})
    if 'parameters_json' in request:
        if 'parameters' in request: raise ValueError('Use parameters or parameters_json, not both')
        if not isinstance(request['parameters_json'], str): raise ValueError('parameters_json must be a string')
        parameters = decode_json(request['parameters_json'])
    raw = compile_filter(request.get('filter', ''), parameters)
    parts = [raw]
    chips = request.get('filters', [])
    if not isinstance(chips, list) or len(chips)>64:
        raise ValueError('filters must be an array of at most 64 chips')
    for chip in chips:
        if not isinstance(chip, dict) or set(chip)!={'field','op','value_json'}:
            raise ValueError('A filter chip needs field, op and value_json')
        if not isinstance(chip['value_json'], str) or len(chip['value_json'].encode())>16*1024:
            raise ValueError('Filter value_json must contain at most 16 KiB')
        if chip['op'] not in ('eq','gt','gte','lt','lte','in','exists'):
            raise ValueError('Unsupported filter chip operator')
        parts.append(_unbound_where({chip['field']:{chip['op']:decode_json(chip['value_json'])}}))
    if sum(len(condition) for part in parts for condition in part.values())>64:
        raise ValueError('At most 64 combined predicates are supported')
    if len(set().union(*(part.keys() for part in parts)))>32:
        raise ValueError('At most 32 filter fields are supported')
    return parts


def _encode_cursor(secret, scope, position, start):
    raw = _json(dict(v=1, scope=scope, position=position, start=start,
                     expires=int(time.time())+3600)).encode()
    payload = base64.urlsafe_b64encode(raw).decode().rstrip('=')
    return payload+'.'+hmac.new(secret,payload.encode(),hashlib.sha256).hexdigest()


def _decode_cursor(secret, token, scope, count):
    if not isinstance(token,str) or len(token)>2048: raise ValueError('Invalid document cursor')
    try:
        payload, signature = token.split('.')
        expected = hmac.new(secret,payload.encode(),hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature,expected): raise ValueError('Invalid document cursor signature')
        data = json.loads(base64.b64decode(payload+'='*(-len(payload)%4), altchars=b'-_', validate=True))
        if (set(data)!={'v','scope','position','start','expires'} or data['v']!=1
                or data['scope']!=scope or type(data['expires']) is not int or data['expires']<time.time()
                or type(data['position']) is not int or not 0<=data['position']<count
                or type(data['start']) is not int or not 0<=data['start']<=2**32-2):
            raise ValueError('Document cursor expired or its query/catalog changed; restart from the first page')
        return data['position'], data['start']
    except (ValueError, TypeError, KeyError, UnicodeError) as exc:
        raise ValueError('Invalid or stale document cursor; restart from the first page') from exc


class _Budget:
    def __init__(self):
        self.steps = 0
        self.deadline = time.monotonic()+MAX_SECONDS

    def progress(self):
        self.steps += 1000
        return int(self.steps>=MAX_STEPS or time.monotonic()>self.deadline)


def _row(entry, row, mapping):
    metadata = row['metadata']
    values = {name:_json(value) for name,value in metadata.items()}
    typed = False
    if mapping:
        typed = {}
        for name,value in metadata.items():
            kind = mapping.fields[name].type
            display = values[name]
            if kind == 'timestamp':
                try: display = (ordered.EPOCH+dt.timedelta(microseconds=value)).isoformat(timespec='microseconds')
                except OverflowError: display = str(value)+' µs UTC'
            typed[name] = dict(type=kind, value_json=values[name], display=display[:256])
    result = dict(index=entry.name, index_id=entry.id, id=row['id'], metadata=metadata,
                  typed_metadata=typed, filter_values=values)
    if 'text' in row:
        result.update(text=row['text'][:16384], text_truncated=len(row['text'])>16384)
    return result


def documents(catalog, request, decode_json):
    if not isinstance(request,dict) or set(request)-{
            'index_pattern','filter','parameters','parameters_json','filters','cursor','limit'}:
        raise ValueError('Unknown document query option')
    parts = _parts(request,decode_json)
    pattern = request.get('index_pattern','*')
    entries = catalog.resolve(pattern)
    if not entries: raise ValueError('Pattern matches no indexes')
    if len({e.name for e in entries})!=len(entries): raise ValueError('Selected indexes have duplicate names')
    limit = request.get('limit',50)
    if type(limit) is not int or not 1<=limit<=200: raise ValueError('limit must be in [1,200]')
    if not catalog.search_slots.acquire(False): raise BlockingIOError('Search capacity exhausted; retry later')
    started = time.perf_counter()
    try:
        with ExitStack() as stack:
            names = [(e.id,e.name) for e in entries]
            for entry in sorted(entries,key=lambda e:e.id):
                if not entry.index or entry.state!='loaded': raise ValueError('Load every selected index before browsing documents')
                if not entry.guard.acquire(blocking=False):
                    raise BlockingIOError('Selected index is busy; retry document browsing after the active operation')
                stack.callback(entry.guard.release)
                if not entry.index or entry.state!='loaded': raise ValueError('Load every selected index before browsing documents')
            with catalog.lock:
                if any(catalog.entries.get(e.id) is not e for e in entries) or names!=[(e.id,e.name) for e in entries]:
                    raise ValueError('Catalog changed; restart the document query')
            is_mapped = [(e.path/'collection.json').is_file() for e in entries]
            if not all(is_mapped) and len(entries)!=1:
                raise ValueError('Legacy document browsing supports one index; do not mix engines')
            mappings_ = [e.index.mapping if mapped else None for e,mapped in zip(entries,is_mapped)]
            fields = set().union(*(part.keys() for part in parts))
            if all(is_mapped):
                for field in fields:
                    specs = [m.fields.get(field) for m in mappings_]
                    if None in specs or len({spec.type for spec in specs})!=1:
                        raise ValueError('Missing or incompatible filter field across indexes: '+field)
            else:
                # Native tags do not retain JSON types. Only explicit string
                # equality/IN/existence can be interpreted without guessing.
                for part in parts:
                    for conditions in part.values():
                        if set(conditions)-{'eq','in','exists'}:
                            raise ValueError('Legacy tags support string equality, IN and EXISTS; typed ranges require a mapping')
                mappings_ = [IndexMapping(1,'legacy-tag-validation',{field:'keyword' for field in fields})]
            predicates = [intersect_filters(parts,mapping) for mapping in mappings_]
            if any(predicate!=predicates[0] for predicate in predicates[1:]):
                raise ValueError('Indexes normalize this filter differently')
            canonical_filter = filter_source(predicates[0])
            identity = [[e.id,e.name,str(e.path),id(e.index),m.to_dict()] for e,m in zip(entries,mappings_)]
            scope_hash = hashlib.sha256(_json([pattern,identity,predicates,limit]).encode()).hexdigest()
            position,start = (0,0) if request.get('cursor') is None else _decode_cursor(
                catalog.document_cursor_secret,request['cursor'],scope_hash,len(entries))
            budget = _Budget()
            rows, byte_count, next_position = [], 0, None
            while position<len(entries) and len(rows)<limit:
                entry,where = entries[position],predicates[position]
                if not is_mapped[position]:
                    from serve_anchors import native_where
                    where = {field:(condition['in'] if 'in' in condition else condition)
                             for field,condition in where.items()}
                    page = entry.index.documents(start_id=start,limit=limit-len(rows),where=native_where(where))
                    for row in page['rows']:
                        item = _row(entry,row,None)
                        size = len(_json(item).encode())
                        if byte_count+size>MAX_RESPONSE_BYTES:
                            if not rows: raise ValueError('Document exceeds the Discover response byte budget')
                            next_position=(position,row['id']);break
                        rows.append(item);byte_count+=size
                    else:
                        if page['has_more']: next_position=(position,page['next_cursor'])
                    break
                mapping = mappings_[position]
                with entry.index.text._lease() as connection:
                    connection.set_progress_handler(budget.progress,1000)
                    try:
                        suffix,args = entry.index.text._where(where)
                        cursor = connection.execute('SELECT rowid,body FROM documents AS postings WHERE rowid>=?'+
                            suffix+' ORDER BY rowid LIMIT ?',[start,*args,limit-len(rows)+1])
                        while True:
                            row = cursor.fetchone()
                            if row is None: break
                            if len(rows)==limit:
                                next_position=(position,row[0]);break
                            item = _row(entry,dict(id=row[0],text=row[1],
                                metadata=entry.index._metadata(connection,row[0])),mapping)
                            size = len(_json(item).encode())
                            if byte_count+size>MAX_RESPONSE_BYTES:
                                if not rows: raise ValueError('Document exceeds the Discover response byte budget')
                                next_position=(position,row[0]);break
                            rows.append(item);byte_count+=size
                        cursor.close()
                    except sqlite3.OperationalError as exc:
                        if str(exc)=='interrupted':
                            raise TimeoutError('Discover query exceeded its bounded SQLite work/time budget; narrow the index pattern or filter') from exc
                        raise
                    finally:
                        connection.set_progress_handler(None,0)
                if next_position is not None: break
                position+=1;start=0
                if len(rows)==limit and position<len(entries): next_position=(position,0)
            next_cursor = None if next_position is None else _encode_cursor(
                catalog.document_cursor_secret,scope_hash,*next_position)
            catalog_rows = [dict(id=e.id,mapping=m.to_dict() if mapped else None)
                            for e,m,mapped in zip(entries,mappings_,is_mapped)]
            field_rows = schema_fields(catalog_rows)
            if not all(is_mapped):
                field_rows = [dict(name=name,type='legacy_tag',types=['legacy_tag'],indexes=[entries[0].id],
                    compatible=True,missing_indexes=[]) for name in sorted({k for row in rows for k in row['metadata']})]
            result = dict(rows=rows,next_cursor=next_cursor,fields=field_rows,canonical_filter=canonical_filter,
                wall_ms=(time.perf_counter()-started)*1000,
                scope=dict(index_pattern=pattern,indexes=[dict(id=e.id,name=e.name) for e in entries],
                    order='index_name,id',snapshot='per_page; publications between pages may change results',
                    maximum_rows=200,maximum_response_bytes=MAX_RESPONSE_BYTES,sqlite_step_budget=MAX_STEPS,
                    sqlite_time_budget_seconds=MAX_SECONDS,counts_computed=False,
                    legacy=not all(is_mapped),legacy_note=None if all(is_mapped) else
                    'Native tag pages only; original types unknown; tag traversal cost depends on vocabulary size'))
            # Account for the HTTP serializer's ASCII escaping, schema and
            # envelope as well as row payloads. Removed rows are resumed, never
            # skipped; no global page offsets or server-side cursor map exist.
            positions = {entry.id:i for i,entry in enumerate(entries)}
            while len(json.dumps(result,allow_nan=False).encode())>MAX_RESPONSE_BYTES:
                if len(rows)<=1:
                    raise ValueError('Document/schema exceeds the Discover response byte budget; narrow the index pattern')
                removed = rows.pop()
                result['next_cursor'] = _encode_cursor(catalog.document_cursor_secret,scope_hash,
                    positions[removed['index_id']],removed['id'])
            return result
    finally:
        catalog.search_slots.release()
