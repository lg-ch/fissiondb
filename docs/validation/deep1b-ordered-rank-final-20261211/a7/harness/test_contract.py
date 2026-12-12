"""Pure contract checks: no native index, corpus, cache eviction or benchmark."""
import copy
import ctypes as C
import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from common import (CACHE_BUDGET, CACHE_FIELDS, FUSION_SCRATCH_CAP, FUSION_FIELDS, PROFILE_FIELDS, cache_summary, filter_novelty,
                    ORDERED_RANK_FIELDS, ORDERED_RANK_PATH, ORDERED_RANK_MAX_SHARED_BYTES,
                    hist, identity, novelty_summary, parity, score_bits, sha, validate_cache, verify_binding,
                    fusion_summary, validate_fusion, ordered_rank_summary, validate_ordered_rank, require_measured_ordered_rank)
import campaign
import common
import worker
from worker import Diagnostics


class Function:
    def __init__(self, values=None):
        self.values=values;self.calls=[]
    def __call__(self, *args):
        self.calls.append(args)
        if self.values is not None:
            for i,value in enumerate(self.values): args[1][i]=value
        return 0


class Contract(unittest.TestCase):
    def test_builder_proof_binds_source_and_sidecar_without_payload_hash(self):
        import copy
        spec=importlib.util.spec_from_file_location('a5_builder_prepare',Path(__file__).with_name('prepare.py'))
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        report=dict(status='pass',output=str(common.ORDERED_RANK_PATH),output_sha256=common.ORDERED_RANK_SHA,
            output_identity=dict(device=1,inode=2,size=1000,mtime_ns=3,ctime_ns=4),
            source=str(common.TARGET/'live/base-tags.bin'),source_identity_after=dict(device=1,inode=5,size=2000,mtime_ns=6,ctime_ns=7),
            plan=dict(base_n=1_000_000_000,field='published_at',kind='timestamp',file_bytes=1000,fingerprint=8,
                source_header_hash=9,dictionary_count=3,selected_keys=5,selected_payloads=4,unique_intervals=4,
                source_identity=dict(device=1,inode=5,size=2000,mtime_ns=6,ctime_ns=7)),
            verification=dict(leaf_count=3,prefix_keys_verified=5,source_checksums_verified=4,unique_intervals_verified=4,leaf_cardinality_sum=99),present_count=99)
        header=dict(values=[0,1,8,1_000_000_000],binding=9)
        with mock.patch.object(module,'sha',side_effect=AssertionError('payload hash forbidden')):
            self.assertEqual(module.validate_builder(report,report['output_identity'],report['source_identity_after'],header),report)
            bad=copy.deepcopy(report);bad['output_identity']['inode']=22
            with self.assertRaises(ValueError):module.validate_builder(bad,report['output_identity'],report['source_identity_after'],header)
            bad=copy.deepcopy(report);bad['verification']['prefix_keys_verified']=4
            with self.assertRaises(ValueError):module.validate_builder(bad,report['output_identity'],report['source_identity_after'],header)

    def test_pending_a5_configuration_blocks_runtime_entry_points(self):
        spec=importlib.util.spec_from_file_location('a5_draft_prepare',Path(__file__).with_name('prepare.py'))
        prepare=importlib.util.module_from_spec(spec);spec.loader.exec_module(prepare)
        with mock.patch('common.A7_CONFIGURATION_READY',False),mock.patch('common.CONTEXT_MEMORY',None):
            with mock.patch.object(prepare,'sha') as digest,mock.patch.object(prepare.C,'CDLL') as native:
                with self.assertRaisesRegex(ValueError,'A7 configuration pending'):
                    prepare.perform('/tmp/uncreated-library','unused',[],'/tmp/uncreated-proof')
                digest.assert_not_called();native.assert_not_called()
            with mock.patch('worker.read') as read:
                with self.assertRaisesRegex(ValueError,'A7 configuration pending'):
                    worker.perform('/tmp/uncreated-proof',1,'/tmp/uncreated-output')
                read.assert_not_called()
            with mock.patch.object(Path,'read_text',return_value='0::/user.slice/production-coordinator.service\n'),mock.patch.object(campaign.subprocess,'run') as command:
                with self.assertRaisesRegex(ValueError,'A7 configuration pending'):
                    campaign.perform('/tmp/uncreated-proof','/tmp/uncreated-output','fission-deep1b-nvme-test')
                command.assert_not_called()

    def test_worker_refuses_to_rerun_A_before_reading_any_files(self):
        for index in (0, 3, -1, 4):
            with mock.patch('worker.read') as read, self.assertRaisesRegex(ValueError, 'Only B bank'):
                worker.perform('/tmp/uncreated-proof', index, '/tmp/uncreated-output')
            read.assert_not_called()
        self.assertEqual(common.RUN_PASS_INDICES, (1, 2))
        self.assertEqual(common.ORDER, ('new', 'new'))

    def test_reused_baseline_requires_completed_audit_and_closed_receipts(self):
        previous = dict(status='prepared', order=list(common.BANK_ORDER),
                        libraries={'old': dict(path=str(common.OLD_LIBRARY), sha256=common.OLD_SHA)})
        passes = []
        documents = {common.PRIOR_PREPARATION / 'contract.json': previous,
                     common.PRIOR_PREPARATION / 'binding.json': {}}
        for i, variant in enumerate(common.BANK_ORDER):
            terminal = dict(MainPID='0', SubState='exited', Result='success', ExecMainStatus='0',
                InvocationID=str(i), ExecMainStartTimestampMonotonic=str(i * 10),
                ExecMainExitTimestampMonotonic=str(i * 10 + 5))
            entry = dict(pass_index=i, variant=variant, status='complete', terminal=terminal,
                invocation=str(i), report_sha256='digest', output=str(common.PRIOR_CAMPAIGN / f'pass{i}-{variant}'))
            passes.append(entry)
            documents[common.PRIOR_CAMPAIGN / f'terminal-pass{i}.json'] = terminal
        state = dict(status='complete', audit_sha256='digest', contract_sha256='digest', passes=passes)
        audit = dict(status='pass', validation_measurements=256,
            cross_pass_and_usb_ids_score_bits_candidates_filters_identical=True, passes=passes, proof_sha256={})
        documents.update({common.PRIOR_CAMPAIGN / 'state.json': state, common.PRIOR_CAMPAIGN / 'audit.json': audit})
        with mock.patch('common.read', side_effect=lambda p: documents[Path(p)]), mock.patch('common.sha', return_value='digest'):
            _, _, reused, evidence = common.closed_baseline()
            self.assertEqual([p['pass_index'] for p in reused['passes']], [0, 3])
            self.assertEqual(reused['last_campaign_exit_monotonic'], 35)
            self.assertEqual(reused['comparison'], 'noninterleaved_reused_A_baseline')
            self.assertIn(common.PRIOR_CAMPAIGN / 'pass0-old/queries.jsonl', evidence)
            state['status'] = 'measured'
            with self.assertRaisesRegex(ValueError, 'closed and audited'): common.closed_baseline()
            state['status'] = 'complete'
            passes[3]['terminal']['MainPID'] = '123'
            with self.assertRaisesRegex(ValueError, 'not successfully closed'): common.closed_baseline()

    def test_journal_times_can_change_but_content_identity_cannot(self):
        with tempfile.TemporaryDirectory() as name:
            p=Path(name)/'live.log';p.write_bytes(bytes(64))
            b=dict(small_sha256={str(p):sha(p)},identities={},journal_identities={str(p):identity(p)})
            os.utime(p,ns=(1,2));verify_binding(b)
            p.write_bytes(b'changed'+bytes(57))
            with self.assertRaises(ValueError): verify_binding(b)
            p.write_bytes(bytes(64));p.rename(p.with_suffix('.saved'));p.write_bytes(bytes(64))
            with self.assertRaises(ValueError): verify_binding(b)

    def test_immutable_times_are_still_bound(self):
        with tempfile.TemporaryDirectory() as name:
            p=Path(name)/'anchors.bin';p.write_bytes(b'immutable')
            b=dict(small_sha256={},identities={str(p):identity(p)},journal_identities={})
            verify_binding(b);os.utime(p,ns=(1,2))
            with self.assertRaises(ValueError): verify_binding(b)

    def test_large_hashes_are_refused_before_reading(self):
        with tempfile.TemporaryDirectory() as name:
            p=Path(name)/'anchors.bin'
            with p.open('wb') as f:f.truncate(1024*1024+1)
            b=dict(small_sha256={str(p):'unused'},identities={})
            with mock.patch('common.sha') as digest, self.assertRaises(ValueError):verify_binding(b)
            digest.assert_not_called()

    def test_parity_checks_bits_order_work_and_cardinality(self):
        row=dict(query_id=7,ids=[1,2],scores=[.5,.25],stats=dict(entries=20,bytes=100,snapshot=dict(filter_cardinality=30,journal_bytes=64)))
        parity(row,copy.deepcopy(row))
        for field in ('ids','scores','entries','bytes','filter_cardinality','journal_bytes'):
            bad=copy.deepcopy(row)
            if field=='ids':bad[field].reverse()
            elif field=='scores':bad[field][0]=.5000001
            elif field in ('entries','bytes'):bad['stats'][field]+=1
            else:bad['stats']['snapshot'][field]+=1
            with self.subTest(field=field),self.assertRaises(ValueError):parity(bad,row)
        self.assertNotEqual(score_bits([0.0]),score_bits([-0.0]))

    def test_filter_novelty_uses_actual_prior_calls_not_validation_panel(self):
        seen={};a={'date':{'lt':5,'gte':1},'category':'g0'};reordered={'category':'g0','date':{'gte':1,'lt':5}}
        warm=filter_novelty(a,'warmup',seen)
        same=filter_novelty(reordered,'validation',seen)
        new=filter_novelty({'category':'g0','date':{'gte':1,'lt':6}},'validation',seen)
        self.assertTrue(warm['first_occurrence']);self.assertFalse(warm['seen_in_warmup'])
        self.assertFalse(same['first_occurrence']);self.assertTrue(same['seen_in_warmup']);self.assertEqual(same['prior_occurrences'],1)
        self.assertTrue(new['first_occurrence']);self.assertFalse(new['seen_in_warmup'])
        self.assertEqual(len(seen),2)

    def test_both_profiles_required_and_cache_only_on_candidate(self):
        class Library:pass
        old=Library();old.anchor_query_experimental_frozen_filter_stats=Function([0]*9)
        old.anchor_query_experimental_filter_profile=Function([1]+[0]*(len(PROFILE_FIELDS)-1))
        a=Diagnostics(old,False);query=mock.Mock(_handle=123)
        self.assertEqual(a.profile_value(query)['version'],1);self.assertIsNone(a.cache_value(query))
        new=Library();new.__dict__.update(old.__dict__)
        new.anchor_index_experimental_filter_cache=Function()
        values=[1,CACHE_BUDGET,123,2,1,0,0,100,123,10,20,30]
        new.anchor_query_experimental_filter_cache_stats=Function(values)
        fusion_values=[1,FUSION_SCRATCH_CAP,1024,2,1,100,20,30]
        new.anchor_query_experimental_filter_fusion_stats=Function(fusion_values)
        new.anchor_index_experimental_ordered_rank=Function()
        rank_values=[1,1250000000,1,1,0,100,819200,10,20,300,40,5]
        new.anchor_query_experimental_ordered_rank_stats=Function(rank_values)
        new.anchor_index_experimental_ordered_rank_threads=Function()
        new.anchor_index_experimental_ordered_rank_threads_get=mock.Mock(return_value=4)
        new.anchor_query_experimental_ordered_rank_parallel_stats=Function([1,4,4,100])
        b=Diagnostics(new,True);b.configure_cache(query)
        b.configure_ordered_rank(query,dict(path=str(ORDERED_RANK_PATH),max_shared_bytes=ORDERED_RANK_MAX_SHARED_BYTES))
        b.configure_rank_threads(query)
        self.assertEqual(new.anchor_index_experimental_ordered_rank_threads.calls,[(123,4)])
        self.assertEqual(b.rank_parallel_value(query),dict(version=1,configured_threads=4,actual_max_threads=4,blocks_evaluated=100))
        self.assertEqual(new.anchor_index_experimental_filter_cache.calls,[(123,CACHE_BUDGET)])
        self.assertEqual(b.cache_value(query),dict(zip(CACHE_FIELDS,values)))
        self.assertIsNone(a.fusion_value(query))
        self.assertEqual(b.fusion_value(query),dict(zip(FUSION_FIELDS,fusion_values)))
        self.assertEqual(new.anchor_query_experimental_filter_fusion_stats.calls[0][0],123)
        self.assertIsNone(a.ordered_rank_value(query))
        self.assertEqual(b.ordered_rank_value(query),dict(zip(ORDERED_RANK_FIELDS,rank_values)))
        self.assertEqual(new.anchor_index_experimental_ordered_rank.calls,
                         [(123,os.fsencode(str(ORDERED_RANK_PATH)),ORDERED_RANK_MAX_SHARED_BYTES)])
        with self.assertRaises(ValueError):Diagnostics(new,False)
        with self.assertRaises(ValueError):Diagnostics(old,True)
        del new.anchor_query_experimental_filter_fusion_stats
        with self.assertRaisesRegex(ValueError,'Fusion API'):Diagnostics(new,True)
        del old.anchor_query_experimental_filter_profile
        with self.assertRaises(ValueError):Diagnostics(old,False)

    def test_rank_parallel_requires_actual_four_threads_for_nonempty_queries(self):
        value=dict(version=1,configured_threads=4,actual_max_threads=4,blocks_evaluated=100)
        common.validate_rank_parallel(value)
        common.validate_rank_parallel(dict(value,actual_max_threads=0,blocks_evaluated=0))
        for key,new in [('configured_threads',1),('actual_max_threads',1),('actual_max_threads',5),('version',0),('blocks_evaluated',-1)]:
            with self.subTest(key=key,new=new),self.assertRaises(ValueError):
                common.validate_rank_parallel(dict(value,**{key:new}))
        summary=common.rank_parallel_summary([dict(rank_parallel=value),dict(rank_parallel=value)])
        self.assertEqual(summary['queries_using_four_threads'],2);self.assertEqual(summary['blocks_evaluated'],200)

    def test_four_cpu_quota_and_affinity_are_explicit(self):
        helper=mock.Mock();helper.check_limits.return_value={'memory.max':3999997952}
        def contents(path):
            if str(path)=='/proc/self/cgroup':return '0::/test.service\n'
            return {'cpu.max':'400000 100000','memory.high':'max','cgroup.procs':str(os.getpid())}[path.name]
        with mock.patch.object(Path,'read_text',contents),mock.patch('os.sched_getaffinity',return_value={5,6,7,8}):
            value=common.limits(helper,search=True)
            self.assertEqual(value['affinity'],[5,6,7,8]);helper.check_limits.assert_called_with(preparation=True)
        with mock.patch.object(Path,'read_text',contents),mock.patch('os.sched_getaffinity',return_value={5}):
            with self.assertRaisesRegex(ValueError,'affinity'):common.limits(helper,search=True)

    def test_cache_budget_and_physical_read_accounting(self):
        value=dict(zip(CACHE_FIELDS,[1,CACHE_BUDGET,100,2,1,0,0,100,100,10,20,30]))
        validate_cache(value,{'base_payload_bytes':100},True)
        validate_cache(None,{},False)
        for key,new in [('owned_bytes_after',CACHE_BUDGET+1),('budget_bytes',1),('version',2),('payload_bytes_read',101),('hits',-1)]:
            bad=dict(value);bad[key]=new
            with self.subTest(key=key),self.assertRaises(ValueError):validate_cache(bad,{'base_payload_bytes':100},True)

    def test_fusion_cap_allows_zero_fusion_and_fallbacks_with_rank_path(self):
        value=dict(zip(FUSION_FIELDS,[1,FUSION_SCRATCH_CAP,1024,2,3,100,20,30]))
        validate_fusion(value,True)
        validate_fusion(None,False)
        for key,new in [('scratch_peak_bytes',FUSION_SCRATCH_CAP+1),('scratch_cap_bytes',1),
                        ('version',2),('fused_groups',-1)]:
            bad=dict(value);bad[key]=new
            with self.subTest(key=key),self.assertRaises(ValueError):validate_fusion(bad,True)
        with self.assertRaises(ValueError):validate_fusion(value,False)
        with self.assertRaises(ValueError):validate_fusion(None,True)
        second=dict(value,fused_groups=0,scratch_peak_bytes=2048)
        summary=fusion_summary([dict(filter_fusion=value),dict(filter_fusion=second)])
        self.assertEqual(summary['totals'],dict(fused_groups=2,fallback_groups=6,
            array_values_visited=200,bitset_words_visited=40,fusion_ns=60))
        self.assertEqual(summary['query_counts'],dict(with_fusion=1,with_fallbacks=2))
        self.assertEqual(summary['scratch_peak_bytes']['maximum'],2048)
        self.assertNotIn('scratch_peak_bytes',summary['totals'])
        self.assertIsNone(fusion_summary([{}]))
        with self.assertRaises(ValueError):fusion_summary([{},dict(filter_fusion=value)])
        validate_fusion(second,True)
        self.assertEqual(fusion_summary([dict(filter_fusion=second)])['totals']['fused_groups'],0)

    def test_ordered_rank_shared_cap_and_acceleration_gate_preserve_fallbacks(self):
        value=dict(zip(ORDERED_RANK_FIELDS,[1,1250000000,2,1,1,100,819200,10,20,300,40,5]))
        validate_ordered_rank(value,True);validate_ordered_rank(None,False)
        for key,new in [('shared_bytes',ORDERED_RANK_MAX_SHARED_BYTES+1),('shared_bytes',0),
                        ('version',2),('accelerated_groups',-1)]:
            bad=dict(value);bad[key]=new
            with self.subTest(key=key,new=new),self.assertRaises(ValueError):validate_ordered_rank(bad,True)
        with self.assertRaises(ValueError):validate_ordered_rank(value,False)
        summary=ordered_rank_summary([dict(ordered_rank=value),dict(ordered_rank=value)])
        require_measured_ordered_rank(summary)
        self.assertEqual(summary['totals']['accelerated_groups'],2)
        self.assertEqual(summary['totals']['fallback_groups'],2)
        self.assertEqual(summary['totals']['compile_ns'],20)
        self.assertEqual(summary['totals']['evaluate_ns'],40)
        self.assertEqual(summary['query_counts'],dict(with_acceleration=2,with_fallbacks=2))
        self.assertNotIn('shared_bytes',summary['totals']);self.assertNotIn('open_verify_ns',summary['totals'])
        self.assertIsNone(ordered_rank_summary([{}]))
        with self.assertRaises(ValueError):ordered_rank_summary([{},dict(ordered_rank=value)])
        with self.assertRaisesRegex(ValueError,'ordered-rank acceleration'):
            require_measured_ordered_rank(ordered_rank_summary([dict(ordered_rank=dict(value,accelerated_groups=0))]))

    def test_sidecar_is_added_only_to_new_B_served_files_without_io(self):
        helper=mock.Mock();helper.served_files.return_value=[Path('/runtime/base.f16bin')]
        with mock.patch.object(Path,'open') as opened,mock.patch.object(Path,'stat') as stat:
            self.assertEqual(common.served_files(helper,{}),[Path('/runtime/base.f16bin')])
            self.assertEqual(common.served_files(helper,{},dict(path=str(ORDERED_RANK_PATH))),
                             [Path('/runtime/base.f16bin'),ORDERED_RANK_PATH])
            opened.assert_not_called();stat.assert_not_called()

    def test_empty_repeat_groups_are_reported_not_invented(self):
        row=dict(served_ms=5,filter_profile={k:1 for k in PROFILE_FIELDS},filter_cache=None,
                 filter_novelty={'first_occurrence':True})
        result=novelty_summary([row]);self.assertEqual(result['first_occurrence']['count'],1)
        self.assertEqual(result['repeated_predicate'],{'count':0,'served_ms':None,'filter_profile':None,'filter_cache':None})
        self.assertIsNone(cache_summary([row]))

    def test_coordinator_rejected_before_launch_if_named_like_worker(self):
        with mock.patch.object(Path,'read_text',return_value='0::/user.slice/fission-controller.service\n'),mock.patch.object(campaign.subprocess,'run') as command:
            with self.assertRaisesRegex(ValueError,'Name the lightweight coordinator'):
                campaign.perform('/tmp/uncreated-proof','/tmp/uncreated-output','fission-deep1b-nvme-test')
            command.assert_not_called()

    def test_nearest_rank_p95_and_invalid_latency(self):
        self.assertEqual(hist(range(1,65)),dict(count=64,median=32.5,p95=61.0,maximum=64.0))
        for values in ([],[float('nan')],[float('inf')],[-1.]):
            with self.assertRaises(ValueError):hist(values)


if __name__=='__main__':unittest.main()
