"""Experimental rotating banks: prepared topology, exact snapshots and fail-closed export."""
import os
from pathlib import Path
import platform
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]

@pytest.fixture(scope='module')
def generation_library(tmp_path_factory):
    root = tmp_path_factory.mktemp('generation-library')
    library = root/'generation.so'
    flags = ['-march=armv8.2-a+dotprod+fp16'] if platform.machine() == 'aarch64' else ['-march=x86-64']
    subprocess.run(['cc','-O2',*flags,'-fPIC','-shared','-std=c11','-fopenmp',
        '-Wall','-Wextra','-Werror','-Wno-unused-parameter','-Wno-misleading-indentation',
        '-DFISSIONDB_EXPERIMENTAL_FROZEN_ROUTING','-DFISSIONDB_EXPERIMENTAL_FROZEN_FILTER_MASK',
        '-DFISSIONDB_EXPERIMENTAL_DEFERRED_GENERATION','-DFISSIONDB_TEST_GENERATION_FAILURES',
        str(ROOT/'src/anchor.c'),str(ROOT/'src/anchor_live.c'),
        str(ROOT/'experiments/frozen_ingest_graph/router.c'),
        '-lm','-fopenmp','-luring','-lroaring','-lxxhash','-lpthread','-lcurl','-o',str(library)],check=True)
    return library

SETUP = r'''
import concurrent.futures,ctypes as C,hashlib,json,os,shutil,sys,time,numpy as np
from pathlib import Path
from fissiondb import AnchorIndex
from fissiondb._anchor_native import _lib
root=Path(sys.argv[1]);db=root/'writer'
api=_lib.anchor_index_experimental_publish_generation
api.argtypes=[C.c_void_p,C.c_char_p,C.c_uint64,C.POINTER(C.c_uint64)];api.restype=C.c_int
stat=_lib.anchor_index_experimental_generation_stats
stat.argtypes=[C.c_void_p,C.POINTER(C.c_uint64)];stat.restype=C.c_int
x=np.random.default_rng(411).normal(size=(2048,64)).astype('f4')
def stats(index):
    out=(C.c_uint64*12)();assert stat(index._handle,out)==0;return list(out)
def export(index,bank,generation,expected=0):
    bank.mkdir(exist_ok=True)
    if bank.resolve()!=(db/'live').resolve() and (db/'live/ordered-fields.json').exists():shutil.copyfile(db/'live/ordered-fields.json',bank/'ordered-fields.json')
    index.flush_fission();out=(C.c_uint64*24)();rc=api(index._handle,str(bank).encode(),generation,out)
    assert rc==expected,(rc,expected,list(out));return list(out)
def openbank(bank):
    return AnchorIndex(db,db/'base.f16bin',residual_dir=db/'residual',live_dir=bank,auto_pack_bytes=0)
def snapshot(index):
    result=[]
    with index.context(nprobe=4096,rerank=4096,memory_bytes=64*1024*1024) as q:
        for query in x[[1,7,17,255]]:
            for where in (None,{'category':'a'},{'date':{'gte':50,'lt':200}}, {'category':'missing'}):
                ids,scores,s=q.search(query,top_k=20,where=where)
                result.append((ids.tolist(),scores.view('u4').tolist(),s['snapshot']))
    return result
sealed=('live.log','fission.codes','fission.state','fission.config','generation.seal')
def hashes(bank):return {name:hashlib.sha256((bank/name).read_bytes()).hexdigest() for name in sealed}
def ingest(index,start,end):
    for first in range(start,end,128):
        stop=min(first+128,end)
        ids=index.insert_batch(x[first:stop],metadata=[{'category':'a' if i%2 else 'b','date':i} for i in range(first,stop)],idempotency_keys=[f'id-{i}' for i in range(first,stop)],group_commit=True)
        assert list(ids)==list(range(first,stop))
def evidence(data):
    path=os.environ.get('FISSIONDB_GENERATION_TEST_EVIDENCE')
    if path:
        target=Path(path);target.mkdir(parents=True,exist_ok=True)
        (target/(root.name+'.json')).write_text(json.dumps(data,indent=2)+'\n')
'''

