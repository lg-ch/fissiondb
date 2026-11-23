"""Small real O_DIRECT fixtures for shared, independently owned search sessions."""
from concurrent.futures import ThreadPoolExecutor
import importlib.util
from pathlib import Path
import shutil
import threading

import numpy as np
import pytest

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('sessions_mask_fixture', HERE / 'test_static_live_mask.py')
MASK = importlib.util.module_from_spec(spec)
spec.loader.exec_module(MASK)
libraries, source, built = MASK.libraries, MASK.source, MASK.built
range_columns = MASK.range_columns

COUNTERS = ('stage1_reads', 'stage1_bytes', 'stage1_scored', 'stage2_reads',
            'stage2_bytes', 'stage2_scored', 'rerank_reads', 'rerank_bytes')


def assert_same(actual, expected):
    np.testing.assert_array_equal(actual[0], expected[0])
    np.testing.assert_array_equal(actual[1], expected[1])
    for key in COUNTERS:
        assert actual[2][key] == expected[2][key], key
    for key, value in actual[2]['metadata'].items():
        if isinstance(value, int) and not key.endswith('_ns'):
            assert value == expected[2]['metadata'][key], key


@pytest.mark.parametrize('paged', [False, True])
def test_fork_shares_immutable_data_and_survives_parent_close(built, source, range_columns, paged):
    parent = MASK.opened(built, source, range_columns, paged)
    child = grandchild = None
    try:
        query = source[4][3]
        mask = MASK.assignments(parent, lambda doc: doc % 7 == 0)
        where = {'group': {'in': [1, 3]}, 'integer': {'gte': -500, 'lt': 500}}
        expected = parent.search(query, where=where, excl_assignments=mask)
        identity = parent.binding_fingerprint()
        single = parent.session_memory()
        assert single['sessions'] == 1
        assert 16*1024**2 <= single['private_bytes'] < 17*1024**2
        child = parent.fork()
        assert child._handle != parent._handle
        assert child.fields is parent.fields and child._pages == parent._pages
        assert child.index is child and child.index.rerank == parent.rerank
        assert child.session_memory() == dict(single, sessions=2)
        parent.close()
        parent.close()
        with pytest.raises(RuntimeError, match='closed'):
            parent.fork()
        with pytest.raises(RuntimeError, match='closed'):
            parent.search(query)
        assert child.binding_fingerprint() == identity
        retired = dict(single, shared_bytes=single['shared_bytes'] + single['private_bytes']-16*1024**2)
        assert child.session_memory() == retired
        assert_same(child.search(query, where=where, excl_assignments=mask), expected)
        grandchild = child.fork()
        child.close()
        assert grandchild.session_memory() == retired
        assert_same(grandchild.search(query, where=where, excl_assignments=mask), expected)
        assert len(list(grandchild.iter_assignments())) == 3072
        raw = grandchild.normalize_vector_f16(query)
        assert grandchild.score_f16_batch(query, raw)[0] > 0.99999
    finally:
        for session in (parent, child, grandchild):
            if session is not None:
                session.close()


@pytest.mark.parametrize('paged', [False, True])
def test_four_concurrent_sessions_preserve_results_and_work(built, source, range_columns, paged, monkeypatch):
    parent = MASK.opened(built, source, range_columns, paged)
    sessions = [parent]
    try:
        mask = MASK.assignments(parent, lambda doc: doc % 9 == 0)
        cases = [(source[4][i], where) for i, where in enumerate((
            None, {'group': {'in': [1, 3]}}, {'integer': {'lt': -20}},
            {'group': 4, 'integer': {'gte': 0}}))]
        expected = [parent.search(q, where=where, excl_assignments=mask) for q, where in cases]
        sessions.extend(parent.fork() for _ in range(3))
        # All four independent Python session locks must be held at once before
        # any native call starts; ctypes then releases the GIL during the call.
        import hybrid_api
        original = hybrid_api.search_where
        barrier = threading.Barrier(4)
        def synchronized(*args, **kwargs):
            barrier.wait(timeout=20)
            return original(*args, **kwargs)
        monkeypatch.setattr(hybrid_api, 'search_where', synchronized)
        def worker(index):
            session = sessions[index]
            for repeat in range(4):
                case = (index+repeat) % 4
                query, where = cases[case]
                assert_same(session.search(query, where=where, excl_assignments=mask), expected[case])
        with ThreadPoolExecutor(4) as pool:
            list(pool.map(worker, range(4)))
        assert parent.session_memory()['sessions'] == 4
        # Releasing children leaves the original fully usable and all metadata
        # alive. This also covers the reverse close order from the previous test.
        for session in sessions[1:]:
            session.close()
        monkeypatch.setattr(hybrid_api, 'search_where', original)
        assert parent.session_memory()['sessions'] == 1
        assert_same(parent.search(cases[0][0], excl_assignments=mask), expected[0])
    finally:
        for session in sessions:
            session.close()


