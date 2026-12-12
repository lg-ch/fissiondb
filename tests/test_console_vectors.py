"""Console vector workspace contracts against real native indexes over HTTP."""
import json
from urllib.request import urlopen

import numpy as np
import pytest
from test_console import console, wait


def create_live(api,cat,name='live-a'):
    body=dict(name=name,engine='anchor',mapping=dict(version=1,
        vector=dict(dimensions=64,model='console-test-v1',metric='cosine'),
        fields=dict(category='keyword',published_at='timestamp',sequence='int64',active='boolean')))
    code,result=api('/api/create',body)
    assert code==202,result
    wait(cat,result['job'])
    return result['id']


def test_live_crud_exact_dates_int64_pattern_and_reopen(console):
    root,cat,api,url=console
    key=create_live(api,cat)
    vector=np.random.default_rng(550).normal(size=64).tolist()
    document={'category':'science','published_at':'2026-12-06T12:00:00.000001Z',
              'sequence':9223372036854775807,'active':True}
    body={'vectors':[vector],'metadata_json':json.dumps([document]),'idempotency_keys':['first']}
    code,result=api(f'/api/indexes/{key}/insert',body)
    assert code==200 and result['ids']==[0] and result['visible'] and result['durable'],result
    assert api(f'/api/indexes/{key}/insert',body)[1]['ids']==[0]
    info=api(f'/api/indexes/{key}')[1]
    assert info['engine']=='anchor' and info['documents']==1 and info['visibility']=='immediate'
    assert info['ordered_fields']=={'published_at':'timestamp','sequence':'int64'}
    assert info['capabilities']['deferred_replica'] is False
    code,row=api(f'/api/indexes/{key}/documents/0?vector=full')
    assert code==200 and row['editable_document'],row
    exact=json.loads(row['document_json'])
    assert exact['sequence']==9223372036854775807 and exact['active'] is True
    assert len(row['vector'])==64
    assert np.dot(row['vector'],vector)/np.linalg.norm(vector)==pytest.approx(1,abs=1e-6)
    where={'category':'science','published_at':{'gte':'2026-12-06T12:00:00.000001Z','lt':'2026-12-06T12:00:00.000002Z'},'sequence':{'eq':9223372036854775807}}
    single={'vector':vector,'top_k':1,'where_json':json.dumps(where)}
    code,result=api(f'/api/indexes/{key}/search',single)
    assert code==200 and [h['id'] for h in result['hits']]==[0],result
    request={**single,'pattern':'live-*'}
    code,result=api('/api/search',request)
    assert code==200 and result['hits'][0]['index_id']==key,result
    group=cat.anchor_group
    assert api('/api/search',request)[0]==200 and cat.anchor_group is group
    assert group.stats()['contexts']['reused']>=1
    code,result=api(f'/api/indexes/{key}/documents',{'where':where})
    assert code==200 and result['rows'][0]['id']==0,result
    # Updating changes both the vector and full metadata; old filters no longer match.
    replacement={**exact,'category':'changed','published_at':'2026-12-07T00:00:00Z'}
    code,result=api(f'/api/indexes/{key}/update',{'doc_id':0,'vector':[-v for v in vector],'document_json':json.dumps(replacement)})
    assert code==200 and result['visible'],result
    code,result=api('/api/search',request)
    assert code==200 and result['hits']==[],result
    changed={**request,'where':{'category':'changed','sequence':{'eq':9223372036854775807}},'vector':[-v for v in vector]}
    changed.pop('where_json')
    assert api('/api/search',changed)[1]['hits'][0]['score']==pytest.approx(1,abs=1e-6)
    for action in ('unload','load'):
        code,result=api(f'/api/indexes/{key}/{action}',{});assert code==202;wait(cat,result['job'])
    assert group.stats()['closed']
    assert api('/api/search',changed)[1]['hits'][0]['id']==0
    code,result=api(f'/api/indexes/{key}/delete',{'doc_id':0})
    assert code==200 and result['visible'],result
    assert api('/api/search',changed)[1]['hits']==[]
    assert api(f'/api/indexes/{key}/documents/0?vector=full')[0]==404
    assert api(f'/api/indexes/{key}/update',{'doc_id':0,'vector':vector,'document':document})[0]==400
    assert api(f'/api/indexes/{key}/delete',{'doc_id':0})[0]==200
    for action in ('unload','load'):
        code,result=api(f'/api/indexes/{key}/{action}',{});wait(cat,result['job'])
    assert api('/api/search',changed)[1]['hits']==[]