def run_code(library, tmp_path, code):
    env=dict(os.environ,PYTHONPATH=os.pathsep.join(map(str,(ROOT/'scripts',ROOT/'tests'))),FISSIONDB_ANCHOR_LIBRARY=str(library),
             OMP_NUM_THREADS='1',OPENBLAS_NUM_THREADS='1',FISSIONDB_INGEST_THREADS='1')
    r=subprocess.run([sys.executable,'-c',SETUP+code,str(tmp_path)],env=env,capture_output=True,text=True,timeout=180)
    assert r.returncode==0,r.stdout+r.stderr


def test_rotating_banks_exact_crud_idempotency_and_no_reindex(generation_library,tmp_path):
    run_code(generation_library,tmp_path,r'''
a=root/'bank-a';b=root/'bank-b';rows=[]
with AnchorIndex.create(db,64,cell_capacity=64,max_cells=256,auto_pack_bytes=0,ordered_fields={'date':'int64'}) as writer:
    ingest(writer,0,512);rows.append(export(writer,a,1));baseline=snapshot(writer);before=hashes(a)
    with openbank(a) as reader:
        observed=stats(reader);assert observed[:5]==[1,1,1,0,0],observed
        assert observed[5]>=512 and observed[6]>512*64*4 and observed[7]>0
        assert snapshot(reader)==baseline
        ingest(writer,512,1024);writer.update(7,-x[7],{'category':'a','date':100})
        writer.set_metadata(17,{'category':'b','date':999});writer.delete(1);writer.delete(1)
        rows.append(export(writer,b,2));changed=snapshot(writer)
        assert snapshot(reader)==baseline # Stable old generation despite writer updates and splits.
        assert reader.fission_stats['pending_cells']==0
        for mutation in (lambda:reader.insert(x[0]),lambda:reader.update(7,x[7]),
                         lambda:reader.delete(7),lambda:reader.set_metadata(7,{'category':'z'}),
                         reader.compact,reader.pack_live,lambda:reader.set_fission_capacity(128)):
            try:mutation()
            except (OSError,ValueError):pass
            else:raise AssertionError('readonly mutation accepted')
        # Export into an in-use bank refuses without altering sealed payload.
        export(writer,a,3,expected=-1);assert hashes(a)==before
    assert hashes(a)==before
    with openbank(b) as reader:assert snapshot(reader)==changed;assert stats(reader)[:5]==[1,2,1,0,0]
    # Header already v4 now; first bank catches up including header transition.
    rows.append(export(writer,a,3));assert rows[-1][17]&4
    with openbank(a) as reader:assert snapshot(reader)==changed
    ingest(writer,1024,1280);rows.append(export(writer,b,4));latest=snapshot(writer)
    assert rows[-1][5]==rows[1][2] and rows[-1][6]==rows[-1][2]-rows[1][2]
    assert rows[-1][6]<rows[-1][2] and rows[-1][7]==rows[1][2]
    with openbank(b) as reader:assert snapshot(reader)==latest;assert stats(reader)[:5]==[1,4,1,0,0]
    # Idempotency receipts survive prepared generation reopen. Lookup is readonly.
    with openbank(b) as reader:
        assert reader.insert(x[4],{'category':'b','date':4},idempotency_key='id-4')==4
        assert snapshot(reader)==latest
    rows.append(export(writer,b,5));assert rows[-1][6]==0 and rows[-1][10]==0
    evidence({'export_rows':rows,'reader_stats':observed,'exact_queries_per_snapshot':16,'passed':True})
''')


