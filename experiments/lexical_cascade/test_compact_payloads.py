"""Small correctness checks for the offline payload-layout experiment."""
import importlib.util
import os
from pathlib import Path
import sqlite3

import pytest

from fissiondb import TextIndex
from fissiondb import _text_bmw

spec = importlib.util.spec_from_file_location('compact_payloads', Path(__file__).with_name('compact_payloads.py'))
layout = importlib.util.module_from_spec(spec)
spec.loader.exec_module(layout)


def corpus(path, version=4):
    with TextIndex(path, cache_bytes=1024**2) as index:
        index.upsert_batch((i, 'common alpha '+('blue '*(i%5+1)), {'group':i%7}) for i in range(80))
        index.rebuild_block_max(block_size=16)
        # Repeated ingestion yields interleaved sealed-block row IDs.
        for start in range(80, 240, 40):
            index.upsert_batch((i, 'common '+('red ' if i%3 else 'blue ')+('alpha '*(i%7+1)),
                                {'group':i%7}) for i in range(start, start+40))
        if version == 3:
            with index._lease(True) as c:
                for term,payload,count in c.execute('SELECT term,payload,count FROM bmw_tails').fetchall():
                    ids,tfs,lengths = _text_bmw._unpack(payload,count)
                    _text_bmw._insert_block(c,term,list(zip(ids,tfs,lengths)))
                c.execute('DROP TABLE bmw_tails')
                state = _text_bmw.state(c);state['format']=3;_text_bmw._save(c,state)
        assert index._writer.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0]==0


def compare(a, b):
    for query in ('common', 'red blue', 'ALPHA alpha blue', 'missing'):
        for where in (None, {'group':3}, {'group':[1,2,4]}):
            for top_k in (10,100):
                expected=a.search(query,top_k=top_k,where=where,backend='fts5')[:2]
                assert b.search(query,top_k=top_k,where=where,backend='fts5')[:2] == expected
                assert b.search(query,top_k=top_k,where=where,backend='block-max-wand')[:2] == expected
                if b.native_library is not None:
                    assert b.search(query,top_k=top_k,where=where,backend='block-max-wand-native')[:2] == expected


@pytest.mark.parametrize('version',[3,4])
def test_copy_compact_proof_exact_search_and_live_updates(tmp_path,version):
    source=tmp_path/'source.db';corpus(source,version)
    before=layout.file_hash(source)
    report=layout.prepare(source,tmp_path/'prepared')
    assert report['verified'] and report['state']['state']['format']==version
    assert layout.file_hash(source)==before==layout.file_hash(tmp_path/'prepared/control.db')
    assert report['copies']['control']['logical_sha256']==report['copies']['compact']['logical_sha256']==report['logical_sha256']
    for name in ('control','compact'):
        copy=report['copies'][name]
        assert copy['identity']==layout.identity(Path(copy['path']))
        assert copy['sha256']==layout.file_hash(Path(copy['path']))
        assert copy['payload_proof']==report['payload_proof']
        assert copy['other_table_proof']==report['other_table_proof']
    library=os.environ.get('FISSIONDB_TEXT_NATIVE_LIBRARY')
    with TextIndex(tmp_path/'prepared/control.db',cache_bytes=1024**2,native_library=library) as a, \
         TextIndex(tmp_path/'prepared/compact.db',cache_bytes=1024**2,native_library=library) as b:
        compare(a,b)
        for index in (a,b):
            index.upsert_batch([(2,'new red red',{'group':3}),(240,'alpha blue red',{'group':3})])
            index.delete(7)
        compare(a,b)


def test_transaction_rolls_back_on_failure(tmp_path,monkeypatch):
    source=tmp_path/'source.db';corpus(source)
    c=layout.connect(source)
    try:
        before=(layout.payload_proof(c),layout.structure(c))
        tick=iter(range(0,10000,6));monkeypatch.setattr(layout.time,'monotonic',lambda:next(tick))
        def fail(_):raise RuntimeError('injected interruption')
        with pytest.raises(RuntimeError,match='injected'):
            layout.compact(c,fail)
        assert not c.in_transaction
        assert (layout.payload_proof(c),layout.structure(c))==before
        assert not c.execute('SELECT 1 FROM sqlite_schema WHERE name=?',(layout.STAGING_TABLE,)).fetchone()
    finally:c.close()


def test_transaction_rolls_back_after_old_payload_table_was_dropped(tmp_path):
    source=tmp_path/'source.db';corpus(source)
    c=layout.connect(source)
    try:
        before=(layout.payload_proof(c),layout.structure(c))
        c.set_authorizer(lambda action,*_:sqlite3.SQLITE_DENY if action==sqlite3.SQLITE_ALTER_TABLE else sqlite3.SQLITE_OK)
        with pytest.raises(sqlite3.DatabaseError,match='not authorized'):
            layout.compact(c)
        c.set_authorizer(None)
        assert not c.in_transaction
        assert (layout.payload_proof(c),layout.structure(c))==before
        assert not c.execute('SELECT 1 FROM sqlite_schema WHERE name=?',(layout.STAGING_TABLE,)).fetchone()
    finally:c.close()


def test_missing_payload_never_publishes_output(tmp_path):
    source=tmp_path/'bad.db';corpus(source)
    c=layout.connect(source)
    c.execute('DELETE FROM bmw_data WHERE id=(SELECT min(id) FROM bmw_data)');c.close()
    before=layout.file_hash(source)
    with pytest.raises(RuntimeError,match='referenced exactly once'):
        layout.prepare(source,tmp_path/'prepared')
    assert not (tmp_path/'prepared').exists()
    assert layout.file_hash(source)==before


def test_refuses_existing_output_and_uncheckpointed_source(tmp_path):
    source=tmp_path/'source.db';corpus(source)
    output=tmp_path/'existing';output.mkdir()
    with pytest.raises(FileExistsError):layout.prepare(source,output)
    Path(str(source)+'-wal').write_bytes(b'uncheckpointed')
    with pytest.raises(RuntimeError,match='checkpointed'):
        layout.prepare(source,tmp_path/'unpublished')
