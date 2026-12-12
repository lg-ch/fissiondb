"""Fail-closed immutable postings and query snapshots, using tiny private bases."""
import struct

import pytest
from fissiondb import AnchorIndex
from test_fission_base_tags_delivery import frozen_metadata, residual, write_base_tags, _xxh64, START


def test_snapshot_matches_filtered_locked_state_and_reopen(frozen_metadata):
    kwargs, vectors = frozen_metadata
    with AnchorIndex(**kwargs) as index:
        with index.context(nprobe=32, rerank=5120) as query:
            _, _, stats = query.search(vectors[0])
            assert stats['snapshot'] == dict(count=len(vectors), journal_bytes=64,
                                            deleted_count=0, filter_cardinality=None)
            index.delete(0)
            _, _, stats = query.search(vectors[0], allowed_ids=[0, 1, 2, 3], where={'category':'a'})
            assert stats['snapshot'] == dict(count=len(vectors), journal_bytes=index.stats()['journal_bytes'],
                                            deleted_count=1, filter_cardinality=1)
            index.set_metadata(2, {})
            ids, _, stats = query.search(vectors[0], allowed_ids=[0, 1, 2, 3], where={'category':'a'})
            assert len(ids) == 0 and stats['snapshot']['filter_cardinality'] == 0


@pytest.mark.parametrize('requested', [None, {'published_at':'timestamp'}, {'published_at':'int64'}])
def test_missing_schema_never_reinterprets_base_metadata(frozen_metadata, requested):
    kwargs, _ = frozen_metadata
    (kwargs['live_dir']/'ordered-fields.json').unlink()
    with pytest.raises(ValueError):
        AnchorIndex(**kwargs, ordered_fields=requested)
    assert not (kwargs['live_dir']/'ordered-fields.json').exists()


def test_base_tags_cannot_attach_after_any_journal_record(frozen_metadata):
    kwargs, _ = frozen_metadata
    path = kwargs['live_dir']/'base-tags.bin'
    data = path.read_bytes()
    path.unlink()
    with AnchorIndex(**kwargs) as index:
        index.set_metadata(0, {'category':'existing'})
    path.write_bytes(data)
    before = (kwargs['live_dir']/'live.log').read_bytes()
    with pytest.raises(OSError):
        AnchorIndex(**kwargs)
    assert (kwargs['live_dir']/'live.log').read_bytes() == before


@pytest.mark.parametrize('kind', ['index', 'header', 'binding'])
def test_corrupt_index_header_or_replaced_bound_store_refused(frozen_metadata, kind):
    kwargs, vectors = frozen_metadata
    path = kwargs['live_dir']/'base-tags.bin'
    if kind == 'binding':
        with AnchorIndex(**kwargs):
            pass
    path.chmod(0o600)
    if kind == 'binding':
        header = (kwargs['live_dir']/'live.log').read_bytes()
        write_base_tags(path, {'category=replacement':[0]}, len(vectors),
                        struct.unpack_from('<Q', header, 16)[0])
        with pytest.raises(OSError):
            AnchorIndex(**kwargs)
        return
    data = bytearray(path.read_bytes())
    if kind == 'index':
        data[80] ^= 1
    else:
        data[48] ^= 1  # Index hash, covered by header hash and journal binding.
        if kind == 'binding':
            data[72:80] = struct.pack('<Q', _xxh64(bytes(data[:72])))
    path.write_bytes(data)
    with pytest.raises(OSError):
        AnchorIndex(**kwargs)


@pytest.mark.parametrize('bad_ids', [False, True])
def test_payload_checksum_and_ids_are_checked_on_read(frozen_metadata, bad_ids):
    kwargs, vectors = frozen_metadata
    path = kwargs['live_dir']/'base-tags.bin'
    header = (kwargs['live_dir']/'live.log').read_bytes()
    fingerprint = struct.unpack_from('<Q', header, 16)[0]
    path.chmod(0o600)
    write_base_tags(path, {'category=bad':[len(vectors) if bad_ids else 0]}, len(vectors), fingerprint)
    if not bad_ids:
        path.chmod(0o600)
        data = bytearray(path.read_bytes())
        data[-1] ^= 1
        path.write_bytes(data)
    with AnchorIndex(**kwargs) as index:
        with index.context(nprobe=32, rerank=5120) as query:
            with pytest.raises(OSError):
                query.search(vectors[0], where={'category':'bad'})


def test_fission_compaction_really_rewrites_and_preserves_base_masks(frozen_metadata):
    kwargs, vectors = frozen_metadata
    kwargs = dict(kwargs, fission_cell_capacity=64, fission_max_cells=128)
    with AnchorIndex(**kwargs) as index:
        for step in range(32):
            index.set_metadata(0, {'category':'changed', 'published_at':START+step})
        index.update(2, -vectors[2], {'category':'new', 'published_at':START+90})
        added = index.insert(vectors[0], {'category':'inserted', 'published_at':START})
        index.delete(4)
        before = index.stats()['journal_bytes']
        index.compact()
        assert index.stats()['journal_bytes'] < before
        assert index.documents(start_id=0, limit=1)['rows'][0]['metadata'] == {
            'category':'changed', 'published_at':START+31}
        assert 'category=changed' in index.keys()
    with AnchorIndex(**kwargs) as index:
        with index.context(nprobe=32, rerank=5120) as query:
            for doc_id, category in ((0,'changed'), (2,'new'), (added,'inserted')):
                ids, _, stats = query.search(vectors[0], allowed_ids=[doc_id], where={'category':category})
                assert list(ids) == [doc_id]
                assert stats['snapshot']['filter_cardinality'] == 1
            ids, _, stats = query.search(vectors[0], allowed_ids=[0,2,4], where={'category':'a'})
            assert len(ids) == 0
        assert index.stats()['fission']['records'] > 0
