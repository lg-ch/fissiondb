"""Offline snapshots include queued mutations and relocate verified file bindings."""
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import fcntl
import hashlib
import json
import sqlite3
import subprocess
import sys
import threading

import numpy as np
import pytest

from fissiondb.collection import Collection
from fissiondb.collection_backup import create, restore, offline
from fissiondb.mapping import IndexMapping
from fissiondb.live_hybrid import LiveConflict


def schema(dim=128):
    return IndexMapping(dim,'backup-test-model',{'body':'text','category':'keyword',
        'revision':'int64','price':'float64','published_at':'timestamp','enabled':'boolean'})


def vec(dim=128, sign=1):
    out=np.zeros(dim,dtype='f4');out[0]=sign;return out


def doc(text='sharedtoken', category='a', revision=2**53+1):
    return dict(body=text,category=category,revision=revision,price=-1.25,
                published_at='1969-12-31T23:59:59.999999Z',enabled=False)


def hashes(directory):
    # SQLite readers may update transient WAL read marks in -shm. We still
    # verify the source database, committed WAL and every immutable payload.
    return {str(p.relative_to(directory)):hashlib.sha256(p.read_bytes()).hexdigest()
            for p in directory.rglob('*') if p.is_file() and not p.name.endswith('-shm')}


@pytest.fixture
def saved(tmp_path):
    root=tmp_path/'source'
    with Collection.create(root,schema(),start_worker=False) as c:
        first=c.upsert(10,vec(),doc(),operation_id='ten')
        c.upsert(20,vec(sign=-1),doc(category='b'),operation_id='twenty')
        c.publish()
        expected=c.search(vec(),'sharedtoken',mode='hybrid',where={'revision':{'eq':2**53+1}})[:2]
        pending=c.upsert(30,vec(),doc('pendingtoken','pending'),operation_id='pending-thirty')
        state=c.live.stats()
    return root,expected,first,pending,state


def test_snapshot_restore_rebinds_all_files_preserves_pending_and_source(tmp_path,saved):
    source,expected,first,pending,state=saved
    before=hashes(source)
    snapshot=create(source,tmp_path/'snapshot')
    assert hashes(source)==before
    record=json.loads((snapshot/'snapshot.json').read_text())
    assert record['format']=='fissiondb-collection-snapshot-v1'
    assert 'text.db' in record['files']
    assert 'mapping.json' in record['files']
    assert 'columns/published_at.bin' in record['files']
    snapshot_before=hashes(snapshot)
    target=restore(snapshot,tmp_path/'different'/'restored')
    assert (target/'collection.json').read_bytes()==(snapshot/'collection.json').read_bytes()
    assert not (target/'.collection.json.restoring').exists()
    assert hashes(snapshot)==snapshot_before
    assert hashes(source)==before
    assert (target/'base.f16bin').stat().st_ino != (source/'base.f16bin').stat().st_ino
    with Collection(target,start_worker=False,query_sessions=2) as c:
        assert c.mapping.to_dict()==schema().to_dict()
        assert c.count==2
        assert c.search(vec(),'sharedtoken',mode='hybrid',where={'revision':{'eq':2**53+1}})[:2]==expected
        assert c.live.stats()['pending']==1
        assert c.live.stats()['accepted_seq']==pending.sequence
        assert c.live.stats()['visible_seq']==state['visible_seq']
        page=c.documents(where={'category':'a'})
        assert page['rows'][0]['metadata']==dict(category='a',revision=2**53+1,
            price=-1.25,published_at=-1,enabled=False)
        replay=c.upsert(10,vec(),doc(),operation_id='ten')
        assert replay.sequence==first.sequence
        assert c.publish()==pending.sequence
        assert c.count==3
        assert c.search(mode='text',text='pendingtoken')[0]==[30]
        assert c.search(vec(),where={'category':{'exists':True}})[0]==[10,30,20]
        np.testing.assert_array_equal(c.get_vector(30),vec())
        with pytest.raises(LiveConflict):
            c.upsert(10,vec(sign=-1),doc(),operation_id='ten')
    # Restoration/publication in the new location never touches the old index.
    assert hashes(source)==before
    with Collection(source,start_worker=False) as c:
        assert c.count==2 and c.live.stats()['pending']==1


