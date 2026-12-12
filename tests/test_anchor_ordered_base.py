"""Ordered metadata on a private overlay over an unchanged static vector base."""
import hashlib
import os
from pathlib import Path
import struct
import subprocess

import numpy as np
import pytest

from fissiondb import AnchorIndex
from fissiondb._anchor_schema import load


ROOT = Path(__file__).resolve().parents[1]


def identities(root):
    return {str(p.relative_to(root)): (p.stat().st_size, p.stat().st_mtime_ns,
                                      hashlib.sha256(p.read_bytes()).hexdigest())
            for p in root.rglob('*') if p.is_file()}


@pytest.fixture(scope='module')
def frozen(tmp_path_factory):
    root = tmp_path_factory.mktemp('ordered-static-base')
    data = np.random.default_rng(815).normal(size=(96, 128)).astype(np.float32)
    data /= np.linalg.norm(data, axis=1)[:, None]
    data = data.astype(np.float16)
    base = root / 'base.f16bin'
    base.write_bytes(struct.pack('<II', *data.shape) + data.tobytes())
    index = root / 'index'
    index.mkdir()
    subprocess.run([str(ROOT / 'fissiondb-engine'), 'abuild', str(base), str(index), '8',
                    '--m', '2', '--eps', '999', '--tqbits', '1', '--seed', '52'],
                   check=True, capture_output=True, env={**os.environ, 'OMP_NUM_THREADS': '1'})
    with AnchorIndex(index, base) as handle:
        handle.build_residual(root / 'residual')
    return root, data.astype(np.float32), identities(root)


def open_base(frozen, live, **kwargs):
    root = frozen[0]
    return AnchorIndex(root / 'index', root / 'base.f16bin',
                       residual_dir=root / 'residual', live_dir=live,
                       fission_cell_capacity=64, auto_pack_bytes=0, **kwargs)


def test_fresh_overlay_declares_types_updates_deletes_and_reopens(frozen, tmp_path):
    root, data, original = frozen
    live = tmp_path / 'private-live'
    with open_base(frozen, live, ordered_fields={'date': 'timestamp'}) as index:
        assert index.count == len(data)
        assert index.stats()['journal_bytes'] == 64
        assert index.fission_stats['records'] == 0  # No base vector reingestion.
        with index.context(nprobe=8, rerank=32) as query:
            assert list(query.search(data[0], where={'date': {'exists': True}})[0]) == []
            index.set_metadata(0, {'category': 'news', 'date': -1})
            index.set_metadata(1, {'category': 'news', 'date': 0})
            index.set_metadata(2, {'category': 'sport', 'date': 1})
            assert set(query.search(data[0], where={'category': 'news', 'date': {'gte': -1}})[0]) == {0, 1}
            index.update(0, data[10], {'category': 'news', 'date': 2**53 + 1})
            index.delete(1)
            new_id = index.insert(data[11], {'category': 'news', 'date': 2**53 + 2})
            assert new_id == len(data)
            assert list(query.search(data[0], where={'date': {'eq': -1}})[0]) == []
            assert list(query.search(data[0], where={'date': {'eq': 0}})[0]) == []
            assert list(query.search(data[10], where={'date': {'eq': 2**53 + 1}})[0]) == [0]
            assert set(query.search(data[0], where={'category': 'news', 'date': {'gt': 2**53}})[0]) == {0, new_id}
        index.flush_fission()
    with open_base(frozen, live) as index:
        assert dict(index.ordered_fields) == {'date': 'timestamp'}
        assert index.count == len(data) + 1
        assert index.deleted_count == 1
        with index.context(nprobe=8, rerank=32) as query:
            assert set(query.search(data[0], where={'category': 'news', 'date': {'gt': 2**53}})[0]) == {0, new_id}
            assert list(query.search(data[0], where={'date': {'eq': 0}})[0]) == []
        page = index.documents(where={'date': {'eq': 2**53 + 1}})
        assert [(r['id'], r['metadata']['date']) for r in page['rows']] == [(0, 2**53 + 1)]
    assert identities(root) == original


@pytest.mark.parametrize('operation', ['metadata', 'update', 'delete', 'insert'])
def test_existing_legacy_overlay_cannot_gain_ordered_interpretation(frozen, tmp_path, operation):
    root, data, original = frozen
    live = tmp_path / 'legacy-live'
    with open_base(frozen, live) as index:
        if operation == 'metadata':
            index.set_metadata(0, {'date': 20261205})
        elif operation == 'update':
            index.update(0, data[1])
        elif operation == 'delete':
            index.delete(0)
        else:
            index.insert(data[1])
        assert index.stats()['journal_bytes'] > 64
    with pytest.raises(ValueError, match='fresh private overlay'):
        open_base(frozen, live, ordered_fields={'date': 'timestamp'})
    assert not (live / 'ordered-fields.json').exists()
    with open_base(frozen, live) as index:
        assert not index.ordered_fields
        if operation == 'metadata':
            with index.context(nprobe=8, rerank=32) as query:
                assert list(query.search(data[0], where={'date': 20261205})[0]) == [0]
    assert identities(root) == original


def test_missing_declaration_on_populated_base_overlay_fails_closed(frozen, tmp_path):
    root, _, original = frozen
    live = tmp_path / 'missing-schema-live'
    with open_base(frozen, live, ordered_fields={'date': 'timestamp'}) as index:
        index.set_metadata(0, {'date': -1})
    (live / 'ordered-fields.json').unlink()
    with pytest.raises(ValueError, match='Missing ordered metadata declaration'):
        open_base(frozen, live)
    with pytest.raises(ValueError, match='fresh private overlay'):
        open_base(frozen, live, ordered_fields={'date': 'timestamp'})
    assert not (live / 'ordered-fields.json').exists()
    assert identities(root) == original


def test_private_loader_requires_native_empty_journal_evidence(tmp_path):
    for journal_bytes in (None, 0, 63, 65, 4096):
        with pytest.raises(ValueError):
            load(tmp_path, {'date': 'timestamp'}, 113_520_750, {}, journal_bytes=journal_bytes)
        assert not (tmp_path / 'ordered-fields.json').exists()
    assert load(tmp_path, {'date': 'timestamp'}, 113_520_750, {}, journal_bytes=64) == {'date': 'timestamp'}
