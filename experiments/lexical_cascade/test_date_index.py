"""Bounded query-plan, same-file and provenance checks; tiny SQLite fixtures."""
from contextlib import contextmanager
import copy
import json
from pathlib import Path
import shutil
import sqlite3
import sys

import pytest

sys.path.insert(0,str(Path(__file__).resolve().parent))
import bench_date_index as W
import measure_date_index as M


def test_scan_control_only_changes_ordered_eligibility_enumeration():
    inputs=['SELECT doc_id FROM metadata INDEXED BY metadata_by_key WHERE key IN (?1)',
            'SELECT ov.doc_id FROM ordered_values AS ov WHERE ov.field=?2 AND ov.key>=?3 AND ov.key<?4']
    outputs=W.force_ordered_scan(inputs)
    assert outputs[0]==inputs[0]
    assert outputs[1]==inputs[1].replace('AS ov WHERE','AS ov INDEXED BY sqlite_autoindex_ordered_values_1 WHERE')
    assert inputs[1].count('INDEXED BY sqlite_autoindex_ordered_values_1')==0
    with pytest.raises(ValueError,match='Unexpected ordered'):
        W.force_ordered_scan(['SELECT doc_id FROM ordered_values WHERE field=?1'])


class FixtureText:
    def __init__(self,connection,scan):self.connection,self.scan=connection,scan
    def _where_plan(self,where):
        streams=['SELECT doc_id FROM metadata INDEXED BY metadata_by_key WHERE key IN (?1)',
                 'SELECT ov.doc_id FROM ordered_values AS ov WHERE ov.field=?2 AND ov.key>=?3 AND ov.key<?4']
        if self.scan:streams=W.force_ordered_scan(streams)
        return ' AND opaque_compiled_predicate', ['category','date',b'\x80'+bytes(7),b'\xff'*8],streams
    @contextmanager
    def _lease(self):yield self.connection


@pytest.fixture
def connection():
    c=sqlite3.connect(':memory:')
    c.executescript("CREATE TABLE ordered_values(doc_id INTEGER,field TEXT,key BLOB,PRIMARY KEY(doc_id,field)) WITHOUT ROWID;"
                    "CREATE INDEX ordered_values_by_range ON ordered_values(field,key,doc_id);"
                    "CREATE TABLE metadata(doc_id INTEGER,key TEXT,PRIMARY KEY(doc_id,key)) WITHOUT ROWID;"
                    "CREATE INDEX metadata_by_key ON metadata(key,doc_id);")
    yield c
    c.close()


def test_explain_controls_use_same_indexed_database_and_global_parameter_slots(connection):
    scan=W.explain_plans(FixtureText(connection,True),{},'baseline')
    indexed=W.explain_plans(FixtureText(connection,False),{},'candidate')
    assert 'SCAN ov' in scan[1]['plan'][0][3]
    assert 'SEARCH ov USING COVERING INDEX ordered_values_by_range' in indexed[1]['plan'][0][3]
    assert scan[0]==indexed[0]
    assert len(indexed[0]['parameters'])==1 and len(indexed[1]['parameters'])==3
    assert connection.execute("SELECT count(*) FROM sqlite_schema WHERE name='ordered_values_by_range'").fetchone()[0]==1


def test_explain_rejects_a_swapped_or_missing_access_path(connection):
    with pytest.raises(ValueError,match='Baseline'):
        W.explain_plans(FixtureText(connection,False),{},'baseline')
    with pytest.raises(ValueError,match='Candidate'):
        W.explain_plans(FixtureText(connection,True),{},'candidate')
    connection.execute('DROP INDEX ordered_values_by_range')
    with pytest.raises(ValueError,match='no ordered'):
        W.explain_plans(FixtureText(connection,False),{},'candidate')


def fixture_build(tmp_path):
    study=tmp_path/'original';study.mkdir();source=study/'text.db';source.write_bytes(b'fixture original immutable database')
    database=tmp_path/'clone.db';shutil.copy2(source,database)
    identity=lambda path:dict(path=str(path),identity=M.M.identity(path),sha256=M.M.digest(path))
    (study/'report.json').write_text(json.dumps({'database':identity(source)}))
    report=dict(verified=True,logical_tables_unchanged=True,generation_unchanged=True,
                source_database=identity(source),database=identity(database))
    path=tmp_path/'build.json';path.write_text(json.dumps(report))
    return study,database,path,report


def test_build_binding_requires_private_clone_and_unchanged_source(tmp_path):
    study,database,path,report=fixture_build(tmp_path)
    assert M.checked_build(study,database,path)==report
    database.write_bytes(b'modified clone')
    with pytest.raises(ValueError,match='changed after build'):
        M.checked_build(study,database,path)


@pytest.mark.parametrize('key',['verified','logical_tables_unchanged','generation_unchanged'])
def test_build_does_not_claim_unproven_logical_identity(tmp_path,key):
    study,database,path,report=fixture_build(tmp_path);report[key]=False
    path.write_text(json.dumps(report))
    with pytest.raises(ValueError,match='prove'):
        M.checked_build(study,database,path)


def test_build_rejects_hard_link_instead_of_independent_copy(tmp_path):
    study,database,path,report=fixture_build(tmp_path);database.unlink();database.hardlink_to(study/'text.db')
    report['database']['identity']=M.M.identity(database);path.write_text(json.dumps(report))
    with pytest.raises(ValueError,match='hard link'):
        M.checked_build(study,database,path)


def test_report_cannot_claim_range_index_from_metadata_only_plan(connection,tmp_path):
    plan=dict(database=str(tmp_path/'clone.db'),database_identity={'fixture':'inode'},build_report_sha256='proof')
    report=dict(database_override=plan['database'],build_report_sha256='proof',source={plan['database']:plan['database_identity']},
                ordered_query_plans=W.explain_plans(FixtureText(connection,False),{},'candidate'))
    item=dict(case='date1',variant='candidate')
    M.checked_report(report,item,plan)
    for change in ('clone','proof','no_range','scan'):
        broken=copy.deepcopy(report)
        if change=='clone':broken['database_override']=str(tmp_path/'different.db')
        elif change=='proof':broken['build_report_sha256']='different'
        elif change=='no_range':broken['ordered_query_plans']=broken['ordered_query_plans'][:1]
        else:broken['ordered_query_plans']=W.explain_plans(FixtureText(connection,True),{},'baseline')
        with pytest.raises(ValueError):M.checked_report(broken,item,plan)


def test_schedule_is_fixed_five_cases_40passes_2560queries():
    selections={case:dict(validate=True,probes=49152 if case in ('date01','cat_and_date') else 24576,
        pool=16000,rerank=2000,lexical_window=100,vector_window=100,rank_constant=60,top_k=10)
        for case in M.CASES}
    schedule=M.A.schedule(selections,'validation',M.CASES)
    assert len(schedule)==40 and len(schedule)*64==2560
    for case in M.CASES:
        for regime in ('retained','evicted'):
            assert [r['variant'] for r in schedule if r['case']==case and r['regime']==regime]==['baseline','candidate','candidate','baseline']
