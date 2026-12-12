"""Freeze a separate two-pass 4GB comparison; no source or old evidence writes."""
import argparse
import hashlib
import json
from pathlib import Path

HERE=Path(__file__).resolve().parent
OLD=HERE.with_name('fission-live-113m-20261205')
GRAPH=HERE.with_name('fission-frozen-graph-113m-20261206')
GRAPH_SHA='eb817fbe46c7ee8eb5464ae994d86ccfe357b2f700ff32445a90e339b200978a'
FILES=('measure.py','routing.py','mask.py','initialize.py','ingest.py','live_oracle.py',
       'native_truth.py','mutations.py','mutation_audit.py','ann_crud.py','audit_ingest_journal.py',
       'launch.py','crash_after_ack.py','capture_phase.py','controller.py','prior_campaign.py')

def sha(path):return hashlib.sha256(Path(path).read_bytes()).hexdigest()

def main():
    p=argparse.ArgumentParser();p.add_argument('--mask-library',type=Path,required=True)
    p.add_argument('--mask-build-evidence',type=Path,required=True);a=p.parse_args()
    graph_library=GRAPH/'native/libfission-frozen-instrumented.so'
    assert sha(graph_library)==GRAPH_SHA
    assert a.mask_library.is_file() and a.mask_build_evidence.is_file()
    assert sha(a.mask_library)!=GRAPH_SHA
    build=json.loads(a.mask_build_evidence.read_text())
    assert build['library_sha256']==sha(a.mask_library), 'Mask build proof does not match library'
    assert not (HERE/'campaign.json').exists(), 'Refuse to replace a frozen campaign'
    profile_path=GRAPH/'routing-choice.json';profile=json.loads(profile_path.read_text())
    assert profile['chosen_ef']==128 and profile['degree']==32 and profile['build_ef']==192
    base=json.loads((OLD/'config.json').read_text())
    base['initial_plan']['live_insertions']=65536
    base.update(memory_max=4_000_000_000,memory_swap_max=0,search_cpus=[5,6],query_context_memory_bytes=1_000_000_000,
        normalizer_library=str(OLD/'native_truth_norm.so'),metadata_source=str(OLD/'data/live/base-tags.bin'),
        metadata_sha256='1301a445231d6ed4b2bd263ba53e5bd1ac454bfac915e00044bd83b49017de89',
        minimum_total_queries=128,routing={'ef':128,'degree':32,'build_ef':192},
        profile_evidence={'path':str(profile_path),'sha256':sha(profile_path)})
    base['protocol']={'order':['graph-only','graph-mask'],'batch_rows':256,'offered_rate':'unpaced maximum throughput',
        'query_context_memory_bytes':1_000_000_000,'fixed_query_nprobe':12288,'fixed_query_rerank':400,
        'distinct_queries':64,'runtime_cgroup_memory_max':4_000_000_000,'runtime_swap_max':0,
        'concurrent_panel_coverage':'reported from actual query/write interval overlap; no producer pacing',
        'drain':'producer flushes immediately after final ACK while reader continues',
        'graph_build':'eager before queries, timed separately and charged to same 4GB cgroup',
        'exact_mask':'second binary compiles exact frozen eligibility mask; stats collected after calls outside timer, mask construction inside query timer',
        'cache':'read-only DONTNEED requests before each service; retained during runtime',
        'warmup':'same 16 calibration queries at frozen12288/400; excluded from served timings',
        'limitation':'Two ordered passes, one per configuration; no repeated ABBA here. No 1B qualification.',
        'new_overlays':True,'graph_ef_frozen_before_validation':True,'search_threads':1,'ingest_threads':1}
    runs=[]
    for number,mode,library,mask in ((1,'graph-only',graph_library,False),(2,'graph-mask',a.mask_library.resolve(),True)):
        name=f'run{number}-{mode}';run=HERE/'runs'/name;run.mkdir(parents=True,exist_ok=False)
        config=dict(base,run_name=name,run_number=number,mode=mode,live=str(run/'data/live'),
                    native_library=str(library),native_library_sha256=sha(library),exact_filter_mask=mask)
        (run/'config.json').write_text(json.dumps(config,indent=2)+'\n')
        (run/'choice-before-validation.json').write_text(json.dumps({'chosen_probes':12288,'rerank':400,
            'source':str(OLD/'choice-before-validation.json'),'source_sha256':sha(OLD/'choice-before-validation.json'),
            'no_validation_adaptation':True},indent=2)+'\n')
        runs.append({'name':name,'mode':mode,'config_sha256':sha(run/'config.json'),'native_library_sha256':sha(library)})
    sources=[Path(base['cases']),Path(base['truth']),Path(base['normalizer_library']),profile_path,
             OLD/'choice-before-validation.json',a.mask_build_evidence.resolve()]
    result={'status':'prepared','runs':runs,'profile_ef':128,'per_run_insertions':65536,'total_insertions':131072,
        'memory_max':4_000_000_000,'protocol':base['protocol'],
        'read_only_shared_source_hashes':{str(p):sha(p) for p in sources},
        'python_binding_sources':{str(p):sha(p) for p in (HERE.parents[1]/'scripts/fissiondb').glob('*.py')},
        'runner_sources':{name:sha(HERE/name) for name in FILES}}
    (HERE/'campaign.json').write_text(json.dumps(result,indent=2)+'\n')

if __name__=='__main__':main()
