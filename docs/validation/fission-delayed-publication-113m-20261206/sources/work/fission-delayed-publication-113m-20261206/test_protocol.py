"""Failure-boundary and backlog checks without corpus or native library access."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest
from protocol_helpers import arrival_ns,backlog,offered_count,publish,sha

HERE=Path(__file__).resolve().parent

class ProtocolTests(unittest.TestCase):
    def test_arrival_boundaries_are_fixed_when_ack_is_slow(self):
        t0=123456789123456;rate=1000;target=262144
        self.assertEqual(offered_count(t0-1,t0,rate,target),0)
        self.assertEqual(offered_count(t0+255999999,t0,rate,target),255)
        self.assertEqual(offered_count(t0+256000000,t0,rate,target),256)
        self.assertEqual(arrival_ns(255,t0,rate),t0+256000000)
        a=backlog(t0+1_000_000_000,t0,rate,target,256,0)
        self.assertEqual((a['offered'],a['not_acknowledged'],a['not_visible']),(1000,744,1000))
        self.assertAlmostEqual(a['oldest_not_visible_age_seconds'],.999)
        b=backlog(t0+2_000_000_000,t0,rate,target,512,256)
        self.assertEqual((b['offered'],b['not_acknowledged'],b['not_visible']),(2000,1488,1744))
        self.assertEqual(arrival_ns(511,t0,rate),t0+512000000)
    def test_ack_cannot_overtake_offered_input(self):
        with self.assertRaises(AssertionError):backlog(0,0,1000,1000,1,0)
        with self.assertRaises(AssertionError):backlog(1000000000,0,1000,1000,1,2)
    def test_final_drain_is_not_new_source_arrivals(self):
        a=backlog(30_000_000_000,0,1000,1000,1000,1000)
        self.assertEqual(a['offered'],1000)
        self.assertEqual(a['not_visible'],0)
        self.assertEqual(a['oldest_not_visible_age_seconds'],0)
    def test_native_batching_does_not_change_record_arrival(self):
        t0=11
        self.assertEqual(arrival_ns(0,t0,1000),1000011)
        self.assertEqual(arrival_ns(255,t0,1000),256000011)
        self.assertEqual(arrival_ns(256,t0,1000),257000011)
        self.assertEqual(arrival_ns(0,0,3),333333334)
    def test_generation_evidence_never_overwrites(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'generation.json'
            publish(path,{'generation':1});before=sha(path)
            with self.assertRaises(FileExistsError):publish(path,{'generation':2})
            self.assertEqual(sha(path),before)
    def crash_pointer(self,after):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'CURRENT.json';publish(path,{'generation':1,'manifest_sha256':'old'})
            child='''import os, signal, sys
sys.path.insert(0, sys.argv[1])
from pathlib import Path
import protocol_helpers as h
original=h.os.replace
def boundary(a,b):
    if int(sys.argv[3]): original(a,b)
    os.kill(os.getpid(),signal.SIGKILL)
h.os.replace=boundary
h.publish(Path(sys.argv[2]),{'generation':2,'manifest_sha256':'new'},replace=True)
'''
            done=subprocess.run([sys.executable,'-c',child,str(HERE),str(path),str(int(after))])
            self.assertEqual(done.returncode,-signal.SIGKILL)
            self.assertEqual(json.loads(path.read_text()),{'generation':2,'manifest_sha256':'new'} if after else {'generation':1,'manifest_sha256':'old'})
            self.assertEqual((Path(d)/'.CURRENT.json.tmp').exists(),not after)
    def test_sigkill_before_current_replace_keeps_old_generation(self):self.crash_pointer(False)
    def test_sigkill_after_current_replace_keeps_whole_new_generation(self):self.crash_pointer(True)

if __name__=='__main__':unittest.main(verbosity=2)
