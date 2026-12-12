"""Create a fresh run configuration; root seals and launches it separately."""
import argparse
import json
from pathlib import Path
from protocol_helpers import publish, sha

HERE=Path(__file__).resolve().parent
ROOT=HERE.parents[1]
OLD=HERE.with_name('fission-live-4gb-113m-20261206')


def main():
    p=argparse.ArgumentParser()
    p.add_argument('--library',type=Path,required=True)
    p.add_argument('--build-evidence',type=Path,required=True)
    p.add_argument('--trial',choices=('pilot','steady'),required=True)
    p.add_argument('--attempt',default='a1')
    a=p.parse_args()
    assert a.attempt.isalnum(), 'Attempt must be an unambiguous new suffix'
    library=a.library.resolve();build=a.build_evidence.resolve()
    assert library.is_file() and build.is_file()
    run=HERE/'runs'/f'{a.trial}-{a.attempt}'
    run.mkdir(parents=True,exist_ok=False)
    config=json.loads((OLD/'runs/run2-graph-mask/config.json').read_text())
    cycle=65536 if a.trial=='pilot' else 300032
    config.update(run_name=run.name,trial=a.trial,attempt=a.attempt,
        live=str(run/'data/writer'),cycles=4,rows_per_cycle=cycle,
        insertions=cycle*4,offered_rate=1000,batch_size=256,max_freshness_seconds=900,cycle_ack_catchup_seconds=2.0,
        native_library=str(library),native_library_sha256=sha(library),
        native_build_evidence={'path':str(build),'sha256':sha(build)},
        exact_filter_mask=True,mode='delayed-prepared-generations',
        normalizer_library=config['normalizer_library'],memory_max=4_000_000_000,
        query_context_memory_bytes=1_000_000_000,
        protocol_document={'path':str(HERE/'protocol_v2.json'),'sha256':sha(HERE/'protocol_v2.json')},
        shared_cgroup=True,private_bank_count=2,min_free_disk_bytes=50_000_000_000,
        runner_entrypoint='run_v2.py',writer_checkpoint_each_publication=True,
        runner_source_names=['run_v2.py','reader.py','measure.py','generation.py','routing.py','mask.py','native_truth.py','protocol_helpers.py'],
        allowed_runtime_seconds=3600 if a.trial=='pilot' else 7200)
    config['initial_plan']['live_insertions']=cycle*4
    config['protocol']={'fixed_query_nprobe':12288,'fixed_query_rerank':400,
        'offered_rate':1000,'initial_warmup_queries':16,'native_generation_serial_start':1,
        'publication_cycles':4,'rows_per_cycle':cycle,'mutations_per_cycle':8,
        'writer_checkpoint':'After each Fission drain and before prepared bank export; synchronous time included in unchanged offered clock.',
        'source_queue':'source-backed virtual arrival schedule, not an external durable ingestion journal',
        'native_ack':'native durable indexed ACK; publication has its own later boundary',
        'minimum_panel_per_generation':64,
        'steady_is_still_bounded_trial':'No multi-day or 1B qualification implied'}
    publish(run/'config.json',config)
    inputs=[Path(config['truth']),Path(config['cases']),Path(config['normalizer_library']),
            Path(config['profile_evidence']['path']),HERE/'protocol_v2.json',library,build]
    publish(run/'prepared-inputs.json',{'status':'prepared-not-launched','config_sha256':sha(run/'config.json'),
        'inputs':{str(x):sha(x) for x in inputs},
        'python_bindings':{str(x):sha(x) for x in (ROOT/'scripts/fissiondb').glob('*.py')}})
    print(run)

if __name__=='__main__':
    main()