def test_failpoints_and_tamper_are_fail_closed(generation_library,tmp_path):
    run_code(generation_library,tmp_path,r'''
with AnchorIndex.create(db,64,cell_capacity=64,max_cells=256,auto_pack_bytes=0,ordered_fields={'date':'int64'}) as writer:
    writer.insert_batch(x[:256],group_commit=True)
    safe=root/'safe';export(writer,safe,1);saved=hashes(safe)
    for point in range(1,7):
        bank=root/f'failed-{point}';os.environ['FISSIONDB_TEST_GENERATION_FAIL']=str(point)
        export(writer,bank,point+1,expected=-1);del os.environ['FISSIONDB_TEST_GENERATION_FAIL']
        assert (bank/'generation.pending').exists()
        for action in (lambda:openbank(bank),lambda:export(writer,bank,50)):
            try:action()
            except (OSError,AssertionError):pass
            else:raise AssertionError('pending bank accepted')
        assert hashes(safe)==saved
        with openbank(safe) as reader:assert reader.count==256
    for name in ('live.log','fission.codes','fission.state','generation.seal'):
        bank=root/('corrupt-'+name.replace('.','-'));export(writer,bank,20)
        path=bank/name;data=bytearray(path.read_bytes());data[-1]^=1;path.write_bytes(data)
        try:openbank(bank)
        except OSError:pass
        else:raise AssertionError('corruption accepted '+name)
        before=hashes(bank);export(writer,bank,21,expected=-1)
        assert hashes(bank)==before and not(bank/'generation.pending').exists()
    evidence({'failpoints':6,'tamper_cases':4,'passed':True})
''')


def test_aliases_and_compaction_refresh(generation_library,tmp_path):
    run_code(generation_library,tmp_path,r'''
with AnchorIndex.create(db,64,cell_capacity=64,max_cells=256,auto_pack_bytes=0,ordered_fields={'date':'int64'}) as writer:
    writer.insert_batch(x[:256],group_commit=True);bank=root/'bank';first=export(writer,bank,1)
    # Source and hard-linked mutable banks must be rejected before publication.
    export(writer,db/'live',2,expected=-1)
    for name in ('live.log','fission.codes','fission.state','fission.config','live.rows'):
        alias=root/('alias-'+name.replace('.','-'));alias.mkdir()
        # A writer checkpoint is needed only for a state alias fixture.
        if name=='fission.state':writer.pack_live()
        os.link(db/'live'/name,alias/name)
        export(writer,alias,2,expected=-1);assert not(alias/'generation.pending').exists()
    writer.delete(3);writer.update(7,-x[7]);writer.compact()
    second=export(writer,bank,2);assert second[17]&2 and second[5]==0 and second[6]==second[2]
    baseline=snapshot(writer)
    with openbank(bank) as reader:assert snapshot(reader)==baseline;assert stats(reader)[:5]==[1,2,1,0,0]
    evidence({'first':first,'after_compaction':second,'passed':True})
''')


