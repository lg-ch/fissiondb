"""Benchmark input must not skip, duplicate or silently rewrite real passages."""
import copy
import gzip
import json

import pytest

from bench_text_real import PassageStream, atomic_json, timed_search
from fissiondb import TextIndex


def test_stream_resume_and_commit_replay(tmp_path):
    paths = []
    for shard in range(3):
        path = tmp_path/f'{shard}.json.gz'
        with gzip.open(path, 'wt') as out:
            for row in range(11):
                out.write(json.dumps({'docid': f'{shard}-{row}', 'segment': f'café {shard}-{row}\noriginal'})+'\n')
        paths.append(path)
    stream = PassageStream(paths)
    first = stream.batch(4)
    committed = copy.deepcopy(stream.cursor)
    atomic_json(tmp_path/'cursor.json', committed)
    uncheckpointed = stream.batch(4)
    stream.close()
    resumed = PassageStream(paths, json.loads((tmp_path/'cursor.json').read_text()))
    replayed = resumed.batch(4)
    assert replayed == uncheckpointed
    result = first+replayed
    while rows := resumed.batch(4):
        result.extend(rows)
    assert [row[0] for row in result] == list(range(33))
    assert len({row[1] for row in result}) == 33
    assert all(row[2]['passage_chars'] == len(row[1]) for row in result)
    assert resumed.cursor['utf8_bytes'] == sum(len(row[1].encode()) for row in result)
    assert all(resumed.cursor['ended'])
    resumed.close()


def test_committed_batch_can_be_replayed_after_lost_cursor(tmp_path):
    path = tmp_path/'source.json.gz'
    with gzip.open(path, 'wt') as out:
        for i in range(600):
            out.write(json.dumps({'segment': 'original café '+str(i)})+'\n')
    stream = PassageStream([path])
    with TextIndex(tmp_path/'text.db', cache_bytes=1024**2, readers=1) as index:
        index.rebuild_block_max()
        index.upsert_batch(stream.batch())
        saved = copy.deepcopy(stream.cursor)
        index.upsert_batch(stream.batch())  # Simulate commit, then lost cursor publication.
    stream.close()
    resumed = PassageStream([path], saved)
    with TextIndex(tmp_path/'text.db', cache_bytes=1024**2, readers=1) as index:
        while batch := resumed.batch():
            index.upsert_batch(batch)
        assert index.stats()['documents'] == 600
        with index._lease() as c:
            left = index._search(c, 'original café 599', 10, None, 'any', 'block-max-wand')
            right = index._search(c, 'original café 599', 10, None, 'any', 'fts5')
            assert left[:2] == right[:2]
        assert index.search('599', backend='block-max-wand')[0] == [599]
    resumed.close()


def test_timeout_is_censored_and_connection_is_reusable(tmp_path):
    with TextIndex(tmp_path/'text.db', cache_bytes=1024**2, readers=1) as index:
        index.rebuild_block_max()
        index.upsert(0, 'original text')
        with index._lease() as c:
            row = timed_search(index, c, {'text': 'original'}, 'block-max-wand', -1)
            assert row['status'] == 'timeout' and 'ids' not in row
            assert c.in_transaction
            ok = timed_search(index, c, {'text': 'original'}, 'block-max-wand', 1)
            assert ok['ids'] == [0]


def test_oversized_json_is_rejected_without_silent_truncation(tmp_path):
    path = tmp_path/'huge.json.gz'
    with gzip.open(path, 'wt') as out:
        out.write(json.dumps({'segment': 'a'*(2*1024**2)}))
    stream = PassageStream([path])
    try:
        with pytest.raises(ValueError, match='Oversized'):
            stream.batch()
    finally:
        stream.close()
