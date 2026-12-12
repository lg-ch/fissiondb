"""Small independent checks of the bounded, one-shot native metadata builder."""
import fcntl
import hashlib
import importlib.util
import json
from pathlib import Path
import struct

import numpy as np
import pytest

from fissiondb import _anchor_ordered
from fissiondb.metatypes import encode_meta


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('base_tags_builder',
    ROOT / 'work/fission-live-113m-20261205/build_base_tags.py')
builder = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(builder)


def fixture(tmp_path, *, count=4097, all_missing=False):
    source = tmp_path / 'sources'
    source.mkdir()
    rng = np.random.default_rng(731)
    category = rng.integers(0, 2, count, dtype='<u4')
    choices = np.array([-2**63, -1000001, -1, 0, 1, 1000001,
                        946684800000000, 1700000000000000, 2**53+1, 2**63-1], dtype='<i8')
    dates = choices[rng.integers(0, len(choices), count)]
    present = ((np.arange(count) % 7) != 0).astype('u1')
    if all_missing:
        present[:] = 0
    arrays = dict(category=category, dates=dates, presence=present)
    paths = {name: source / name for name in arrays}
    for name, arr in arrays.items():
        paths[name].write_bytes(arr.tobytes())
    live = tmp_path / 'live'
    live.mkdir()
    (live / 'live.lock').touch()
    (live / 'live.log').write_bytes(struct.pack('<8Q', 0x314C564152474E4D,
        1, 912345, count, 64, 2, 2, 0))
    (live / 'ordered-fields.json').write_text(json.dumps({
        'format': 'fissiondb-anchor-ordered-v1', 'fields': {'published_at': 'timestamp'}}))
    options = dict(live_dir=live, work_dir=tmp_path / 'proofs', **paths,
        expected_hashes={k: hashlib.sha256(p.read_bytes()).hexdigest() for k, p in paths.items()},
        block_rows=256, disk_reserve_bytes=0)
    return options, arrays


def read_store(path):
    """Independent format decoding, checksum checks and payload expansion."""
    raw = path.read_bytes()
    rr = builder.Roaring()
    header = struct.unpack('<8s9Q', raw[:80])
    magic, version, base_n, fingerprint, count, index_bytes, index_hash, payload_bytes, file_bytes, header_hash = header
    assert magic == b'FISBTG01' and version == 1 and fingerprint == 912345
    assert index_bytes == count * 280
    assert file_bytes == len(raw) == 80+index_bytes+payload_bytes
    assert header_hash == rr.xxh(raw[:72]) != 0
    assert index_hash == rr.xxh(raw[80:80+index_bytes])
    postings, references = {}, {}
    previous = b''
    for i in range(count):
        key, offset, size, checksum = struct.unpack_from('<256sQQQ', raw, 80+i*280)
        encoded, padding = key.split(b'\0', 1)
        assert encoded > previous and not any(padding)
        previous = encoded
        assert offset >= 80+index_bytes and size > 0 and offset+size <= len(raw)
        payload = raw[offset:offset+size]
        assert rr.xxh(payload) == checksum
        ids = rr.deserialize_ids(payload)
        assert len(ids) == len(set(map(int, ids))) and np.all(ids < base_n)
        name = encoded.decode()
        postings[name] = set(map(int, ids))
        references[name] = (offset, size, checksum)
    return postings, references


def reference_postings(arrays):
    expected = {}
    for doc in range(len(arrays['category'])):
        tags = encode_meta({'bench_group2': 'g'+str(arrays['category'][doc])})
        if arrays['presence'][doc]:
            tags += _anchor_ordered.encode({'published_at': int(arrays['dates'][doc])},
                                           {'published_at': 'timestamp'})
        for key in tags:
            expected.setdefault(key, set()).add(doc)
    return expected


