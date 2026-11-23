"""Small scheduler/provenance checks. No dataset/native compilation or QPS run."""
import copy
from pathlib import Path
import sys
import threading
import time

import pytest
sys.path.insert(0,str(Path(__file__).resolve().parent))
import bench_qps as Q


def test_closed_loop_exact_count_and_bounded_concurrency():
    lock=threading.Lock();active=0;maximum=0;raw=[]
    def call(request,worker):
        nonlocal active,maximum
        with lock:active+=1;maximum=max(maximum,active)
        time.sleep(.002)
        with lock:active-=1
        return {'answer':request*2}
    result=Q.closed_loop(call,[1,2,3],workers=2,clients=4,cpus=[0,1],count=12,on_result=raw.append,pin=False)
    assert result['verified'] and result['requests_completed']==12 and result['queue_capacity']==2
    assert maximum==2 and sorted(r['ordinal'] for r in raw)==list(range(12))
    for row in raw:
        assert row['value']['answer']==row['request']*2
        assert row['queue_ms']>=0 and row['return_ms']>=0
        assert abs(row['queue_ms']+row['execution_ms']+row['return_ms']-row['end_to_end_ms'])<1e-8
    assert result['window_qps']==12/result['window_seconds']


def test_deadline_counts_completed_window_and_keeps_tail_latency():
    raw=[]
    def call(request,worker):time.sleep(.04);return request
    result=Q.closed_loop(call,[1],workers=1,cpus=[0],seconds=.015,on_result=raw.append,pin=False)
    assert result['verified'] and len(raw)==1
    assert not raw[0]['completed_in_window']
    assert result['window_qps']==0 and result['successful_completions_in_window']==0
    assert result['latency']['end_to_end_ms']['count']==1
    assert result['drained_seconds']>=.04


def test_callback_validation_failure_is_failure_not_silently_censored():
    seen=[]
    def inspect(row):seen.append(row);raise ValueError('ranking changed')
    result=Q.closed_loop(lambda r,w:r,[1],workers=1,cpus=[0],count=3,on_result=inspect,pin=False)
    assert not result['verified'] and any('ranking changed' in s for s in result['errors'])
    assert result['requests_completed']>=1 and result['latency']['end_to_end_ms']['count']==result['requests_completed']
    assert seen[0]['status']=='validation-error'


def test_failed_search_keeps_error_and_drains_other_inflight_calls():
    def call(request,worker):raise RuntimeError('IO error')
    result=Q.closed_loop(call,[1],workers=2,cpus=[0,1],count=8,pin=False)
    assert not result['verified'] and result['successful_completions_in_window']==0
    assert result['requests_completed']>=1


def test_affinity_initialization_failure_does_not_deadlock_clients(monkeypatch):
    def fail(*args):raise OSError('cpuset forbidden')
    monkeypatch.setattr(Q.os,'sched_setaffinity',fail)
    with pytest.raises(RuntimeError,match='cpuset forbidden'):
        Q.closed_loop(lambda r,w:r,[1],workers=2,cpus=[999,998],count=2)


def test_external_monitor_error_cancels_new_requests():
    stop=threading.Event();stop.set()
    result=Q.closed_loop(lambda r,w:r,[1],workers=1,cpus=[0],seconds=.02,pin=False,stop_event=stop)
    assert not result['verified'] and result['requests_started']==0


def vector_stats():
    return dict(stage1_reads=1,stage1_bytes=4096,stage1_scored=2,stage2_reads=1,stage2_bytes=4096,stage2_scored=2,
        rerank_reads=2,rerank_bytes=8192,metadata=dict(metadata_reads=1,metadata_bytes=8,eligible_cells=2,matched_assignments=2,decoded_assignments=3))


def reference():
    return dict(ids=[4,7],scores=[.1,.09],stats=dict(lexical_ids=[4,7],lexical_scores=[2.,1.],dense_ids=[7,4],dense_scores=[.8,.7],
        visible_seq=6000,generation=3937,vector=vector_stats()))


def test_hybrid_identity_rejects_ids_scores_epochs_or_work_changes():
    original=reference();assert Q.checked_response(copy.deepcopy(original),original,'hybrid',6000)
    for key in ('ids','scores'):
        changed=copy.deepcopy(original);changed[key][0]+=1
        with pytest.raises(RuntimeError,match='baseline'):Q.checked_response(changed,original,'hybrid',6000)
    changed=copy.deepcopy(original);changed['stats']['vector']['stage1_reads']+=1
    with pytest.raises(RuntimeError,match='counts'):Q.checked_response(changed,original,'hybrid',6000)


def test_empty_lexical_mode_matches_dense_branch_and_rank_fusion_scores():
    original=reference();dense=Q.signatures(original,'dense')
    value=dict(ids=dense.pop('ids'),scores=dense.pop('scores'),stats=dict(dense,vector=vector_stats()))
    assert Q.checked_response(value,original,'dense',6000)
    assert value['ids']==[7,4] and value['stats']['lexical_ids']==[]


