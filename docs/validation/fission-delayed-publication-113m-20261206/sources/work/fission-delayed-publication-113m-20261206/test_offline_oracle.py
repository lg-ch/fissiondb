"""Synthetic negative and exact-oracle checks; no113Mfiles/nativeindexopened."""
from contextlib import ExitStack
import hashlib
import os
from pathlib import Path
import struct
import tempfile
import unittest
import numpy as np
import offline_oracle as a


def encoded_record(raw,*,doc=100,token_source=0,cells=(0,1,0,0),previous=(0,0,0,0),bad_receipt=False):
    vector=(raw.astype(np.float64)/np.linalg.norm(raw.astype(np.float64))).astype(np.float32)
    metadata={'bench_group2':'g0','published_at':123456789}
    tags=a.tags_for(metadata,{'published_at':'timestamp'})
    keys=b''.join(t+b'\0' for t in tags)
    receipt=a.receipt_for(raw,tags,token_source)
    if bad_receipt:receipt=b'X'+receipt[1:]
    payload=vector.tobytes()+receipt+keys
    head=a.RECORD.pack(a.RMAGIC,80+len(payload),6,doc,*cells,*previous,len(keys),len(tags),0)
    checksum=a.xxh(head+payload)
    head=head[:72]+struct.pack('<Q',checksum)
    return head+payload,vector,metadata


def fixture_journal(path,data,dim=8):
    header=a.HEADER.pack(a.MAGIC,4,0,100,dim,3,2,0)
    path.write_bytes(header+data)
    j=a.Journal.__new__(a.Journal)
    j.log=os.open(path,os.O_RDONLY);j.end=len(header)+len(data);j.offset=64;j.header=header
    j.cells=3;j.copies=2;j.dim=dim;j.fields={'published_at':'timestamp'};j.heads=np.zeros(3,np.uint64)
    j.sha=hashlib.sha256(header);j.prefix={header.hex():a.XXH(header)};j.records=0;j.kinds=a.Counter()
    j.vector_sha=hashlib.sha256();j.metadata_sha=hashlib.sha256();j.receipt_sha=hashlib.sha256()
    j.max_norm_error=0.;j.bit_identical=0;j.vectors_checked=0
    return j


def close_fixture(j):
    os.close(j.log)
    for h in j.prefix.values():h.close()


