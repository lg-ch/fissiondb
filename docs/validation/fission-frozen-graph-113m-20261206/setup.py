"""Freeze a new ABBA campaign after the separate router preflight. No jobs run."""
import argparse
import hashlib
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
OLD = HERE.with_name('fission-live-113m-20261205')

def sha(path): return hashlib.sha256(Path(path).read_bytes()).hexdigest()

def main():
    p=argparse.ArgumentParser()
    p.add_argument('--library',type=Path,required=True)
    p.add_argument('--profile-evidence',type=Path,required=True)
    p.add_argument('--ef',type=int,required=True)
    a=p.parse_args()
    assert a.ef in (128,256,512,1024,2048)
    assert a.library.is_file() and a.profile_evidence.is_file()
    profile=json.loads(a.profile_evidence.read_text())
    assert profile['chosen_ef']==a.ef and profile['degree']==32 and profile['build_ef']==192
    assert not (HERE/'campaign.json').exists(), 'Refuse to replace a frozen campaign'
    base=json.loads((OLD/'config.json').read_text())
    base['initial_plan']['live_insertions']=65536
    base['normalizer_library']=str(OLD/'native_truth_norm.so')
    base['metadata_source']=str(OLD/'data/live/base-tags.bin')
    base['metadata_sha256']='1301a445231d6ed4b2bd263ba53e5bd1ac454bfac915e00044bd83b49017de89'
    base['native_library']=str(a.library.resolve())
    base['native_library_sha256']=sha(a.library)
    base['profile_evidence']={'path':str(a.profile_evidence.resolve()),'sha256':sha(a.profile_evidence)}
    base['minimum_total_queries']=128
    base['protocol']={'order':'ABBA','batch_rows':256,'offered_rate':'unpaced maximum throughput',
        'fixed_query_nprobe':12288,'fixed_query_rerank':400,'distinct_queries':64,
        'concurrent_panel_coverage':'reported as observed; no pacing to inflate overlap',
        'drain':'producer flushes immediately after final ACK while reader continues',
        'graph_build':'eager before queries and ingestion, charged separately under same 2GB cgroup',
        'cache':'read-only DONTNEED requests before each service; retained during measurements',
        'warmup':'16 calibration-panel queries at frozen12288/400 before producer; excluded from served timings',
        'new_overlays':True,'graph_ef_frozen_before_validation':True}
    runs=[]
    for number,mode in enumerate(('baseline','graph','graph','baseline'),1):
        name=f'run{number}-{mode}'
        run=HERE/'runs'/name;run.mkdir(parents=True,exist_ok=False)
        config=dict(base,run_name=name,run_number=number,mode=mode,live=str(run/'data/live'),
                    routing={'ef':0 if mode=='baseline' else a.ef,'degree':32,'build_ef':192})
        (run/'config.json').write_text(json.dumps(config,indent=2)+'\n')
        (run/'choice-before-validation.json').write_text(json.dumps({'chosen_probes':12288,'rerank':400,
            'source':str(OLD/'choice-before-validation.json'),'source_sha256':sha(OLD/'choice-before-validation.json'),
            'no_validation_adaptation':True},indent=2)+'\n')
        runs.append({'name':name,'mode':mode,'config_sha256':sha(run/'config.json')})
    (HERE/'campaign.json').write_text(json.dumps({'status':'prepared','runs':runs,'profile_ef':a.ef,
        'native_library_sha256':sha(a.library),'profile_evidence':base['profile_evidence'],
        'python_binding_sources':{str(p):sha(p) for p in (HERE.parents[1]/'scripts/fissiondb').glob('*.py')},
        'runner_sources':{name:sha(HERE/name) for name in ('measure.py','routing.py','initialize.py','ingest.py','live_oracle.py','native_truth.py','mutations.py','mutation_audit.py','ann_crud.py','audit_ingest_journal.py','launch.py','crash_after_ack.py','capture_phase.py','controller.py')},
        'per_run_insertions':65536,'total_insertions':262144,'protocol':base['protocol']},indent=2)+'\n')

if __name__=='__main__':main()
