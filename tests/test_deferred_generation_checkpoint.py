"""Versioned maintenance-policy checks using the already sealed generation binary.

These tests do not edit or rebuild the pilot native code. Run between measured
campaigns; they exercise source arena reuse while an older bank remains open.
"""
import os
from pathlib import Path

import pytest

from test_deferred_generation import SETUP, run_code

ROOT=Path(__file__).resolve().parents[1]
DEFAULT=ROOT/'work/fission-delayed-publication-113m-20261206/native-a1/libfission-generation.so'

@pytest.fixture(scope='module')
def checkpoint_library():
    path=Path(os.environ.get('FISSIONDB_GENERATION_CHECKPOINT_LIBRARY',str(DEFAULT)))
    if not path.is_file():pytest.skip('Requires an explicitly built generation prototype library')
    return path

CHECKPOINT=r'''
import struct
def checkpoint_ownership():
    data=(db/'live/fission.state').read_bytes();h=struct.unpack_from('<16Q',data)
    assert h[0]==0x314e4f4953534946 and h[1]==2
    cells=[struct.unpack_from('<3I',data,128+i*12) for i in range(h[11])]
    used=set()
    for head,tail,count in cells:
        if head!=0xffffffff:used.update(range(head,tail+1))
    assert len(used)<=h[12]
    return {'header':h,'used':used,'free':set(range(h[12]))-used,
            'state_sha256':hashlib.sha256(data).hexdigest()}
'''


def test_source_checkpoint_reuses_arena_without_changing_old_bank(checkpoint_library,tmp_path):
    run_code(checkpoint_library,tmp_path,CHECKPOINT+r'''
with AnchorIndex.create(db,64,cell_capacity=64,max_cells=256,auto_pack_bytes=0,ordered_fields={'date':'int64'}) as writer:
    ingest(writer,0,512);first=export(writer,root/'bank-a',1);baseline=snapshot(writer)
    a=root/'bank-a';saved=hashes(a)
    with openbank(a) as old:
        before=writer.stats();log_before=(db/'live/live.log').stat();writer.pack_live()
        after=writer.stats();first_ownership=checkpoint_ownership()
        assert before==after
        assert first_ownership['header'][5]==after['journal_bytes']
        assert len(first_ownership['free'])>0
        ingest(writer,512,1024);writer.flush_fission();writer.pack_live()
        second_ownership=checkpoint_ownership()
        reused=first_ownership['free']&second_ownership['used']
        assert reused, 'Expected allocated daughter/current runs to reuse previously retired slots'
        assert (db/'live/live.log').stat().st_ino==log_before.st_ino
        assert hashes(a)==saved and snapshot(old)==baseline
        second=export(writer,root/'bank-b',2);latest=snapshot(writer)
        with openbank(root/'bank-b') as new:
            assert stats(new)[:5]==[1,2,1,0,0]
            assert snapshot(new)==latest
    # Source checkpoint did not change log identity/header, hence inactive-bank
    # catch-up still reuses its sealed prefix after reclamation and new splits.
    third=export(writer,a,3)
    assert third[17]==0 and third[5]==first[2] and third[6]==third[2]-first[2]
    with openbank(a) as new:assert snapshot(new)==latest
    evidence({'passed':True,'reused_source_chunks':len(reused),
              'free_chunks_after_first_checkpoint':len(first_ownership['free']),
              'arena_chunks_before':first_ownership['header'][12],
              'arena_chunks_after':second_ownership['header'][12],
              'source_checkpoint_ends':[first_ownership['header'][5],second_ownership['header'][5]],
              'exports':[first,second,third],'old_bank_hashes_unchanged':True})
''')


def test_sigkill_after_checkpoint_recovers_acknowledged_tail(checkpoint_library,tmp_path):
    child=SETUP+CHECKPOINT+r'''
with AnchorIndex.create(db,64,cell_capacity=64,max_cells=256,auto_pack_bytes=0,ordered_fields={'date':'int64'}) as writer:
    ingest(writer,0,512);writer.flush_fission();writer.pack_live()
    checkpoint=checkpoint_ownership();export(writer,root/'active',1)
    ingest(writer,512,768);writer.flush_fission()
    state=writer.stats();assert checkpoint['header'][5]<state['journal_bytes']
    (root/'ack-tail-ready.json').write_text(json.dumps({'count':writer.count,'checkpoint_end':checkpoint['header'][5],
        'journal_end':state['journal_bytes'],'checkpoint_state_sha256':checkpoint['state_sha256']}))
    import signal
    os.kill(os.getpid(),signal.SIGSTOP)
raise AssertionError('Expected SIGKILL after acknowledged tail')
'''
    run_code(checkpoint_library,tmp_path,CHECKPOINT+'child_script='+repr(child)+r'''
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
    else:raise AssertionError('Child did not reach checkpoint/tail barrier')
    ready=json.loads((root/'ack-tail-ready.json').read_text());assert ready['count']==768
    with openbank(root/'active') as old:
        assert old.count==512;before=snapshot(old);saved=hashes(root/'active')
        os.kill(child.pid,signal.SIGKILL);child.wait(timeout=10);assert child.returncode==-signal.SIGKILL
        with AnchorIndex(db,db/'base.f16bin',residual_dir=db/'residual',live_dir=db/'live',auto_pack_bytes=0) as writer:
            recovered=stats(writer)
            assert writer.count==768 and recovered[3]==256 and recovered[4]==0,recovered
            assert writer.insert(x[700],{'category':'b','date':700},idempotency_key='id-700')==700
            writer.flush_fission();writer.pack_live();third=export(writer,root/'recovered',2)
            latest=snapshot(writer)
            with openbank(root/'recovered') as new:assert snapshot(new)==latest;assert stats(new)[:5]==[1,2,1,0,0]
        assert snapshot(old)==before and hashes(root/'active')==saved
    evidence({'passed':True,'signal':9,'ready':ready,'recovered_stats':recovered,
              'old_reader_unchanged':True,'export':third})
finally:
    if child.poll() is None:child.kill();child.wait(timeout=10)
''')