class OracleTests(unittest.TestCase):
    def test_exact_stream_merge_with_ties_and_changed_ids(self):
        rng=np.random.default_rng(42)
        ids=np.arange(100,dtype=np.uint32);scores=np.round(rng.random(100),1)
        changed={0,4,7,9};keep=~np.isin(ids,list(changed))
        ranked=np.lexsort((ids[keep],-scores[keep]))
        top_ids=ids[keep][ranked][:11];top_scores=scores[keep][ranked][:11]
        added_ids=np.arange(100,300,dtype=np.uint32);added_scores=np.round(rng.random(200),1)
        live_special={101,120,299};keep_live=~np.isin(added_ids,list(live_special))
        for start in range(0,200,17):
            end=min(start+17,200);select=keep_live[start:end]
            top_ids,top_scores=a.top_merge(top_ids,top_scores,added_ids[start:end][select],added_scores[start:end][select])
        extras=np.asarray(sorted(changed|live_special),np.uint32)
        extra_scores=np.concatenate((scores,added_scores))[extras]
        got,gs=a.top_merge(top_ids,top_scores,extras,extra_scores)
        all_ids=np.concatenate((ids,added_ids));all_scores=np.concatenate((scores,added_scores))
        order=np.lexsort((all_ids,-all_scores))[:11]
        np.testing.assert_array_equal(got,all_ids[order]);np.testing.assert_array_equal(gs,all_scores[order])
        # Removing a changedID is allowed only at/after its generation's mutation.
        deleted=int(got[0]);modified_extras=extras[extras!=deleted]
        if deleted in set(extras):
            got,_=a.top_merge(top_ids,top_scores,modified_extras,np.concatenate((scores,added_scores))[modified_extras])
            remaining=all_ids!=deleted;order=np.lexsort((all_ids[remaining],-all_scores[remaining]))[:11]
            np.testing.assert_array_equal(got,all_ids[remaining][order])
    def test_original_future_changed_frozen_state_must_be_reinserted(self):
        ids=np.arange(100,dtype=np.uint32);scores=100-ids.astype(np.float64)
        keep=~np.isin(ids,[0,1,2,4,5,6])
        x,y=a.top_merge(np.empty(0,np.uint32),np.empty(0),ids[keep],scores[keep])
        initial,_=a.top_merge(x,y,np.array([0,1,2,4,5,6],np.uint32),scores[[0,1,2,4,5,6]])
        np.testing.assert_array_equal(initial[:10],np.arange(10,dtype=np.uint32))
        after,_=a.top_merge(x,y,np.array([1,2,4,5,6],np.uint32),scores[[1,2,4,5,6]])
        np.testing.assert_array_equal(after[:10],np.arange(1,11,dtype=np.uint32))
    def test_checksums_receipts_route_and_normalization_accept_valid_record(self):
        raw=np.arange(1,9,dtype=np.float32);data,expected,metadata=encoded_record(raw)
        with tempfile.TemporaryDirectory() as d:
            j=fixture_journal(Path(d)/'journal',data)
            try:
                r=j.take(6);actual=j.vector_record(r,100,metadata,raw,receipt=True)
                j.norm_check(actual[None,:],raw[None,:]);np.testing.assert_array_equal(actual,expected)
                self.assertEqual(list(j.heads),[64,64,0]);self.assertEqual(j.bit_identical,1)
                self.assertEqual(j.prefix[j.header.hex()].digest(),a.xxh(j.header+data))
            finally:close_fixture(j)
    def test_corruption_rejected(self):
        raw=np.arange(1,9,dtype=np.float32);data,_,_=encoded_record(raw);data=data[:-1]+bytes([data[-1]^1])
        with tempfile.TemporaryDirectory() as d:
            j=fixture_journal(Path(d)/'journal',data)
            try:
                with self.assertRaisesRegex(AssertionError,'checksum'):j.take(6)
            finally:close_fixture(j)
    def test_valid_crc_does_not_hide_wrong_receipt(self):
        raw=np.arange(1,9,dtype=np.float32);data,_,metadata=encoded_record(raw,bad_receipt=True)
        with tempfile.TemporaryDirectory() as d:
            j=fixture_journal(Path(d)/'journal',data)
            try:
                r=j.take(6)
                with self.assertRaisesRegex(AssertionError,'receipt'):j.vector_record(r,100,metadata,raw,receipt=True)
            finally:close_fixture(j)
    def test_valid_crc_does_not_hide_wrong_routing_chain(self):
        raw=np.arange(1,9,dtype=np.float32);data,_,metadata=encoded_record(raw,previous=(55,0,0,0))
        with tempfile.TemporaryDirectory() as d:
            j=fixture_journal(Path(d)/'journal',data)
            try:
                r=j.take(6)
                with self.assertRaisesRegex(AssertionError,'Previous chain'):j.vector_record(r,100,metadata,raw,receipt=True)
            finally:close_fixture(j)
    def test_normalization_rejects_broad_absolute_error(self):
        raw=np.arange(1,9,dtype=np.float32);data,expected,_=encoded_record(raw)
        with tempfile.TemporaryDirectory() as d:
            j=fixture_journal(Path(d)/'journal',data)
            try:
                bad=expected.copy();bad[0]+=np.float32(1e-5)
                with self.assertRaisesRegex(AssertionError,'2ULP'):j.norm_check(bad[None,:],raw[None,:])
            finally:close_fixture(j)
    def test_header_transition_prefix_hash_is_not_finalheader(self):
        old=a.HEADER.pack(a.MAGIC,3,9,100,8,3,2,77)
        new=a.HEADER.pack(a.MAGIC,4,9,100,8,3,2,77)
        h1=a.XXH(old);h2=a.XXH(new)
        try:
            self.assertNotEqual(h1.digest(),h2.digest())
            body=b'example immutable record body'
            h1.update(body);h2.update(body)
            self.assertEqual(h1.digest(),a.xxh(old+body));self.assertEqual(h2.digest(),a.xxh(new+body))
            self.assertNotEqual(h1.digest(),h2.digest())
        finally:h1.close();h2.close()

if __name__=='__main__':unittest.main(verbosity=2)