def test_backup_requires_offline_collection_and_lock_release(tmp_path,saved):
    source,*_=saved
    with Collection(source,start_worker=False) as c:
        with pytest.raises(RuntimeError,match='Close'):
            create(source,tmp_path/'active-snapshot')
        assert not (tmp_path/'active-snapshot').exists()
        assert c.count==2
    with offline(source):
        with pytest.raises((RuntimeError,OSError)):
            Collection(source,start_worker=False)
    assert create(source,tmp_path/'snapshot').is_dir()


@pytest.mark.parametrize('relative', ['text.db','mapping.json','cascade/meta.bin','columns/category.bin'])
def test_payload_corruption_is_refused_without_changing_snapshot_or_source(tmp_path,saved,relative):
    source,*_=saved
    snapshot=create(source,tmp_path/'snapshot')
    source_before=hashes(source)
    path=snapshot/relative
    with path.open('r+b') as stream:
        stream.seek(-1,2);last=stream.read(1);stream.seek(-1,2);stream.write(bytes([last[0]^1]))
    corrupt_before=hashes(snapshot)
    with pytest.raises((OSError,ValueError)):
        restore(snapshot,tmp_path/'bad-restore')
    assert not (tmp_path/'bad-restore'/'collection.json').exists()
    assert hashes(snapshot)==corrupt_before
    assert hashes(source)==source_before


def test_restore_hides_manifest_and_excludes_concurrent_open_until_validated(tmp_path,saved,monkeypatch):
    from fissiondb.live_hybrid import LiveHybridIndex
    source,*_=saved
    snapshot=create(source,tmp_path/'snapshot')
    target=tmp_path/'restored'
    entered,release=threading.Event(),threading.Event()
    initialize=LiveHybridIndex.__init__

    def pause_after_validation(self,text,*args,**kwargs):
        initialize(self,text,*args,**kwargs)
        if text.path.parent==target:
            entered.set()
            if not release.wait(15):
                self.close()
                raise AssertionError('Restore validation pause timed out')

    monkeypatch.setattr(LiveHybridIndex,'__init__',pause_after_validation)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending=pool.submit(restore,snapshot,target)
        try:
            assert entered.wait(10)
            # All payloads and the rebound SQLite state already exist. The
            # manifest is still staged and the destination owner remains held.
            assert (target/'mapping.json').is_file() and (target/'text.db').is_file()
            assert not (target/'collection.json').exists()
            assert (target/'.collection.json.restoring').read_bytes()==(snapshot/'collection.json').read_bytes()
            with (target/'collection.lock').open('a+b') as owner:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(owner,fcntl.LOCK_EX|fcntl.LOCK_NB)
            attempt=subprocess.run([sys.executable,'-c',
                'import sys\nfrom fissiondb import Collection\n'
                'try:\n    index=Collection(sys.argv[1],start_worker=False)\n'
                'except BlockingIOError:\n    print("owner-locked")\n'
                'else:\n    index.close()\n    raise AssertionError("Partial restore opened")\n',
                str(target)],capture_output=True,text=True,timeout=10)
            assert attempt.returncode==0,attempt.stderr
            assert attempt.stdout.strip()=='owner-locked'
            assert not (target/'collection.json').exists()
        finally:
            release.set()
        assert pending.result(timeout=10)==target
    assert (target/'collection.json').read_bytes()==(snapshot/'collection.json').read_bytes()
    assert not (target/'.collection.json.restoring').exists()
    with Collection(target,start_worker=False) as index:
        assert index.count==2 and index.live.stats()['pending']==1


def test_failed_final_restore_validation_never_publishes_manifest(tmp_path,saved,monkeypatch):
    from fissiondb import collection_backup
    source,*_=saved
    snapshot=create(source,tmp_path/'snapshot')
    source_before,snapshot_before=hashes(source),hashes(snapshot)
    target=tmp_path/'invalid-restored'
    rebind=collection_backup._rebind_files

    def inconsistent_limits(root,manifest):
        rebind(root,manifest)
        # Simulate a structurally valid payload whose coordinator cannot open;
        # checksum and native vector validation have already succeeded.
        with sqlite3.connect(root/'text.db') as db:
            db.execute("UPDATE live_state SET limits='{}' WHERE id=1")

    monkeypatch.setattr(collection_backup,'_rebind_files',inconsistent_limits)
    with pytest.raises(ValueError,match='persisted live limits'):
        restore(snapshot,target)
    assert not (target/'collection.json').exists()
    assert (target/'.collection.json.restoring').read_bytes()==(snapshot/'collection.json').read_bytes()
    with (target/'collection.lock').open('a+b') as owner:
        fcntl.flock(owner,fcntl.LOCK_EX|fcntl.LOCK_NB)
    with pytest.raises(FileNotFoundError):
        Collection(target,start_worker=False)
    assert hashes(source)==source_before and hashes(snapshot)==snapshot_before


