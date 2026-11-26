"""Pattern resolution, resource totals, safe deletion and bounded fan-out."""
import os
import threading
import time

import numpy as np
import pytest

from fissiondb import AnchorIndex
from fissiondb.console import Catalog, disk_usage
from fissiondb.mapping import IndexMapping
from fissiondb.query import compile_query


def create(cat,name,*,model='test-embedding-v1',dim=64,load=False):
    path=cat.roots[0]/name
    with AnchorIndex.create(path,dim,auto_pack_bytes=0) as index:
        rows=np.random.default_rng(179).normal(size=(12,dim)).astype('f4')
        index.insert_batch(rows,[{'category':'yes'}]*len(rows),group_commit=True)
    IndexMapping(dim,model,{'category':'keyword'}).save(path/'mapping.json')
    entry=cat.register(path)
    if load:
        entry.index=AnchorIndex(path,path/'base.f16bin',live_dir=path/'live',residual_dir=path/'residual',auto_pack_bytes=0)
        entry.state='loaded'
    return entry,rows


@pytest.fixture
def catalog(tmp_path):
    root=tmp_path/'collections';root.mkdir()
    cat=Catalog([root],tmp_path/'catalog.json')
    yield cat
    cat.close()


def test_pattern_inventory_counts_shared_disk_once(catalog):
    a,_=create(catalog,'news-2025');b,_=create(catalog,'news-2026');create(catalog,'manuals')
    (a.path/'shared').write_bytes(b'x'*8192)
    os.link(a.path/'shared',b.path/'shared')
    inventory=catalog.inventory('news-*')
    assert [r['name'] for r in inventory['indexes']]==['news-2025','news-2026']
    assert inventory['catalog_count']==3 and inventory['totals']['indexes']==2
    assert inventory['totals']['tracked_bytes']==0 and inventory['totals']['tracked_indexes']==0
    assert inventory['process']['rss_bytes']>0
    assert sum(r['disk']['logical_bytes'] for r in inventory['indexes'])-inventory['totals']['logical_bytes']==8192
    assert catalog.inventory('NO-*')['indexes']==[]
    with pytest.raises(ValueError):catalog.resolve('../*')
    with pytest.raises(ValueError):catalog.resolve('[ab]*')


def test_delete_frozen_selection_does_not_include_new_matches(catalog):
    old,_=create(catalog,'expired-a');keep,_=create(catalog,'keep')
    preview=catalog.preview_delete('expired-*')
    newcomer,_=create(catalog,'expired-b')
    with pytest.raises(ValueError,match='confirmation'):
        catalog.confirm_delete(preview['token'],'yes')
    assert old.path.exists()
    result=catalog.confirm_delete(preview['token'],'DELETE')
    assert result['deleted']==[old.id] and not old.path.exists()
    assert keep.path.exists() and newcomer.path.exists()
    with pytest.raises(ValueError,match='expired|used'):
        catalog.confirm_delete(preview['token'],'DELETE')
    reopened=Catalog(catalog.roots,catalog.state_path)
    assert {e.name for e in reopened.entries.values()}=={'keep','expired-b'}
    reopened.close()


def test_delete_refuses_loaded_external_writer_and_changed_directory(catalog):
    entry,_=create(catalog,'news',load=True)
    with pytest.raises(ValueError,match='Unload'):catalog.preview_delete('news')
    entry.index.close();entry.index=None;entry.state='unloaded'
    preview=catalog.preview_delete('news')
    external=AnchorIndex(entry.path,entry.path/'base.f16bin',live_dir=entry.path/'live',residual_dir=entry.path/'residual',auto_pack_bytes=0)
    try:
        with pytest.raises(ValueError,match='another process|Directory changed'):
            catalog.confirm_delete(preview['token'],'DELETE')
    finally:external.close()
    assert entry.path.exists()
    preview=catalog.preview_delete('news')
    (entry.path/'new-file').write_text('changed after preview')
    with pytest.raises(ValueError,match='changed'):catalog.confirm_delete(preview['token'],'DELETE')
    assert entry.path.exists()


