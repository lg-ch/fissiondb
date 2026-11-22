"""Small proofs for the private synthetic metadata preparation."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sqlite3

import numpy as np
import pytest
from unittest.mock import patch

from fissiondb import TextIndex

spec=importlib.util.spec_from_file_location('prepare_filtered',Path(__file__).with_name('prepare_filtered.py'))
F=importlib.util.module_from_spec(spec);spec.loader.exec_module(F)


def test_bounded_copy_syncs_intervals_preserves_bytes_and_refuses_overwrite(tmp_path):
    source=tmp_path/'bytes';target=tmp_path/'copy';data=bytes(range(256))*1000;source.write_bytes(data)
    progress=[]
    original_sync=os.fdatasync;original_advise=os.posix_fadvise
    with patch.object(F.os,'fdatasync',wraps=original_sync) as sync,patch.object(F.os,'posix_fadvise',wraps=original_advise) as advise:
        actual=F.copy_exact_bounded(source,target,progress.append,flush_bytes=32768)
        assert sync.call_count>=8 and advise.call_count==2*sync.call_count
    assert actual==hashlib.sha256(data).hexdigest() and target.read_bytes()==source.read_bytes()==data
    assert progress==[32768*i for i in range(1,8)]
    with pytest.raises(FileExistsError):F.copy_exact_bounded(source,target)


def make_source(path,n=512):
    with TextIndex(path,cache_bytes=1024**2) as index:
        index.upsert_batch((i,'common '+('red '*(1+i%5))+('blue ' if i%3 else 'green '),
                            {'legacy':'v'+str(i%7)}) for i in range(n))
        index.rebuild_block_max(block_size=16)
        assert index._writer.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0]==0


@pytest.fixture
def prepared(tmp_path):
    source=tmp_path/'source.db';make_source(source)
    working=tmp_path/'private';working.mkdir()
    F.P.copy_exact(source,working/'text.db');F.write_raw(working,512)
    columns=F.load_raw_fields(working);connection=F.P.connect(working/'text.db')
    try:
        yield source,working,columns,connection
    finally:connection.close();F.close_raw(columns)


def test_generator_matches_independent_scalar_and_is_chunk_invariant(tmp_path):
    whole,present=F.raw_chunk(0,1000)
    for start,stop in [(0,17),(17,511),(511,1000)]:
        part,p=F.raw_chunk(start,stop)
        assert np.array_equal(p,present[start:stop])
        for name in whole:assert np.array_equal(part[name],whole[name][start:stop])
    for i in [0,1,17,511,999]:
        assert whole[F.GROUP2][i]==F.splitmix64(i^F.SEEDS[F.GROUP2])%2
        assert whole[F.GROUP100][i]==F.splitmix64(i^F.SEEDS[F.GROUP100])%100
        exists=F.splitmix64(i^F.SEEDS['date_presence'])%100!=0
        assert bool(present[i])==exists
        expected=F.DATE_BASE_US+(F.splitmix64(i^F.SEEDS[F.DATE])%F.DATE_BUCKETS)*F.MINUTE_US
        assert whole[F.DATE][i]==(expected if exists else 0)
    F.write_raw(tmp_path,1000);columns=F.load_raw_fields(tmp_path)
    try:
        for name,item in columns.items():
            assert np.array_equal(item['values'],whole[name])
            with pytest.raises(ValueError):item['values'][0]=0
    finally:F.close_raw(columns)


def test_offline_copy_changes_only_metadata_schema_and_generation(prepared):
    source,working,columns,c=prepared;source_hash=F.P.file_hash(source)
    old_schema=F.schema(c);before=F.immutable_proof(c)
    config=dict(c.execute('SELECT key,value FROM config'))
    legacy=F.P.rows_hash(c.execute('SELECT doc_id,key FROM metadata ORDER BY doc_id,key'))
    old,new=F.migrate_private(c,columns,512)
    assert new==old+1 and F.immutable_proof(c)==before
    proof=F.verify_sql_raw(c,columns,512,legacy)
    assert proof['sql_raw_verified'] and proof['category_rows']['rows']==2048
    assert proof['ordered_rows']['rows']==int(columns[F.DATE]['present'].sum())
    assert F.P.file_hash(source)==source_hash
    new_schema=F.schema(c)
    assert all(new_schema[name]==value for name,value in old_schema.items())
    assert set(new_schema)-set(old_schema)=={'ordered_values'}
    state=json.loads(config['block_max_wand']);state['generation']=new
    assert json.loads(c.execute("SELECT value FROM config WHERE key='block_max_wand'").fetchone()[0])==state
    assert c.execute('PRAGMA user_version').fetchone()[0]==2
    c.close()
    with TextIndex(working/'text.db',ordered_fields=F.ORDERED,cache_bytes=1024**2,
                   native_library=os.environ.get('FISSIONDB_TEXT_NATIVE_LIBRARY')) as index:
        assert index.stats()['generation']==new
        for query_id in ['1','205528','different-text-free-id']:
            for where in F.where_for_query(query_id).values():
                expected_ids,expected_scores,_=index.search('common red blue',top_k=512,backend='fts5')
                mask=F.mask_for_where(where,columns)
                chosen=[(i,s) for i,s in zip(expected_ids,expected_scores) if mask[i]][:20]
                expected=([x[0] for x in chosen],[x[1] for x in chosen])
                assert index.search('common red blue',top_k=20,where=where,backend='fts5')[:2]==expected
                if index.native_library:
                    assert index.search('common red blue',top_k=20,where=where,backend='block-max-wand-native')[:2]==expected


def test_timestamp_boundaries_and_missing_presence(prepared):
    _,working,columns,c=prepared
    legacy=F.P.rows_hash(c.execute('SELECT doc_id,key FROM metadata ORDER BY doc_id,key'))
    F.migrate_private(c,columns,512)
    F.verify_sql_raw(c,columns,512,legacy)
    doc=int(np.flatnonzero(columns[F.DATE]['present'])[0]);value=int(columns[F.DATE]['values'][doc])
    c.close()
    with TextIndex(working/'text.db',cache_bytes=1024**2) as index:
        for condition in ({'gte':value,'lte':value},{'gt':value,'lt':value+1},{'gte':0,'lt':1}):
            where={F.DATE:condition};suffix,params=index._where(where)
            with index._lease() as db:
                actual=[r[0] for r in db.execute('SELECT rowid FROM documents AS postings WHERE 1'+suffix+' ORDER BY rowid',params)]
            vals=columns[F.DATE]['values'];expected=columns[F.DATE]['present'].astype(bool)
            for op,bound in condition.items():
                expected&={'gte':vals>=bound,'gt':vals>bound,'lte':vals<=bound,'lt':vals<bound}[op]
            assert actual==list(map(int,np.flatnonzero(expected)))


def test_corruption_is_detected_by_full_sql_raw_proof(prepared):
    _,_,columns,c=prepared
    legacy=F.P.rows_hash(c.execute('SELECT doc_id,key FROM metadata ORDER BY doc_id,key'))
    F.migrate_private(c,columns,512)
    c.execute("UPDATE ordered_values SET key=x'0000000000000000' WHERE doc_id=(SELECT min(doc_id) FROM ordered_values)")
    with pytest.raises(RuntimeError,match='Ordered SQL/raw'):F.verify_sql_raw(c,columns,512,legacy)


def test_migration_failure_rolls_back_all_metadata_and_generation(prepared):
    _,_,columns,c=prepared
    before=F.schema(c),dict(c.execute('SELECT key,value FROM config')),F.P.rows_hash(c.execute('SELECT * FROM metadata'))
    def fail(_):raise RuntimeError('injected failure')
    with pytest.raises(RuntimeError,match='injected'):F.migrate_private(c,columns,512,fail)
    assert not c.in_transaction
    assert (F.schema(c),dict(c.execute('SELECT key,value FROM config')),F.P.rows_hash(c.execute('SELECT * FROM metadata')))==before


def test_cases_counts_and_id_hashes_are_fixed_by_query_ids_only(tmp_path):
    F.write_raw(tmp_path,1000)
    panel={'queries':[{'id':'q'+str(i),'text':'anything','split':'calibration' if i<2 else 'validation'} for i in range(8)]}
    result=F.make_cases(tmp_path,panel);columns=F.load_raw_fields(tmp_path)
    try:
        assert [case['id'] for case in result['cases']]==list(F.CASE_IDS)
        for case in result['cases']:
            for row in case['queries']:
                ids=np.flatnonzero(F.mask_for_where(row['where'],columns)).astype('<u4')
                assert row['eligible_count']==len(ids)
                assert row['eligible_ids_sha256']==hashlib.sha256(ids.tobytes()).hexdigest()
        changed={'queries':[dict(q,text='changed',qrels={'x':2}) for q in panel['queries']]}
        assert F.make_cases(tmp_path,changed)==result
    finally:F.close_raw(columns)