def test_restore_keeps_valid_unprepared_base_recoverable(tmp_path):
    source=tmp_path/'unprepared'
    with Collection.create(source,schema(),start_worker=False):
        pass
    with sqlite3.connect(source/'text.db') as db:
        db.execute('UPDATE live_state SET ready=0 WHERE id=1')
    snapshot=create(source,tmp_path/'snapshot')
    target=restore(snapshot,tmp_path/'restored')
    with Collection(target,start_worker=False) as index:
        assert not index.live.stats()['base_ready']
        assert index.prepare()
        assert index.live.stats()['base_ready']


def test_no_overwrite_or_overlapping_paths(tmp_path,saved):
    source,*_=saved
    before=hashes(source)
    for destination in (source,source/'snapshot'):
        with pytest.raises(ValueError,match='independent'):
            create(source,destination)
    occupied=tmp_path/'occupied';occupied.mkdir();(occupied/'keep').write_text('keep')
    with pytest.raises(FileExistsError):
        create(source,occupied)
    snapshot=create(source,tmp_path/'snapshot')
    with pytest.raises(FileExistsError):
        restore(snapshot,occupied)
    with pytest.raises(ValueError,match='independent'):
        restore(snapshot,snapshot/'restored')
    assert (occupied/'keep').read_text()=='keep'
    assert hashes(source)==before


def test_snapshot_inventory_and_path_escape_are_rejected(tmp_path,saved):
    source,*_=saved
    snapshot=create(source,tmp_path/'snapshot')
    metadata=json.loads((snapshot/'snapshot.json').read_text())
    metadata['files'].pop('text.db')
    (snapshot/'snapshot.json').write_text(json.dumps(metadata))
    with pytest.raises(ValueError,match='inventory'):
        restore(snapshot,tmp_path/'missing-file')
    assert not (tmp_path/'missing-file').exists()
    manifest=json.loads((snapshot/'collection.json').read_text())
    manifest['base']='../source/base.f16bin'
    (snapshot/'collection.json').write_text(json.dumps(manifest))
    with pytest.raises(ValueError):
        restore(snapshot,tmp_path/'escape')
    assert not (tmp_path/'escape').exists()


def test_backup_refuses_symlinked_sqlite_file(tmp_path,saved):
    source,*_=saved
    external=tmp_path/'external.db'
    (source/'text.db').rename(external)
    (source/'text.db').symlink_to(external)
    with pytest.raises(ValueError,match='escapes'):
        create(source,tmp_path/'symlink-snapshot')
    assert not (tmp_path/'symlink-snapshot').exists()


@pytest.mark.parametrize('dimension',[3,768,1024])
def test_snapshot_roundtrip_for_different_vector_dimensions(tmp_path,dimension):
    source=tmp_path/'source'
    with Collection.create(source,schema(dimension),start_worker=False) as c:
        c.upsert(5,vec(dimension),doc(),operation_id='five');c.publish()
    snapshot=create(source,tmp_path/'snapshot')
    restored=restore(snapshot,tmp_path/'restored')
    with Collection(restored,start_worker=False) as c:
        assert c.dim==dimension
        assert c.search(vec(dimension),top_k=1)[0]==[5]
        assert c.get_vector(5).shape==(dimension,)