def test_real_sigkill_during_publication_preserves_active_reader(generation_library,tmp_path):
    child=SETUP+r'''
with AnchorIndex.create(db,64,cell_capacity=64,max_cells=256,auto_pack_bytes=0,ordered_fields={'date':'int64'}) as writer:
    ingest(writer,0,256);export(writer,root/'active',1)
    ingest(writer,256,512)
    os.environ['FISSIONDB_TEST_GENERATION_STOP']='2'
    export(writer,root/'interrupted',2)
raise AssertionError('Expected SIGKILL while stopped')
'''
    run_code(generation_library,tmp_path,'child_script='+repr(child)+r'''
import signal,subprocess
child=subprocess.Popen([sys.executable,'-c',child_script,str(root)],env=os.environ.copy(),stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
try:
    deadline=time.monotonic()+30
    while time.monotonic()<deadline:
        pid,state=os.waitpid(child.pid,os.WNOHANG|os.WUNTRACED)
        if pid:
            assert os.WIFSTOPPED(state),(pid,state)
            break
        time.sleep(.01)
    else:raise AssertionError('Child did not reach durable pending barrier')
    active=root/'active';interrupted=root/'interrupted'
    assert (interrupted/'generation.pending').exists()
    saved=hashes(active)
    with openbank(active) as reader:
        before=snapshot(reader);assert reader.count==256
        os.kill(child.pid,signal.SIGKILL);child.wait(timeout=10);assert child.returncode==-signal.SIGKILL
        assert snapshot(reader)==before and hashes(active)==saved
        try:openbank(interrupted)
        except OSError:pass
        else:raise AssertionError('Half-published killed generation opened')
    # The writer's acknowledged tail survives process death, separately from publication.
    with AnchorIndex(db,db/'base.f16bin',residual_dir=db/'residual',live_dir=db/'live',auto_pack_bytes=0) as writer:
        assert writer.count==512
        assert writer.insert(x[4],{'category':'b','date':4},idempotency_key='id-4')==4
        export(writer,root/'recovered',3)
    with openbank(root/'recovered') as reader:assert reader.count==512;assert stats(reader)[:5]==[1,3,1,0,0]
    evidence({'signal':9,'pending_preserved':True,'old_reader_survived':True,'writer_recovered_count':512,'passed':True})
finally:
    if child.poll() is None:child.kill();child.wait(timeout=10)
''')


def test_frozen_base_tags_and_large_filter_are_shared_coherently(generation_library,tmp_path):
    run_code(generation_library,tmp_path,r'''
import struct,subprocess
from test_fission_base_tags_delivery import write_base_tags
# A non-empty frozen base exercises category/date masks alongside live versions.
db.mkdir();base=db/'base.f16bin'
frozen=np.random.default_rng(413).normal(size=(5120,64)).astype('f4');frozen/=np.linalg.norm(frozen,axis=1,keepdims=True)
base.write_bytes(struct.pack('<II',5120,64)+frozen.astype('<f2').tobytes())
engine=Path(__import__('fissiondb').__file__).resolve().parents[2]/'fissiondb-engine'
subprocess.run([str(engine),'abuild',str(base),str(db),'32','--m','2','--eps','999','--tqbits','1','--seed','52'],check=True,capture_output=True)
with AnchorIndex(db,base) as idx:idx.build_residual(db/'residual')
kwargs=dict(directory=db,base_path=base,residual_dir=db/'residual',live_dir=db/'live',auto_pack_bytes=0)
with AnchorIndex(**kwargs,fission_cell_capacity=64,fission_max_cells=256,ordered_fields={'date':'int64'}):pass
fingerprint=struct.unpack_from('<Q',(db/'live/live.log').read_bytes(),16)[0]
from fissiondb.anchors import _tags
postings={}
for i in range(5120):
    for key in _tags({'category':'a','date':i%200},{},{'date':'int64'}):postings.setdefault(key,[]).append(i)
write_base_tags(db/'live/base-tags.bin',postings,5120,fingerprint)
with AnchorIndex(**kwargs) as writer:
    writer.insert_batch(x[:256],metadata=[{'category':'a','date':100}]*256,group_commit=True)
    first=export(writer,root/'bank',1);baseline=snapshot(writer)
    assert (root/'bank/base-tags.bin').stat().st_ino==(db/'live/base-tags.bin').stat().st_ino
    with openbank(root/'bank') as reader:
        assert snapshot(reader)==baseline
        writer.update(7,-x[7],{'category':'b','date':999});writer.set_metadata(17,{'category':'b','date':999});writer.delete(1)
        assert snapshot(reader)==baseline
    second=export(writer,root/'bank',2);latest=snapshot(writer)
    with openbank(root/'bank') as reader:assert snapshot(reader)==latest
    evidence({'base_n':5120,'base_tags_shared_bytes':first[12],'prepared_load':True,'first':first,'second':second,'passed':True})
''')