def test_resource_limits_include_cache_swap_and_oom():
    value={'memory.max':'999997440','memory.peak':'999997440','memory.swap.max':'0','memory.swap.current':'0','memory.events':'max 40\noom 0\noom_kill 0'}
    Q.check_resources(value,1000000000)
    value['memory.events']='max 40\noom 1\noom_kill 0'
    with pytest.raises(RuntimeError):Q.check_resources(value,1000000000)


def test_fixed_qps_schedule_has_reversed_order_and_optional_single_core_overlap():
    full=Q.schedule('validation',1000000000,'hybrid')
    assert len(full)==18
    assert [item['sessions'] for item in full[::3]]==[1,2,4,4,2,1]
    assert all(item['seconds']==30 and item['warmup_queries']==16 for item in full)
    pilot=Q.schedule('pilot',1000000000,'hybrid',True)
    assert len(pilot)==3 and pilot[-1]['cpus']==[17,17,17,17] and pilot[-1]['sessions']==4


def test_backup_includes_committed_wal_without_checkpointing_or_modifying_source(tmp_path):
    import sqlite3
    source=tmp_path/'source.db';target=tmp_path/'copy.db'
    connection=sqlite3.connect(source,isolation_level=None)
    try:
        connection.execute('PRAGMA journal_mode=WAL');connection.execute('PRAGMA wal_autocheckpoint=0')
        connection.execute('CREATE TABLE payload(id INTEGER PRIMARY KEY, body TEXT)')
        connection.execute('INSERT INTO payload VALUES(1,?)',('committed only in WAL',))
        wal=Path(str(source)+'-wal');assert wal.stat().st_size>0
        original_db=source.read_bytes();original_wal=wal.read_bytes()
        report=Q.backup_readonly_database(source,target)
        copied=sqlite3.connect(target)
        try:assert copied.execute('SELECT * FROM payload').fetchall()==[(1,'committed only in WAL')]
        finally:copied.close()
        assert report['source_mode']=='ro' and report['source_checkpointed'] is False
        assert source.read_bytes()==original_db and wal.read_bytes()==original_wal
        assert not Path(str(target)+'-wal').exists() or not Path(str(target)+'-wal').stat().st_size
        with pytest.raises(FileExistsError):Q.backup_readonly_database(source,target)
    finally:connection.close()


def test_logical_snapshot_survives_plan_json_roundtrip_exactly(tmp_path):
    import json
    import sqlite3
    path=tmp_path/'state.db';c=sqlite3.connect(path)
    c.executescript("CREATE TABLE config(key TEXT,value TEXT);INSERT INTO config VALUES('generation','3937');"
        "CREATE TABLE live_state(id INTEGER,visible_seq INTEGER,error TEXT);INSERT INTO live_state VALUES(1,6000,NULL);"
        "CREATE TABLE postings_docsize(id INTEGER);CREATE TABLE live_vectors(doc_id INTEGER);"
        "CREATE TABLE live_shadows(cell INTEGER,pos INTEGER);CREATE TABLE live_operations(seq INTEGER);")
    c.commit();c.close()
    state=Q.logical_snapshot(path)
    assert state==json.loads(json.dumps(state))
    assert state['config']==[['generation','3937']]


def test_readonly_temp_tokenizer_changes_do_not_look_like_persistent_mutations(tmp_path):
    import sqlite3
    from types import SimpleNamespace
    database=tmp_path/'persistent.db';writer=sqlite3.connect(database,isolation_level=None)
    writer.execute('CREATE TABLE payload(id INTEGER PRIMARY KEY,value TEXT)')
    writer.execute("INSERT INTO payload VALUES(1,'unchanged')")
    reader=sqlite3.connect(database.as_uri()+'?mode=ro',uri=True,isolation_level=None)
    text=SimpleNamespace(_writer=writer,_connections=[writer,reader])
    before={id(c):c.total_changes for c in text._connections};digest=Q.M.digest(database)
    try:
        reader.execute('CREATE TEMP TABLE tokenizer(value TEXT)')
        reader.execute("INSERT INTO temp.tokenizer VALUES('query token')")
        reader.execute('DELETE FROM temp.tokenizer')
        result=Q.sqlite_query_changes(text,before)
        assert result['writer_total_changes_delta']==0
        assert result['readonly_reader_total_changes_deltas']==[2]
        assert Q.M.digest(database)==digest
        with pytest.raises(sqlite3.OperationalError):reader.execute("UPDATE payload SET value='forbidden'")
        writer.execute("UPDATE payload SET value='a real mutation'")
        with pytest.raises(RuntimeError,match='persistent writer'):Q.sqlite_query_changes(text,before)
    finally:reader.close();writer.close()