def test_nonempty_frozen_base_columns_and_shadows_survive_relocation(tmp_path):
    """Exercise real prefix/suffix payloads and column fingerprints, not just N=0."""
    import ctypes as C
    import os
    import struct
    from fissiondb.anchors import AnchorIndex
    from fissiondb.cascade import CascadeIndex
    from fissiondb.collection import _save
    from fissiondb.native import library_path, text_library
    from fissiondb.text import TextIndex

    source=tmp_path/'source';source.mkdir()
    n,dim=96,128
    mapping=schema(dim);mapping.save(source/'mapping.json')
    rng=np.random.default_rng(1126)
    vectors=rng.normal(size=(n,dim)).astype('f4')
    vectors/=np.linalg.norm(vectors,axis=1,keepdims=True)
    vectors=vectors.astype('<f2')
    base=source/'base.f16bin';base.write_bytes(struct.pack('<II',n,dim)+vectors.tobytes())
    index=source/'frozen';index.mkdir()
    lib=C.CDLL(str(library_path('anchor')))
    lib.cmd_anchor_build.argtypes=[C.c_int,C.POINTER(C.c_char_p)]
    lib.cmd_anchor_build.restype=C.c_int
    argv=[b'fissiondb-engine',b'abuild',os.fsencode(base),os.fsencode(index),b'4',
          b'--m',b'1',b'--eps',b'999',b'--tqbits',b'4',b'--seed',b'52']
    assert lib.cmd_anchor_build(len(argv),(C.c_char_p*len(argv))(*argv))==0
    with AnchorIndex(index,base) as anchors:
        anchors.build_residual(source/'residual')
    columns={};(source/'columns').mkdir()
    raw=tmp_path/'column.raw'
    values={
        'category':(np.arange(n)%2).astype('<u4'),
        'enabled':(np.arange(n)%2).astype('<u4'),
        'revision':(np.arange(n,dtype='<i8')+2**53),
        'published_at':(np.arange(n,dtype='<i8')-48),
        'price':(np.arange(n,dtype='<f8')/4-12),
    }
    with CascadeIndex.from_frozen(index,source/'residual',base,source/'cascade') as cascade:
        for name,field in mapping.fields.items():
            if field.type=='text':continue
            raw.write_bytes(values[name].tobytes());target=source/'columns'/(name+'.bin')
            if field.type in ('keyword','boolean'):
                assert cascade.lib.sc_category_build(cascade._handle,os.fsencode(raw),os.fsencode(target),2)==0
                kind='category'
            else:
                from fissiondb._cascade_ranges import kind_id
                assert cascade.lib.sc_range_build(cascade._handle,os.fsencode(raw),None,os.fsencode(target),kind_id(field.type))==0
                kind=field.type
            columns[name]={'path':str(target.relative_to(source)),'type':kind}
    with TextIndex(source/'text.db',ordered_fields=mapping.ordered_fields,
                   native_library=text_library(),readers=1,cache_bytes=4*1024**2) as text:
        text.upsert_batch((i,'sharedtoken',{
            'category':'a' if i%2==0 else 'b','enabled':bool(i%2),
            'revision':int(values['revision'][i]),'published_at':int(values['published_at'][i]),
            'price':float(values['price'][i])}) for i in range(n))
        text.rebuild_block_max();text.build_ordered_index();generation=text.stats()['generation']
    _save(source/'collection.json',dict(format='fissiondb-collection-v1',base='base.f16bin',
        cascade='cascade',columns=columns,category_maps={'category':[['a',0],['b',1]],
                                                       'enabled':[[False,0],[True,1]]},
        base_generation=generation,live_limits=dict(refresh_interval=60,max_delta_vectors=100000,
                                                   max_shadow_assignments=4194304)))
    q=vectors[10].astype('f4')
    where={'category':'a','published_at':{'lt':0},'revision':{'gte':2**53}}
    with Collection(source,start_worker=False) as c:
        c.live.prepare_base()
        assert c.count==n and c.vector.documents==n
        assert c.search(q,top_k=1)[0]==[10]
        c.upsert(10,-q,doc('replacementtoken','b'),operation_id='replace-base')
        c.delete(12,operation_id='delete-base');c.publish()
        expected=c.search(q,'sharedtoken',mode='hybrid',where=where)[:2]
        assert 10 not in expected[0] and 12 not in expected[0]
        assert c.live.stats()['shadow_assignments']>=2
        c.upsert(200,q,doc('pendingtoken','a'),operation_id='pending-new')
    snapshot=create(source,tmp_path/'snapshot')
    target=restore(snapshot,tmp_path/'restored')
    # Payloads stay byte-identical; only authenticated binding metadata changes.
    for name in ('prefix.bin','suffix.bin'):
        assert (source/'cascade'/name).read_bytes()==(target/'cascade'/name).read_bytes()
    with Collection(target,start_worker=False) as c:
        assert c.vector.documents==n
        assert c.search(q,'sharedtoken',mode='hybrid',where=where)[:2]==expected
        assert c.live.stats()['pending']==1
        c.publish()
        assert c.search(q,where={'category':'a'},top_k=1)[0]==[200]
        assert c.search(mode='text',text='replacementtoken')[0]==[10]
        np.testing.assert_array_equal(c.get_vector(11),vectors[11].astype('f4'))
        with pytest.raises(KeyError):c.get_vector(12)
