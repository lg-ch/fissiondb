"""A shared code snapshot changes IO, not cells, ranking or live correctness."""
import concurrent.futures
import numpy as np
import pytest
from fissiondb import AnchorIndex
from test_fission import ingest, reopen


def same(got, want):
    np.testing.assert_array_equal(got[0],want[0])
    np.testing.assert_array_equal(got[1],want[1])
    assert got[2]['entries']==want[2]['entries']


@pytest.mark.parametrize('dim',[128,768,1024])
def test_full_cache_is_shared_and_preserves_exact_codes(tmp_path,dim):
    x=np.random.default_rng(184).normal(size=(1200,dim)).astype(np.float32)
    root=tmp_path/'db'
    with AnchorIndex.create(root,dim,cell_capacity=128,auto_pack_bytes=0) as index:
        ingest(index,x);needed=index.residual_cache_stats
        assert needed['required_records']==2*len(x)
        assert needed['required_bytes']==32+16*index.fission_stats['cells']+84*2*len(x)
        assert needed['allocated_bytes']==0
        with index.context(nprobe=1536,rerank=1500) as ctx:
            reference=ctx.search(x[17]);assert reference[2]['live']['code_reads']>0
        original_owned=index.fission_stats['owned_bytes']
        original_memory=index.memory_bytes
        loaded=index.cache_residual_codes(needed['required_bytes'])
        assert loaded['allocated_bytes']==needed['required_bytes']
        assert loaded['payload_bytes']==84*2*len(x)
        assert index.memory_bytes==original_memory+loaded['allocated_bytes']
        assert index.stats()['residual_cache']==loaded
        assert index.fission_stats['owned_bytes']==original_owned+loaded['allocated_bytes']
        with index.context(nprobe=1536,rerank=1500) as a,index.context(nprobe=1536,rerank=1500) as b:
            for width,overlap,direct in [(1,False,False),(7,True,True),(64,True,True),(256,False,True)]:
                got=a.residual_io(batch_cells=width,overlap=overlap,direct=direct).search(x[17]);same(got,reference)
                assert got[2]['live']['code_reads']==got[2]['live']['direct_reads']==0
                assert got[2]['live']['rerank_reads']==len(x)
                assert got[2]['residual_cache']['cells']==index.fission_stats['cells']
                assert got[2]['residual_cache']['bytes']==84*got[2]['entries']
                assert got[2]['bytes']==len(x)*index.indexed_dim*4
            with concurrent.futures.ThreadPoolExecutor(2) as pool:
                futures=[pool.submit(q.search,x[17]) for q in (a,b)]
                for future in futures:same(future.result(timeout=10),reference)
            with pytest.raises(ValueError,match='Close query contexts'):index.cache_residual_codes(0)
        assert index.residual_cache_stats['allocated_bytes']==loaded['allocated_bytes']
        index.cache_residual_codes(0);assert index.memory_bytes==original_memory
        with index.context(nprobe=1536,rerank=1500) as ctx:
            after=ctx.search(x[17]);same(after,reference)
            assert after[2]['live']['direct_reads']==after[2]['live']['code_reads']>0
            assert after[2]['residual_cache']['cells']==0


def test_budget_accounting_and_empty_index(tmp_path):
    with AnchorIndex.create(tmp_path/'db',128,auto_pack_bytes=0) as index:
        assert index.cache_residual_codes(32)['allocated_bytes']==32
        index.cache_residual_codes(0)
        for invalid in (-1,2**64):
            with pytest.raises(ValueError):index.cache_residual_codes(invalid)
        with pytest.raises(TypeError):index.cache_residual_codes(1.5)
        x=np.random.default_rng(185).normal(size=(500,128)).astype(np.float32);ingest(index,x)
        n=index.residual_cache_stats['required_bytes']
        with pytest.raises(MemoryError):index.cache_residual_codes(n-1)
        assert index.residual_cache_stats['allocated_bytes']==0
        index.cache_residual_codes(n)
        with pytest.raises(MemoryError):index.cache_residual_codes(n-1)
        assert index.residual_cache_stats['allocated_bytes']==n
        with pytest.raises(ValueError):index.context(nprobe=1536,rerank=400,memory_bytes=n-1)
        with index.context(nprobe=1536,rerank=400,memory_bytes=n+32*1024*1024) as ctx:
            assert ctx.search(x[0])[2]['live']['code_reads']==0


def test_mutated_cells_use_mixed_cache_and_direct_io(tmp_path):
    x=np.random.default_rng(186).normal(size=(2200,128)).astype(np.float32)
    with AnchorIndex.create(tmp_path/'db',128,cell_capacity=256,auto_pack_bytes=0) as index:
        ingest(index,x[:2000]);index.cache_residual_codes(10_000_000)
        with index.context(nprobe=1536,rerank=3000) as ctx:
            assert ctx.search(x[2000])[2]['live']['code_reads']==0
            index.insert(x[2000]);index.flush_fission()
            mixed=ctx.search(x[2000]);io=mixed[2]['live']
            assert mixed[2]['residual_cache']['cells']>0 and io['direct_reads']==io['code_reads']>0
            assert index.residual_cache_stats['cached_records']<4000
        index.cache_residual_codes(0)
        with index.context(nprobe=1536,rerank=3000) as ctx:same(mixed,ctx.search(x[2000]))
        index.cache_residual_codes(10_000_000)
        before=index.fission_stats['cells'];index.set_fission_capacity(128);index.flush_fission()
        assert index.fission_stats['cells']>before
        with index.context(nprobe=1536,rerank=3000) as ctx:
            split=ctx.search(x[2000]);assert split[2]['live']['code_reads']>0
        index.cache_residual_codes(0)
        with index.context(nprobe=1536,rerank=3000) as ctx:same(split,ctx.search(x[2000]))
        index.cache_residual_codes(10_000_000)
        with index.context(nprobe=1536,rerank=3000) as ctx:assert ctx.search(x[0])[2]['live']['code_reads']==0


