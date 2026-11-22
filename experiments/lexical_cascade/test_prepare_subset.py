"""Alignment proof and exact private cascade extraction on disposable fixtures."""
import gzip
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import struct

import numpy as np
import pytest

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location('subset_prepare_test', HERE/'prepare_subset.py')
PREP = importlib.util.module_from_spec(SPEC); SPEC.loader.exec_module(PREP)
SPEC = importlib.util.spec_from_file_location('subset_native_fixture', HERE.parent/'residual_cascade/test_static_cascade.py')
BASE = importlib.util.module_from_spec(SPEC); SPEC.loader.exec_module(BASE)
libraries, source, built = BASE.libraries, BASE.source, BASE.built


def small_text_source(root):
    shards, records = [], []
    for shard in range(2):
        path = root/f'msmarco_v2.1_doc_segmented_{shard:02}.json.gz'; shards.append(path)
        rows = [dict(docid=f'msmarco_v2.1_doc_{shard:02}_{i}#0_0', segment=f'Passage {shard}/{i} café') for i in range(3)]
        records.append(rows)
        with gzip.open(path, 'wt') as f:
            for row in rows: f.write(json.dumps(row)+'\n')
    database = root/'original.db'
    order, offsets, count, total_bytes, references = [0, 0, 1, 1, 0, 1], [0, 0], [0, 0], 0, {}
    with sqlite3.connect(database) as c:
        c.executescript('CREATE TABLE documents(id INTEGER PRIMARY KEY,body TEXT);CREATE TABLE metadata(doc_id INTEGER,key TEXT,PRIMARY KEY(doc_id,key));')
        for i, shard in enumerate(order):
            row = records[shard][count[shard]]; count[shard] += 1
            c.execute('INSERT INTO documents VALUES (?,?)', (i,row['segment']))
            c.execute('INSERT INTO metadata VALUES (?,?)',(i,'source_shard='+shards[shard].name))
            total_bytes += len(row['segment'].encode())
        for shard in range(2):
            with gzip.open(shards[shard],'rb') as f:
                for i, row in enumerate(records[shard]):
                    f.readline(); references[row['docid']] = shard*10+i
                offsets[shard]=f.tell()
    return database, shards, dict(count=6,utf8_bytes=total_bytes,offsets=offsets,shard=0,ended=[False,False]), references


def test_exact_replay_partial_batches_and_private_sqlite_backup(tmp_path):
    source, shards, cursor, references = small_text_source(tmp_path)
    output = tmp_path/'result'; output.mkdir()
    before = PREP.identity(source)
    PREP.backup_database(source, output/'text.db')
    mapping, proofs = PREP.align_bodies(output/'text.db', shards, cursor, references, output, 20)
    np.testing.assert_array_equal(mapping,[0,1,10,11,2,12])
    assert PREP.identity(source)==before
    assert [len(p) for p in proofs]==[3,3]
    r=json.loads((output/'alignment.json').read_text())
    assert r['bodies_compared']==6 and r['cursor_exact'] and r['max_batch_rows']==2
    with gzip.open(output/'docids.jsonl.gz','rt') as f: assert len(list(f))==6


@pytest.mark.parametrize('failure',['body','offsets','published','insufficient'])
def test_alignment_never_guesses_through_failed_evidence(tmp_path,failure):
    database,shards,cursor,refs=small_text_source(tmp_path);output=tmp_path/'result';output.mkdir()
    if failure=='body':
        with sqlite3.connect(database) as c:c.execute("UPDATE documents SET body='wrong' WHERE id=4")
    elif failure=='offsets':cursor['offsets'][0]+=1
    elif failure=='published':refs['msmarco_v2.1_doc_01_1#0_0']+=1
    elif failure=='insufficient':refs.pop('msmarco_v2.1_doc_01_1#0_0')
    with pytest.raises((RuntimeError,ValueError)):
        PREP.align_bodies(database,shards,cursor,refs,output,20)
    assert not (output/'local_to_global.u32').exists()


def test_subset_preserves_assignments_residual_bytes_and_remaps_base(built,source,tmp_path):
    original,lib,bits=built
    if bits!=256:pytest.skip('Only the 256-prefix/512-refinement snapshot is prepared here')
    mapping=np.array([3,7,100,1000,512,1,600,999,1400,99,500,401,1535],dtype='<u4')
    output=tmp_path/'prepared';output.mkdir();base=output/'base.f16bin'
    source_before=BASE.hashes(original),BASE.hashes(source[0])
    info=PREP.extract_vectors(source[3],mapping,base,output)
    assert info['rows']==len(mapping)
    data=np.fromfile(base,'<f2',offset=8).reshape(-1,1024)
    np.testing.assert_array_equal(data,np.fromfile(source[3],'<f2',offset=8).reshape(-1,1024)[mapping])
    target=output/'cascade256-subset'
    report=PREP.subset_cascade(original,mapping,base,target,output)
    assert report['represented_documents']==len(mapping) and report['assignments']==2*len(mapping)
    PREP.validate_open(lib._name,target,base)
    def parts(directory):
        meta=(directory/'meta.bin').read_bytes();h=struct.unpack_from('<12Q',meta)
        return h,np.frombuffer(meta,dtype=PREP.CELL,count=h[2],offset=96),meta[96+h[2]*32:96+h[2]*(32+1024+4)]
    a,old,old_anchors=parts(original);b,new,new_anchors=parts(target)
    assert a[2:5]==b[2:5] and a[6]==b[6] and old_anchors==new_anchors
    reverse={int(g):i for i,g in enumerate(mapping)}
    for k in range(a[2]):
        po=(original/'prefix.bin').read_bytes()[int(old[k]['prefix']):][:int(old[k]['count'])*36]
        so=(original/'suffix.bin').read_bytes()[int(old[k]['suffix']):][:int(old[k]['count'])*48]
        tails=np.frombuffer(so,PREP.TAIL);keep=[i for i,t in enumerate(tails) if int(t['id']) in reverse]
        pn=(target/'prefix.bin').read_bytes()[int(new[k]['prefix']):][:int(new[k]['count'])*36]
        sn=(target/'suffix.bin').read_bytes()[int(new[k]['suffix']):][:int(new[k]['count'])*48]
        assert pn==b''.join(po[i*36:(i+1)*36] for i in keep)
        actual=np.frombuffer(sn,PREP.TAIL)
        assert len(actual)==len(keep)
        for t,i in zip(actual,keep):
            assert int(t['id'])==reverse[int(tails[i]['id'])]
            assert int(t['offset'])==8+int(t['id'])*2048
            np.testing.assert_array_equal(t['code'],tails[i]['code'])
    assert (BASE.hashes(original),BASE.hashes(source[0]))==source_before


def test_published_mapping_rejects_duplicate_conflicts(tmp_path):
    path=tmp_path/'queries.gz'
    with gzip.open(path,'wt') as f:
        f.write(json.dumps(dict(top1k_passage_ids=['x'],top1k_offsets=[1]))+'\n')
        f.write(json.dumps(dict(top1k_passage_ids=['x'],top1k_offsets=[2]))+'\n')
    with pytest.raises(ValueError,match='Conflicting'):
        PREP.published_offsets(path,100)