def test_delete_refuses_symlink_replacement_and_root(catalog,tmp_path):
    entry,_=create(catalog,'news')
    preview=catalog.preview_delete('news')
    moved=entry.path.with_name('moved');entry.path.rename(moved)
    outsider=tmp_path/'outside';outsider.mkdir();(outsider/'precious').write_text('keep')
    entry.path.symlink_to(outsider,target_is_directory=True)
    with pytest.raises(ValueError):catalog.confirm_delete(preview['token'],'DELETE')
    assert (outsider/'precious').read_text()=='keep' and moved.exists()


def test_delete_expiration_and_rename_between_check_and_removal(catalog,monkeypatch):
    entry,_=create(catalog,'news')
    preview=catalog.preview_delete('news')
    catalog.delete_plans[preview['token']]['expires']=time.monotonic()-1
    with pytest.raises(ValueError,match='expired'):catalog.confirm_delete(preview['token'],'DELETE')
    preview=catalog.preview_delete('news')
    original=os.rename;replaced=[]
    def swap(src,dst,**kwargs):
        if src=='news' and str(dst).startswith('.fission-delete-') and not replaced:
            # Simulate a different directory arriving at the selected path.
            original(entry.path,entry.path.with_name('original-news'))
            entry.path.mkdir();(entry.path/'unapproved').write_text('preserve')
            replaced.append(True)
        return original(src,dst,**kwargs)
    monkeypatch.setattr(os,'rename',swap)
    with pytest.raises(OSError,match='no replacement was deleted'):
        catalog.confirm_delete(preview['token'],'DELETE')
    assert (entry.path/'unapproved').read_text()=='preserve'
    assert entry.path.with_name('original-news').exists()


def test_multi_index_search_merges_scores_and_keeps_namespaced_ids(catalog):
    a,rows=create(catalog,'news-a',load=True);b,_=create(catalog,'news-b',load=True)
    compiled=compile_query('FROM "news-*" SEARCH VECTOR(vector=:v) WHERE category="yes" LIMIT 6',parameters={'v':rows[3].tolist()})
    request=compiled.to_dict();request['pattern']=request.pop('index_pattern',request.get('pattern','*'))
    result=catalog.search(request)
    assert len(result['hits'])==6 and set(result['indexes'])=={a.id,b.id}
    assert {h['index_id'] for h in result['hits'][:2]}=={a.id,b.id}
    assert [h['id'] for h in result['hits'][:2]]==[3,3]
    assert result['hits'][0]['score']==pytest.approx(1,abs=1e-5)
    assert all(x['score']>=y['score'] for x,y in zip(result['hits'],result['hits'][1:]))
    assert all(s['stats']['live']['direct_reads']==s['stats']['live']['code_reads'] for s in result['stats'])
    # Independent BM25 ranks are never silently fused.
    with pytest.raises(ValueError,match='vector search only|mapped text field'):
        catalog.search({'pattern':'news-*','mode':'text','text':'word'})


def test_search_rejects_mixed_models_missing_mapping_and_schema(catalog):
    a,rows=create(catalog,'news-a',load=True);b,_=create(catalog,'news-b',model='different-model',load=True)
    with pytest.raises(ValueError,match='incompatible'):
        catalog.search({'pattern':'news-*','vector':rows[0].tolist()})
    (b.path/'mapping.json').unlink()
    with pytest.raises(ValueError,match='persisted'):
        catalog.search({'pattern':'news-*','vector':rows[0].tolist()})
    with pytest.raises(ValueError):catalog.search({'pattern':'news-a','vector':rows[0].tolist(),'where':{'missing':'x'}})


def test_global_admission_is_bounded_before_runtime_dispatch(catalog):
    a,rows=create(catalog,'news-a')
    entered=threading.Event();release=threading.Event();calls=[]
    def executor(entries,request):
        calls.append(tuple(e.id for e in entries));entered.set();assert release.wait(3)
        return {'hits':[]}
    catalog.query_executor=executor;catalog.search_slots=threading.BoundedSemaphore(1)
    thread=threading.Thread(target=lambda:catalog.search({'pattern':'news-*','vector':rows[0].tolist()}));thread.start()
    assert entered.wait(1)
    try:
        with pytest.raises(BlockingIOError,match='capacity'):
            catalog.search({'pattern':'news-*','vector':rows[0].tolist()})
        assert calls==[(a.id,)]
    finally:release.set();thread.join()
    assert catalog.search({'pattern':'news-*','vector':rows[0].tolist()})=={'hits':[]}