def test_live_validation_and_unchanged_http_safety(console):
    root,cat,api,url=console;key=create_live(api,cat)
    vector=[1.0]+[0.0]*63
    assert api('/api/create',{'name':'bad','engine':'other','dim':64})[0]==400
    assert api('/api/create',{'name':'text','engine':'anchor','mapping':{'vector':{'dimensions':64,'model':'m'},'fields':{'body':'text'}}})[0]==400
    assert api(f'/api/indexes/{key}/update',{'doc_id':True,'vector':vector,'document':{}})[0]==400
    assert api(f'/api/indexes/{key}/delete',{'doc_id':1.5})[0]==400
    assert api(f'/api/indexes/{key}/insert',{'vectors':[vector],'metadata':[{'unknown':'x'}]})[0]==400
    assert api(f'/api/indexes/{key}/insert',{'vectors':[vector],'metadata_json':'[{"sequence":9223372036854775808}]'})[0]==400
    assert api(f'/api/indexes/{key}/insert',{'vectors':[vector]},headers={'Origin':'https://example.invalid'})[0]==403
    assert api(f'/api/indexes/{key}/insert',{'vectors':[vector]},headers={'Host':'evil.invalid'})[0]==403
    assert api(f'/api/indexes/{key}')[1]['documents']==0
    for asset in ('vectors.js','vectors.css'):
        with urlopen(url+'/'+asset) as response:assert response.status==200


def test_two_live_indexes_filtered_namespaced_search_and_budget_bounds(console):
    root,cat,api,url=console
    first=create_live(api,cat,'live-a');second=create_live(api,cat,'live-b')
    vector=[1.0]+[0.0]*63
    for key in (first,second):
        assert api(f'/api/indexes/{key}/insert',{'vectors':[vector],'metadata':[{'category':'yes','published_at':'2026-12-06T00:00:00Z'}]})[0]==200
    code,result=api('/api/search',{'pattern':'live-*','vector':vector,'top_k':2,'where':{'category':'yes','published_at':{'gte':'2026-12-06T00:00:00Z'}}})
    assert code==200 and {h['index_id'] for h in result['hits']}=={first,second},result
    assert all(h['id']==0 for h in result['hits'])
    assert result['consistency']=='per_index_snapshot'
    assert result['scheduler']['workers']==1
    with pytest.raises(ValueError):
        from fissiondb.console import Catalog
        Catalog([root],root/'bad.json',search_workers=0)


@pytest.mark.parametrize("multiple_text_fields",[False,True])
def test_mapped_editor_is_explicitly_published_and_preserves_full_document(console,multiple_text_fields):
    root,cat,api,url=console
    fields=dict(body='text',category='keyword',sequence='int64')
    if multiple_text_fields:fields['title']='text'
    code,result=api('/api/create',dict(name='mapped',engine='collection',mapping=dict(version=1,
        vector=dict(dimensions=64,model='m',metric='cosine'),fields=fields)))
    assert code==202;wait(cat,result['job']);key=result['id']
    vector=[1.0]+[0.0]*63
    document={'body':'A complete editable body','category':'yes','sequence':9223372036854775807}
    if multiple_text_fields:document['title']='Not reconstructible from the concatenation'
    code,result=api(f'/api/indexes/{key}/upsert',dict(doc_id=18,vector=vector,document=document,operation_id='edit-1'))
    assert code==200,result
    assert api(f'/api/indexes/{key}')[1]['visibility']=='published'
    assert api(f'/api/indexes/{key}/documents/18?vector=full')[0]==404
    code,result=api(f'/api/indexes/{key}/flush',{});wait(cat,result['job'])
    code,row=api(f'/api/indexes/{key}/documents/18?vector=full')
    assert code==200,row
    if multiple_text_fields:assert not row['editable_document'] and row['document_json'] is None
    else:assert row['editable_document'] and json.loads(row['document_json'])==document
    assert len(row['vector'])==64