def test_fork_close_race_is_serialized_and_releases_descriptors(built, source, range_columns):
    before = len(list(Path('/proc/self/fd').iterdir()))
    for _ in range(8):
        parent = MASK.opened(built, source, range_columns, True)
        barrier = threading.Barrier(2)
        def fork():
            barrier.wait(timeout=20)
            try:
                return parent.fork()
            except RuntimeError as exc:
                assert 'closed' in str(exc)
        def close():
            barrier.wait(timeout=20)
            parent.close()
        with ThreadPoolExecutor(2) as pool:
            future, closer = pool.submit(fork), pool.submit(close)
            child = future.result(); closer.result()
        if child is not None:
            try:
                assert len(child.search(source[4][0])[0]) == 10
            finally:
                child.close()
        parent.close()
    assert len(list(Path('/proc/self/fd').iterdir())) == before


def test_fork_configuration_is_independent_and_wrong_owner_rejected(built, source, range_columns):
    with MASK.opened(built, source, range_columns, True) as parent:
        with parent.fork() as child, MASK.opened(built, source, range_columns, True) as other:
            child.probes, child.pool, child.rerank = 2, 128, 32
            assert (parent.probes, parent.pool, parent.rerank) == (9, 8192, 1536)
            # Different native IO settings are private too. Both paths still
            # produce the exact scores with the same complete candidate budget.
            child.probes, child.pool, child.rerank = parent.probes, parent.pool, parent.rerank
            assert parent.lib.rc_configure_io(parent._handle, 0, 16, 0, 0) == 0
            expected = parent.search(source[4][0], where={'group': 1})
            actual = child.search(source[4][0], where={'group': 1})
            np.testing.assert_array_equal(actual[0], expected[0])
            np.testing.assert_array_equal(actual[1], expected[1])
            # Reopening the same files is not a shared owner. A foreign sidecar
            # must still be rejected rather than accidentally bypass identity.
            with pytest.raises(OSError):
                MASK.search_where(child.lib, child._handle, source[4][0], other.fields,
                    {'group': 1}, pages=child._pages, probes=9, pool=8192, rerank=1536)


@pytest.mark.parametrize('damaged', ['prefix.bin', 'suffix.bin'])
def test_late_checksum_failure_is_private_to_the_session(built, source, tmp_path, damaged):
    # Damage one cell of a disposable copy before opening. A query routed to
    # that cell must fail, while its sibling keeps serving an unaffected cell.
    copy = tmp_path / 'corrupt'
    shutil.copytree(built[0], copy)
    with (copy / damaged).open('r+b') as stream:
        byte = stream.read(1)
        stream.seek(0); stream.write(bytes([byte[0] ^ 1]))
    with MASK.opened((copy, built[1], built[2]), source) as parent:
        parent.probes = 1
        anchors = np.fromfile(source[1] / 'anchors.bin', '<f4').reshape(9, 1024)
        expected = parent.search(anchors[1])
        assert expected[2]['stage1_scored'] == 384
        with parent.fork() as child:
            barrier = threading.Barrier(2)
            def bad_query():
                barrier.wait(timeout=20)
                with pytest.raises(OSError):
                    child.search(anchors[0])
            def good_queries():
                barrier.wait(timeout=20)
                for _ in range(4):
                    assert_same(parent.search(anchors[1]), expected)
            with ThreadPoolExecutor(2) as pool:
                bad = pool.submit(bad_query); good = pool.submit(good_queries)
                bad.result(); good.result()
        assert parent.session_memory()['sessions'] == 1
        assert_same(parent.search(anchors[1]), expected)