def test_updates_deletes_filters_compaction_and_reopen(tmp_path):
    root=tmp_path/'db';rng=np.random.default_rng(187);x=rng.normal(size=(6200,64)).astype(np.float32)
    with AnchorIndex.create(root,64,cell_capacity=128,auto_pack_bytes=0) as index:
        ingest(index,x,[{'group':'yes' if i<5400 else 'no'} for i in range(len(x))])
        index.cache_residual_codes(10_000_000)
        with index.context(nprobe=1536,rerank=8000) as ctx:
            before=ctx.search(x[123],where={'group':'yes'})
            assert before[2]['residual_cache']['cells']>0 and before[2]['live']['code_reads']==0
            index.update(17,rng.normal(size=64).astype(np.float32),{'group':'no'})
            index.update(5500,x[123]+.01*rng.normal(size=64).astype(np.float32),{'group':'yes'})
            for i in range(20,40):index.delete(i)
            index.flush_fission()
            mixed=ctx.search(x[123],where={'group':'yes'})
            assert not np.isin(mixed[0],list(range(20,40))+[17]).any()
            assert 5500 in mixed[0]
            # Small exact-filter shortcut resets the hit counters too.
            assert ctx.search(x[123],allowed_ids=[0,1,2])[2]['residual_cache']=={'cells':0,'bytes':0}
        index.cache_residual_codes(0)
        with index.context(nprobe=1536,rerank=8000) as ctx:same(mixed,ctx.search(x[123],where={'group':'yes'}))
        index.cache_residual_codes(10_000_000);index.compact()
        assert index.residual_cache_stats['allocated_bytes']==0
        with index.context(nprobe=1536,rerank=8000) as ctx:
            compacted=ctx.search(x[123],where={'group':'yes'})
            np.testing.assert_array_equal(compacted[0],mixed[0]);np.testing.assert_array_equal(compacted[1],mixed[1])
        index.cache_residual_codes(10_000_000)
    with reopen(root,auto_pack_bytes=0) as index:
        assert index.residual_cache_stats['allocated_bytes']==0
        with index.context(nprobe=1536,rerank=8000) as ctx:
            got=ctx.search(x[123],where={'group':'yes'})
            np.testing.assert_array_equal(got[0],mixed[0]);np.testing.assert_array_equal(got[1],mixed[1])


def test_loading_validates_checksums_and_failure_falls_back(tmp_path):
    x=np.random.default_rng(188).normal(size=(600,128)).astype(np.float32)
    with AnchorIndex.create(tmp_path/'db',128,auto_pack_bytes=0) as index:
        ingest(index,x);index.cache_residual_codes(10_000_000);index.pack_live()
        from fission_layout_fixture import read_layout
        layout=read_layout(tmp_path/'db');head=next(c[0] for c in layout[1] if c[2])
        path=tmp_path/'db/live/fission.codes';offset=head*512*84
        with path.open('r+b') as f:
            f.seek(offset);original=f.read(1);f.seek(offset);f.write(bytes([original[0]^1]))
        with pytest.raises(OSError):index.cache_residual_codes(10_000_000)
        assert index.residual_cache_stats['allocated_bytes']==0
        with path.open('r+b') as f:f.seek(offset);f.write(original)
        index.cache_residual_codes(10_000_000)
        with index.context(nprobe=1536,rerank=800) as ctx:assert ctx.search(x[0])[2]['live']['code_reads']==0


def test_one_document_keeps_anchor_specific_codes(tmp_path):
    import struct
    from fission_layout_fixture import read_layout
    x=np.random.default_rng(189).normal(size=(900,768)).astype(np.float32)
    with AnchorIndex.create(tmp_path/'db',768,cell_capacity=128,auto_pack_bytes=0) as index:
        ingest(index,x);index.pack_live();by_id={}
        for cell in read_layout(tmp_path/'db')[4]:
            for first in range(0,len(cell),84):
                record=cell[first:first+84];by_id.setdefault(struct.unpack_from('<I',record)[0],[]).append(record[12:80])
        assert all(len(codes)==2 for codes in by_id.values())
        assert sum(codes[0]!=codes[1] for codes in by_id.values())>len(x)//2
        assert index.cache_residual_codes(10_000_000)['cached_records']==2*len(x)


def test_cached_readers_during_live_splits(tmp_path):
    import threading
    x=np.random.default_rng(190).normal(size=(1100,64)).astype(np.float32)
    with AnchorIndex.create(tmp_path/'db',64,cell_capacity=64,auto_pack_bytes=0) as index:
        ingest(index,x[:600]);index.cache_residual_codes(10_000_000)
        barrier=threading.Barrier(3)
        def reader(ctx,doc):
            barrier.wait(timeout=10)
            for _ in range(12):
                ids,scores,stats=ctx.search(x[doc])
                assert ids[0]==doc and scores[0]>.9999
                assert stats['live']['direct_reads']==stats['live']['code_reads']
        def writer():
            barrier.wait(timeout=10);ingest(index,x[600:])
        with index.context(nprobe=1536,rerank=1200) as a,index.context(nprobe=1536,rerank=1200) as b:
            with concurrent.futures.ThreadPoolExecutor(3) as pool:
                jobs=[pool.submit(reader,a,1),pool.submit(reader,b,2),pool.submit(writer)]
                for job in jobs:job.result(timeout=25)
        assert index.count==1100
