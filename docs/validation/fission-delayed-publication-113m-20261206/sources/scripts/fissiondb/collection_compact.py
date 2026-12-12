"""Explicit offline consolidation into a new mapped collection.

Preserves document IDs, exact vector bytes, text/metadata, revisions and operation
receipts. Never replaces the source. Frozen assignments are rebuilt, so recall
at a truncated routing budget must be measured again before deployment.
"""
from contextlib import closing
from pathlib import Path
import ctypes as C
import fcntl
import math
import mmap
import os
import shutil
import sqlite3
import struct
import subprocess
import sys
import time

from .collection import _member, _save
from .collection_backup import offline, _inventory, _destination
from .backup import _sync_directory
from .mapping import IndexMapping
from .native import library_path
from .cascade import CascadeIndex
from .text import TextIndex, _integer
from .live_hybrid import LiveHybridIndex, _json


def _write_gap(stream, value, count):
    while count:
        rows = min(count, max(1, 1024*1024//len(value)))
        stream.write(value*rows)
        count -= rows


def _sync(stream):
    stream.flush(); os.fsync(stream.fileno())


def _export_vectors(db, root, manifest, output, dense, ids, dim, rows, active):
    old = _member(root, manifest['base'])
    row_bytes = dim*2
    dummy = b'\x00\x3c' + bytes(row_bytes-2)  # finite unit vector, never searchable
    with old.open('rb') as original, output.open('xb') as dest, dense.open('xb') as packed_base, ids.open('xb') as mapping:
        head = original.read(8)
        if len(head) != 8:
            raise OSError('Truncated source vector header')
        old_rows, old_dim = struct.unpack('<II', head)
        if old_dim != dim or old.stat().st_size != 8+old_rows*row_bytes:
            raise OSError('Source vector dimensions/size differ')
        dest.write(struct.pack('<II', rows, dim))
        packed_base.write(struct.pack('<II', active, dim))
        position = 0
        for doc, packed in db.execute('SELECT d.id,v.vector FROM documents AS d LEFT JOIN live_vectors AS v '
                                      'ON v.doc_id=d.id ORDER BY d.id'):
            if doc < position or doc >= rows:
                raise OSError('Published document ID is invalid')
            _write_gap(dest, dummy, doc-position)
            if packed is None:
                if doc >= old_rows:
                    raise OSError('Published document has no vector')
                original.seek(8+doc*row_bytes)
                packed = original.read(row_bytes)
            if len(packed) != row_bytes:
                raise OSError('Published vector width differs from mapping')
            # Refuse a corrupted published value before invoking the builder.
            import numpy as np
            values = np.frombuffer(packed,dtype='<f2')
            if not np.isfinite(values).all() or not np.any(values):
                raise ValueError('Published vectors must be finite and nonzero')
            dest.write(packed); packed_base.write(packed)
            mapping.write(struct.pack('<I',doc)); position = doc+1
        if position != rows:
            raise OSError('Published IDs changed during export')
        _sync(dest); _sync(packed_base); _sync(mapping)


def _native_build(base, index, anchors, threads, log):
    index.mkdir()
    env = dict(os.environ, OMP_NUM_THREADS=str(threads), OPENBLAS_NUM_THREADS='1')
    with log.open('xb') as output:
        done = subprocess.run([sys.executable, '-m', 'fissiondb.collection_compact',
            '_build', str(base), str(index), str(anchors)], env=env,
            stdout=output, stderr=subprocess.STDOUT)
        _sync(output)
    if done.returncode:
        raise OSError(f'Native frozen build failed ({done.returncode}); inspect {log}')


def _restore_assignment_ids(index, mapping, rows, active):
    """Translate builder-local IDs in bounded chunks, preserving native cells."""
    import numpy as np
    fields = (index/'meta.txt').read_text().split()
    stride = 4+int(fields[7])*int(fields[3])//8
    temporary = index/'blocks.original-ids'
    with mapping.open('rb') as map_file, (index/'blocks.bin').open('rb') as source, temporary.open('xb') as dest:
        with mmap.mmap(map_file.fileno(), 0, access=mmap.ACCESS_READ) as mapped:
            original_ids = np.frombuffer(mapped,dtype='<u4')
            try:
                if len(original_ids) != active:
                    raise OSError('Dense document mapping length differs')
                while raw := source.read(stride*16384):
                    if len(raw) % stride:
                        raise OSError('Truncated rebuilt assignment')
                    mutable = bytearray(raw)
                    ids = np.ndarray((len(raw)//stride,),dtype='<u4',buffer=mutable,strides=(stride,))
                    if len(ids) and int(ids.max()) >= active:
                        raise OSError('Rebuilt assignment ID out of range')
                    ids[:] = original_ids[ids]
                    dest.write(mutable)
                    if hasattr(mapped,'madvise'):
                        mapped.madvise(mmap.MADV_DONTNEED)
                _sync(dest)
            finally:
                del original_ids
    os.replace(temporary,index/'blocks.bin')
    fields[5] = str(rows)
    with (index/'meta.txt').open('w') as out:
        out.write(' '.join(fields)+'\n'); _sync(out)
    _sync_directory(index)


def _category_values(db, name, kind, byte_budget):
    prefix = name+'='
    rows = db.execute('SELECT DISTINCT key FROM metadata WHERE key>=? AND key<? ORDER BY key LIMIT 100001',
                      (prefix,name+'>'))
    result, used = [], 2
    for (key,) in rows:
        if len(result) >= 100000:
            raise ValueError('Compaction category dictionary exceeds 100,000 values: '+name)
        value = key[len(prefix):]
        if kind == 'boolean':
            if value not in ('true','false'):
                raise ValueError('Invalid stored boolean: '+name)
            value = value == 'true'
        used += len(_json([value,len(result)]).encode()) + int(bool(result))
        if used > byte_budget:
            raise ValueError('Compaction category dictionaries exceed 32 MiB')
        result.append(value)
    return result


def _columns(db, target, mapping, vector, rows):
    """Stream scalar columns one field at a time, with exact ordered decoding."""
    from ._cascade_ranges import kind_id
    directory = target/'columns'; directory.mkdir()
    columns, category_maps = {}, {}
    dictionary_bytes = 0
    for name, field in mapping.fields.items():
        if field.type == 'text':
            continue
        path = directory/(name+'.bin')
        raw, valid = directory/('.'+name+'.raw'), directory/('.'+name+'.valid')
        category = field.type in ('keyword','boolean')
        values = _category_values(db,name,field.type,32*1024**2-dictionary_bytes) if category else None
        if category:
            # None is an internal unused dictionary code when a declared field
            # has no present values. Actual missing values remain UINT32_MAX.
            pairs = list(zip(values,range(len(values)))) if values else [(None,0)]
            category_maps[name] = pairs
            dictionary_bytes += len(_json(pairs).encode())
            if dictionary_bytes > 32*1024**2:
                raise ValueError('Compaction category dictionaries exceed 32 MiB')
            lookup = dict(pairs)
            cursor = db.execute('SELECT m.doc_id,m.key FROM metadata AS m JOIN documents AS d ON d.id=m.doc_id '
                'WHERE m.key>=? AND m.key<? ORDER BY m.doc_id', (name+'=',name+'>'))
        else:
            cursor = db.execute('SELECT v.doc_id,v.key FROM ordered_values AS v JOIN documents AS d ON d.id=v.doc_id '
                                'WHERE v.field=? ORDER BY v.doc_id',(name,))
        position = 0
        with raw.open('xb') as data, valid.open('xb') as present:
            for doc, value in cursor:
                if doc < position or doc >= rows:
                    raise ValueError('Stored scalar metadata contains duplicate or invalid IDs')
                _write_gap(data,b'\xff'*4 if category else b'\0'*8,doc-position)
                _write_gap(present,b'\0',doc-position)
                if category:
                    value = value[len(name)+1:]
                    if field.type == 'boolean': value = value == 'true'
                    data.write(struct.pack('<I',lookup[value]))
                else:
                    bits = int.from_bytes(value,'big')
                    raw_bits = (bits ^ (1<<63) if bits & (1<<63) else ~bits & ((1<<64)-1)) if field.type=='float64' else bits ^ (1<<63)
                    data.write(struct.pack('<Q',raw_bits))
                present.write(b'\1'); position = doc+1
            _write_gap(data,b'\xff'*4 if category else b'\0'*8,rows-position)
            _write_gap(present,b'\0',rows-position)
            _sync(data); _sync(present)
        if category:
            rc = vector.lib.sc_category_build(vector._handle,os.fsencode(raw),os.fsencode(path),max(1,len(values)))
        else:
            rc = vector.lib.sc_range_build(vector._handle,os.fsencode(raw),os.fsencode(valid),os.fsencode(path),kind_id(field.type))
        if rc:
            raise OSError('Cannot rebuild metadata column: '+name)
        columns[name] = dict(path=str(path.relative_to(target)),type='category' if category else field.type)
        raw.unlink(); valid.unlink()
    return columns, category_maps


def compact(directory, destination, *, anchors=None, threads=1, max_sparse_ratio=4):
    """Consolidate an offline, fully published collection into a new directory.

    IDs are never remapped. Address spaces over 4096 rows whose active density
    is below 1/max_sparse_ratio are rejected before allocating a destination.
    Original f16 rows retain their ID offsets; only active rows participate in
    representative selection, residuals and assignments. Revisions, operation
    receipts and accepted/visible sequence numbers survive consolidation.

    The destination uses coordinator format 2 (older readers refuse it). Its
    bounded delta and shadow counts start at zero. A historical revision with
    base_count=-1 reserves its newly rebuilt assignments on the first mutation;
    subsequent queued mutations never reserve those same assignments twice.

    The collection must be closed and all accepted mutations published. Output
    must be a new independent directory. Its manifest is published last;
    failed partial output is retained for diagnosis and the source is unchanged.
    Provision capacity for the independent index and temporary packed vectors.
    ``threads`` controls native assignment building; residual conversion is
    single threaded. Category dictionaries are capped at 100,000 values per
    field and 32 MiB of encoded mappings in total. RAM for native construction
    depends on the chosen representative count; no whole-build 1 GiB claim is
    made. The output uses new ANN partitions: measure recall before switching.
    """
    threads = _integer(threads,1,256,'threads')
    if isinstance(max_sparse_ratio,bool) or not isinstance(max_sparse_ratio,(int,float)) or not math.isfinite(max_sparse_ratio) or not 1 <= max_sparse_ratio <= 16:
        raise ValueError('max_sparse_ratio must be between 1 and 16')
    if anchors is not None: anchors = _integer(anchors,1,1000000,'anchors')
    started = time.monotonic()
    with offline(directory) as root:
        manifest, _ = _inventory(root)
        mapping = IndexMapping.load(root/'mapping.json')
        if any(field.multi for field in mapping.fields.values()):
            raise ValueError('Compaction requires scalar metadata mappings')
        with closing(sqlite3.connect((root/'text.db').as_uri()+'?mode=ro',uri=True)) as db:
            db.execute('PRAGMA cache_size=-4096'); db.execute('PRAGMA temp_store=FILE'); db.execute('BEGIN')
            db.row_factory = sqlite3.Row
            state = db.execute('SELECT * FROM live_state WHERE id=1').fetchone()
            if state is None or not state['ready'] or state['error']:
                raise RuntimeError('Compaction requires a prepared, healthy collection')
            if state['pending'] or state['pending_bytes'] or state['accepted_seq'] != state['visible_seq']:
                raise RuntimeError('Publish all accepted mutations before offline compaction')
            active, maximum = db.execute('SELECT count(*),max(id) FROM documents').fetchone()
            rows = 0 if maximum is None else int(maximum)+1
            if rows > max(4096,active*max_sparse_ratio):
                raise ValueError('Sparse ID address space exceeds compaction limit; IDs will not be silently remapped')
            if rows > 0xffffffff:
                raise ValueError('Document IDs exceed the native vector address space')
            marker = db.execute("SELECT value FROM config WHERE key='live_hybrid_owner'").fetchone()
            if marker is None or marker[0] not in ('1','2'):
                raise ValueError('Unsupported live coordinator format')
            if LiveHybridIndex._generation(db) != state['generation']:
                raise RuntimeError('Text generation changed outside the live coordinator')
            old_columns = {name:(_member(root,col['path']),col['type']) for name,col in manifest['columns'].items()}
            with CascadeIndex.open(_member(root,manifest['cascade']),_member(root,manifest['base']),
                    expected_text_generation=manifest['base_generation'], columns=old_columns,
                    category_maps={name:dict(pairs) for name,pairs in manifest['category_maps'].items()}) as old:
                if old.dim != mapping.dimensions or _json(old.binding_fingerprint()) != state['binding']:
                    raise ValueError('Immutable binding differs from the published collection')
            chosen = min(active, 1000000, max(2, math.ceil(max(active,1)/max(64,2*mapping.dimensions)))) if anchors is None else anchors
            if active and chosen > active:
                raise ValueError('Anchor count exceeds active documents')
            estimate = rows*(4*mapping.dimensions+600+len(mapping.fields)*24) + (root/'text.db').stat().st_size*2 + 64*1024**2
            parent = Path(destination).resolve().parent
            while not parent.exists(): parent = parent.parent
            if shutil.disk_usage(parent).free < estimate:
                raise OSError('Insufficient free space for independent compaction output')
            target = _destination(root,destination)
            owner = (target/'collection.lock').open('a+b')
            fcntl.flock(owner,fcntl.LOCK_EX|fcntl.LOCK_NB)
            try:
                mapping.save(target/'mapping.json')
                base, dense, ids = target/'base.f16bin', target/'.build.f16bin', target/'.build.ids'
                _export_vectors(db,root,manifest,base,dense,ids,mapping.dimensions,rows,active)
                construction = target/'.construction'
                if rows:
                    _native_build(dense,construction,chosen,threads,target/'build.log')
                    _restore_assignment_ids(construction,ids,rows,active)
                    from .anchors import AnchorIndex
                    with AnchorIndex(construction,base) as original:
                        original.build_residual(target/'.residual')
                    residual = target/'.residual'
                else:
                    from .anchors import AnchorIndex
                    with AnchorIndex.create(construction,mapping.dimensions,auto_pack_bytes=0): pass
                    residual = construction/'residual'
                vector = CascadeIndex.from_frozen(construction,residual,base,target/'cascade',
                                                 expected_text_generation=state['generation'])
                try:
                    columns, categories = _columns(db,target,mapping,vector,rows)
                finally: vector.close()
                with closing(sqlite3.connect(target/'text.db')) as clone:
                    db.backup(clone,pages=256)
                    clone.execute('PRAGMA journal_mode=DELETE'); clone.execute('PRAGMA synchronous=FULL')
                    names = {name:(_member(target,value['path']),value['type']) for name,value in columns.items()}
                    with CascadeIndex.open(target/'cascade',base,expected_text_generation=state['generation'],
                                           columns=names,category_maps={name:dict(pairs) for name,pairs in categories.items()}) as new:
                        clone.execute('BEGIN IMMEDIATE')
                        clone.execute('DELETE FROM live_base_assignments'); clone.execute('DELETE FROM live_shadows')
                        clone.execute('DELETE FROM live_vectors')
                        batch = []
                        for row in new.iter_assignments():
                            batch.append(row)
                            if len(batch)==256:
                                clone.executemany('INSERT INTO live_base_assignments VALUES (?,?,?)',batch); batch.clear()
                        clone.executemany('INSERT INTO live_base_assignments VALUES (?,?,?)',batch)
                        absent = clone.execute('SELECT 1 FROM live_base_assignments AS a WHERE NOT EXISTS '
                            '(SELECT 1 FROM documents AS d WHERE d.id=a.doc_id) LIMIT 1').fetchone()
                        uncovered = clone.execute('SELECT 1 FROM documents AS d WHERE NOT EXISTS '
                            '(SELECT 1 FROM live_base_assignments AS a WHERE a.doc_id=d.id) LIMIT 1').fetchone()
                        if absent or uncovered: raise OSError('Rebuilt assignments do not cover exactly the active documents')
                        clone.execute("UPDATE config SET value='2' WHERE key='live_hybrid_owner'")
                        clone.execute('UPDATE live_revisions SET accepted_exists=0,base_count=-1')
                        clone.execute('UPDATE live_state SET binding=?,ready=1,accepted_delta=0,accepted_shadows=0,'
                                      'delta_vectors=0,shadow_assignments=0 WHERE id=1',(_json(new.binding_fingerprint()),))
                        clone.commit()
                new_manifest = dict(manifest, base='base.f16bin', cascade='cascade', columns=columns,
                                    category_maps=categories, base_generation=state['generation'])
                # Validate the complete coordinator before publishing a manifest
                # that would make this directory discoverable by the console.
                with TextIndex(target/'text.db',ordered_fields=mapping.ordered_fields,cache_bytes=4*1024**2,readers=1) as text:
                    with CascadeIndex.open(target/'cascade',base,expected_text_generation=state['generation'],
                         columns=names,category_maps={name:dict(pairs) for name,pairs in categories.items()}) as new:
                        with LiveHybridIndex(text,new,start_worker=False,**manifest['live_limits']) as live:
                            if not live.stats()['base_ready']: raise OSError('Compacted base did not reopen ready')
                dense.unlink(); ids.unlink()
                shutil.rmtree(construction)
                if residual.exists(): shutil.rmtree(residual)
                for parent,_,_ in os.walk(target,topdown=False): _sync_directory(parent)
                _save(target/'compaction.json',dict(format='fissiondb-compaction-v1',active_documents=active,
                    addressable_rows=rows,anchors=chosen if rows else 2,visible_seq=state['visible_seq'],
                    generation=state['generation'],seconds=time.monotonic()-started,
                    note='Offline rebuild changes ANN partitions; validate recall before switching.'))
                _save(target/'collection.json',new_manifest)
                return target
            finally:
                owner.close()


def _build_child(argv):
    if len(argv)!=3: raise ValueError('Expected base, output and anchor count')
    lib = C.CDLL(str(library_path('anchor')))
    fn = lib.cmd_anchor_build
    fn.argtypes = [C.c_int,C.POINTER(C.c_char_p)]; fn.restype = C.c_int
    args = ['fissiondb-engine','abuild',argv[0],argv[1],argv[2],'--m',str(min(2,int(argv[2]))),
            '--tqbits','1','--eps','0.2','--seed','52']
    encoded = [os.fsencode(arg) for arg in args]
    return fn(len(encoded),(C.c_char_p*len(encoded))(*encoded))


if __name__ == '__main__':
    if len(sys.argv)<2 or sys.argv[1]!='_build': raise SystemExit('Internal build worker only')
    raise SystemExit(_build_child(sys.argv[2:]))