def test_exact_grouping_portable_format_and_aliases(tmp_path):
    options, arrays = fixture(tmp_path)
    source_before = {key: builder.identity(options[key]) for key in arrays}
    header_before = (options['live_dir'] / 'live.log').read_bytes()
    report = builder.build(**options)
    postings, references = read_store(options['live_dir'] / 'base-tags.bin')
    assert postings == reference_postings(arrays)
    assert report['base_n'] == len(arrays['category'])
    assert report['grouped_bytes'] == int(arrays['presence'].sum())*4
    assert report['unique_payloads'] < report['entries']//2
    # Distinct keys with identical membership must reuse their payload bytes.
    by_membership = {}
    for key, ids in postings.items():
        membership = frozenset(ids)
        if membership in by_membership:
            assert references[key] == references[by_membership[membership]]
        by_membership[membership] = key
    assert (options['live_dir'] / 'live.log').read_bytes() == header_before
    assert {key: builder.identity(options[key]) for key in arrays} == source_before
    assert json.loads((options['work_dir'] / 'report.json').read_text())['status'] == 'complete'
    # Groups are sorted by value, and each individual value group has ascending IDs.
    grouped = np.fromfile(report['grouped_ids'], '<u4')
    assert np.array_equal(np.sort(grouped), np.flatnonzero(arrays['presence']).astype('<u4'))
    for value in np.unique(arrays['dates'][arrays['presence'] != 0]):
        actual = grouped[arrays['dates'][grouped] == value]
        assert np.array_equal(actual, np.flatnonzero((arrays['dates'] == value) & (arrays['presence'] != 0)))
    with pytest.raises(FileExistsError):
        builder.build(**options)


@pytest.mark.parametrize('condition', [
    {'gte': -1, 'lt': 1700000000000000}, {'gt': 2**53, 'lte': 2**63-1},
    {'eq': -2**63}, {'in': [-1, 0, 1, 2**53+1]}, {'exists': True},
    {'gte': 7, 'lte': -7}, {'lt': -2**63}, {'gt': 2**63-1},
])
def test_compiled_ranges_match_raw_predicates(tmp_path, condition):
    options, arrays = fixture(tmp_path, count=777)
    builder.build(**options)
    postings, _ = read_store(options['live_dir'] / 'base-tags.bin')
    keys, groups = _anchor_ordered.compile({'published_at': condition}, {'published_at': 'timestamp'})
    assert groups == [len(keys)]
    selected = set().union(*(postings.get(key, set()) for key in keys))
    def match(value):
        for op, endpoint in condition.items():
            if op == 'gte' and value < endpoint: return False
            if op == 'gt' and value <= endpoint: return False
            if op == 'lte' and value > endpoint: return False
            if op == 'lt' and value >= endpoint: return False
            if op == 'eq' and value != endpoint: return False
            if op == 'in' and value not in endpoint: return False
        return True
    expected = {i for i in range(len(arrays['dates']))
                if arrays['presence'][i] and match(int(arrays['dates'][i]))}
    assert selected == expected


def test_missing_dates_and_failure_preservation(tmp_path):
    options, arrays = fixture(tmp_path, all_missing=True)
    report = builder.build(**options)
    postings, _ = read_store(options['live_dir'] / 'base-tags.bin')
    assert postings == reference_postings(arrays)
    assert report['present_documents'] == report['grouped_bytes'] == 0
    assert not any(key.startswith('#ord:') for key in postings)
    other = tmp_path / 'bad'
    other.mkdir()
    options, _ = fixture(other)
    options['expected_hashes']['dates'] = '0'*64
    with pytest.raises(ValueError, match='Source SHA mismatch'):
        builder.build(**options)
    assert not (options['live_dir'] / 'base-tags.bin').exists()
    assert (options['work_dir'] / 'failed.json').exists()
    with pytest.raises(FileExistsError):
        builder.build(**options)


def test_refuse_concurrency_nonempty_journal_and_cardinality(tmp_path):
    options, _ = fixture(tmp_path)
    with (options['live_dir'] / 'live.lock').open('rb') as locked:
        fcntl.flock(locked, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(BlockingIOError):
            builder.build(**options)
    assert not options['work_dir'].exists()
    log = options['live_dir'] / 'live.log'
    log.write_bytes(log.read_bytes()+b'not-an-empty-overlay')
    with pytest.raises(ValueError, match='before any live record'):
        builder.build(**options)
    log.write_bytes(log.read_bytes()[:64])
    with pytest.raises(ValueError, match='cardinality'):
        builder.build(**options, max_values=2)
    assert (options['work_dir'] / 'failed.json').exists()
    assert not (options['live_dir'] / 'base-tags.bin').exists()


def test_disk_reserve_refuses_before_creating_attempt(tmp_path):
    options, _ = fixture(tmp_path)
    options['disk_reserve_bytes'] = 1 << 60
    with pytest.raises(OSError, match='Disk admission failed'):
        builder.build(**options)
    assert not options['work_dir'].exists()
    assert not (options['live_dir'] / 'base-tags.bin').exists()
