#!/usr/bin/env python3
"""Explicit ABBA ingestion experiment on independent copies of an existing index.

The controller holds the source lock, copies it afresh for each run, and launches
each measurement in a fresh, bounded user-systemd cgroup. It never opens the
source with the engine or deletes anything outside its own output collection.
"""
import os
os.environ.update(OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1')
import argparse
import ctypes as C
import fcntl
import hashlib
import json
from pathlib import Path
import resource
import shutil
import struct
import subprocess
import sys
import threading
import time
import traceback
import numpy as np

ROOT = Path(__file__).resolve().parents[2]
RUNNER_SHA256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def atom(path, value):
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(value, indent=2))
    tmp.replace(path)


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def metadata(root):
    return {str(p.relative_to(root)): dict(size=(s := p.stat()).st_size,
            inode=s.st_ino, device=s.st_dev, mtime_ns=s.st_mtime_ns)
            for p in sorted(root.rglob('*')) if p.is_file()}


def benchmark_script(args):
    """Recognize Python benchmark entrypoints, including `python -u script.py`."""
    if not args or 'python' not in Path(os.fsdecode(args[0])).name:
        return None
    skip_value = False
    for arg in args[1:]:
        value = os.fsdecode(arg)
        if skip_value:
            skip_value = False
            continue
        if value in ('-c', '-m'):
            return None  # No script filename; these require separate coordination.
        if value in ('-W', '-X'):
            skip_value = True
            continue
        if value.startswith('-'):
            continue
        if Path(value).name.startswith(('bench_', 'benchmark_', 'run_bench')):
            return value
        return None
    return None


def paused_process(proc, cgroups=Path('/sys/fs/cgroup')):
    """Both SIGSTOP and systemd freeze release the benchmark's CPU/IO work."""
    state = (proc/'status').read_text().split('State:', 1)[1].split()[0]
    if state in ('T', 'Z'):
        return True
    for line in (proc/'cgroup').read_text().splitlines():
        if line.startswith('0::'):
            events = cgroups/line[3:].lstrip('/')/'cgroup.events'
            try:
                return 'frozen 1' in events.read_text().splitlines()
            except FileNotFoundError:
                return False
    return False


def competitors():
    competitors = []
    for p in Path('/proc').iterdir():
        if not p.name.isdigit() or int(p.name) == os.getpid():
            continue
        try:
            args = (p/'cmdline').read_bytes().split(b'\0')
            script = benchmark_script(args)
            if script and not paused_process(p):
                competitors.append(dict(pid=int(p.name), script=script))
        except OSError:
            pass
    return competitors


def guard():
    found = competitors()
    if found:
        raise RuntimeError(f'Competing benchmark detected: {found}')


def wait_idle(progress):
    """Only call outside ingestion timers; contention there invalidates a run."""
    waited = False
    while found := competitors():
        waited = True
        progress(waiting_for=found)
        time.sleep(5)
    if waited:
        time.sleep(2)
        if competitors():
            wait_idle(progress)


def rebind_checkpoint(collection):
    """Change only copied file identities and the checksum, never cell topology."""
    path = collection/'live/fission.state'
    state = bytearray(path.read_bytes())
    xx = C.CDLL('libxxhash.so.0')
    xx.XXH64.argtypes = [C.c_void_p, C.c_size_t, C.c_uint64]
    xx.XXH64.restype = C.c_uint64
    def digest():
        payload = bytes(state[:-8])
        return xx.XXH64(payload, len(payload), 0)
    assert digest() == struct.unpack_from('<Q', state, len(state)-8)[0]
    h = list(struct.unpack_from('<16Q', state))
    assert h[1] == 2
    log, codes = [(collection/'live'/n).stat() for n in ('live.log', 'fission.codes')]
    assert h[5] == log.st_size, 'Require a fully checkpointed source'
    before = hashlib.sha256(state[128:-8]).hexdigest()
    h[3:5] = [log.st_dev, log.st_ino]
    h[6:8] = [codes.st_dev, codes.st_ino]
    struct.pack_into('<16Q', state, 0, *h)
    struct.pack_into('<Q', state, len(state)-8, digest())
    path.write_bytes(state)
    assert hashlib.sha256(state[128:-8]).hexdigest() == before
    return dict(cell_payload_sha256=before, header=h)


def prepare_truth(config, out):
    """Merge existing exhaustive old top100 with an exhaustive scan of the tail.

    Old candidates are rescored in float64. Their completeness relies on the
    supplied exhaustive float32 top100; all new rows are scanned in float64.
    This is not a new exhaustive scan of the original 10M rows.
    """
    source = Path(config['vectors_source'])
    with source.open('rb') as stream:
        n, dim = struct.unpack('<II', stream.read(8))
        assert n >= config['base_rows'] + config['add_rows']
        stream.seek(8 + config['base_rows']*dim*2)
        raw = stream.read(config['add_rows']*dim*2)
    x = np.frombuffer(raw, '<f2').reshape(-1, dim).astype('f4')
    np.save(out/'append.npy', x)
    q = np.load(config['queries_source'])[:config['query_count'], :dim].astype('f4')
    old = np.load(config['truth_source'])
    old_ids = old['ids'][:len(q)]
    assert old_ids.shape[1] >= 10 and int(old_ids.max()) < config['base_rows']
    q64 = q.astype('f8'); q64 /= np.linalg.norm(q64, axis=1, keepdims=True)
    x64 = x.astype('f8'); x64 /= np.linalg.norm(x64, axis=1, keepdims=True)
    base = np.memmap(source, dtype='<f2', mode='r', offset=8, shape=(n, dim))
    merged, merged_scores, previous = [], [], []
    new_ids = np.arange(config['base_rows'], config['base_rows']+len(x), dtype='i8')
    for i, query in enumerate(q64):
        vectors = base[old_ids[i]].astype('f8')
        vectors /= np.linalg.norm(vectors, axis=1, keepdims=True)
        old_scores = vectors @ query
        previous.append(old_ids[i][np.lexsort((old_ids[i], -old_scores))[:10]])
        scores = np.concatenate((old_scores, x64 @ query))
        ids = np.concatenate((old_ids[i], new_ids))
        best = np.lexsort((ids, -scores))[:10]
        merged.append(ids[best]); merged_scores.append(scores[best])
    np.save(out/'queries.npy', q)
    np.save(out/'before-gt.npy', np.asarray(previous))
    np.save(out/'after-gt.npy', np.asarray(merged))
    atom(out/'truth.json', dict(base_rows=config['base_rows'], added_rows=len(x), dimension=dim,
         query_count=len(q), new_neighbors_in_top10=int((np.asarray(merged)>=config['base_rows']).sum()),
         append_sha256=hashlib.sha256(raw).hexdigest(), old_gt_sha256=sha(Path(config['truth_source'])),
         query_sha256=sha(Path(config['queries_source'])),
         method=prepare_truth.__doc__, final_scores=merged_scores and np.asarray(merged_scores).tolist()))


def worker(config, out, run, mode):
    sys.path.insert(0, str(ROOT/'scripts'))
    os.environ['FISSIONDB_INGEST_THREADS'] = str(config['ingest_threads'])
    from fissiondb import AnchorIndex
    from fissiondb._anchor_native import _lib
    os.sched_setaffinity(0, set(config['cpu_pair']))
    cg = Path('/sys/fs/cgroup') / Path('/proc/self/cgroup').read_text().split('::')[-1].strip().lstrip('/')
    effective_cap = int((cg/'memory.max').read_text())
    assert config['memory_max']-os.sysconf('SC_PAGE_SIZE') < effective_cap <= config['memory_max']
    assert (cg/'memory.swap.max').read_text().strip() == '0'
    dest = out/'collection'; result = out/f'{run}-{mode}'; result.mkdir()
    q = np.load(out/'queries.npy'); x = np.load(out/'append.npy')
    phase = ['opening']; samples = []; stop = threading.Event(); monitor_errors = []
    interference = []; discarded_queries = []
    def monitor():
        while not stop.is_set():
            try:
                status = {k:v.strip() for k,v in (s.split(':',1) for s in Path('/proc/self/status').read_text().splitlines() if ':' in s)}
                samples.append(dict(t=time.monotonic(), phase=phase[0], rss=int(status['VmRSS'].split()[0])*1024,
                    cgroup=int((cg/'memory.current').read_text())))
                if phase[0] in ('ingesting','draining') and len(samples)%5 == 0:
                    if found := competitors():
                        interference.append(dict(t=time.monotonic(), phase=phase[0], processes=found))
            except Exception as e:
                monitor_errors.append(repr(e))
            stop.wait(.1)
    thread = threading.Thread(target=monitor, daemon=True); thread.start()
    def progress(**kw):
        atom(out/'progress.json', dict(run=run, mode=mode, phase=phase[0], **kw))
    progress()
    opening = time.monotonic()
    rows = []; before = []; search = []
    try:
        with AnchorIndex(dest, dest/'base.f16bin', residual_dir=dest/'residual', live_dir=dest/'live', auto_pack_bytes=0) as index:
            index.flush_fission(); open_seconds = time.monotonic()-opening
            initial = index.stats(); assert index.count == config['base_rows']
            assert initial['fission']['pending_cells'] == initial['fission']['preparing'] == 0
            assert index.residual_cache_stats['allocated_bytes'] == 0
            fds = [os.open(dest/'live'/n, os.O_RDONLY) for n in ('fission.codes','live.log','live.rows')]
            def query_phase(name, truth, count, budgets):
                phase[0] = name; progress(); os.sched_setaffinity(0, {config['cpu_pair'][-1]})
                summaries = []
                with (result/(name+'.jsonl')).open('x') as raw:
                    for probes in budgets:
                        group = []
                        with index.context(nprobe=probes, rerank=config['rerank'], threads=1) as ctx:
                            ctx.residual_io(batch_cells=64, overlap=True, direct=True)
                            for qi in np.random.default_rng(92026).permutation(count):
                                if len(group)%32 == 0:
                                    progress(probes=probes, completed=len(group))
                                while True:
                                    wait_idle(progress)
                                    for fd in fds: os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
                                    t = time.perf_counter_ns(); ids, scores, stats = ctx.search(q[qi])
                                    ms = (time.perf_counter_ns()-t)/1e6
                                    if not (found := competitors()):
                                        break
                                    discarded_queries.append(dict(phase=name, query=int(qi), probes=probes, competitors=found))
                                assert stats['live']['code_reads'] == stats['live']['direct_reads'] > 0
                                assert stats['live']['code_reads'] <= probes, 'Lost contiguous-cell IO'
                                item = dict(query=int(qi), probes=probes, ms=ms, ids=ids.tolist(), scores=scores.tolist(),
                                    recall=len(set(map(int,ids)) & set(map(int,truth[qi])))/10, stats=stats)
                                raw.write(json.dumps(item)+'\n'); group.append(item)
                        summaries.append(dict(probes=probes, count=count, recall=float(np.mean([r['recall'] for r in group])),
                            p50_ms=float(np.median([r['ms'] for r in group])), p95_ms=float(np.percentile([r['ms'] for r in group],95)),
                            mean_entries=float(np.mean([r['stats']['entries'] for r in group])),
                            mean_code_reads=float(np.mean([r['stats']['live']['code_reads'] for r in group]))))
                os.sched_setaffinity(0, set(config['cpu_pair']))
                return summaries
            before = query_phase('before', np.load(out/'before-gt.npy'), config['before_query_count'], [max(config['probes'])])
            phase[0] = 'waiting_before_ingestion'; wait_idle(progress)
            phase[0] = 'ingesting'; progress(added=0)
            started = time.perf_counter()
            for first in range(0, len(x), config['batch']):
                if found := competitors():
                    interference.append(dict(t=time.monotonic(), phase=phase[0], processes=found))
                t = time.perf_counter(); ids = index.insert_batch(x[first:first+config['batch']], group_commit=True)
                seconds = time.perf_counter()-t
                np.testing.assert_array_equal(ids, np.arange(config['base_rows']+first, config['base_rows']+first+len(ids)))
                rows.append(dict(first=first, count=len(ids), seconds=seconds))
                if len(rows)%16 == 0:
                    progress(added=first+len(ids), elapsed_seconds=time.perf_counter()-started, cells=index.fission_stats['cells'])
            acknowledged = time.perf_counter()-started
            phase[0] = 'draining'; progress(added=len(x)); index.flush_fission()
            total = time.perf_counter()-started
            final = index.stats(); assert index.count == config['base_rows']+len(x)
            assert final['fission']['pending_cells'] == final['fission']['preparing'] == 0
            graph = None
            if mode == 'graph':
                fn = _lib.anchor_index_experimental_graph_stats
                fn.argtypes = [C.c_void_p,C.POINTER(C.c_uint64)]; fn.restype = C.c_int
                values = (C.c_uint64*4)(); assert fn(index._handle,values) == 0
                graph = dict(zip(('bytes','approximate_routes','scan_routes','dot_products'), map(int,values)))
                assert graph['approximate_routes'] == len(x), graph
            search = query_phase('after', np.load(out/'after-gt.npy'), len(q), config['probes'])
            phase[0] = 'new_document_visibility'; progress()
            with index.context(nprobe=max(config['probes']), rerank=config['rerank'], threads=1) as ctx:
                ctx.residual_io(batch_cells=64, overlap=True, direct=True)
                visible = []
                for i in np.linspace(0,len(x)-1,min(64,len(x)),dtype=int):
                    ids, scores, _ = ctx.search(x[i])
                    visible.append(dict(id=config['base_rows']+int(i), found=(config['base_rows']+i) in ids,
                                        best_score=float(scores[0]), ids=ids.tolist()))
            for fd in fds: os.close(fd)
            phase[0] = 'closing'; progress()
        close_end = time.monotonic()
    finally:
        stop.set(); thread.join()
        atom(result/'memory.json', dict(samples=samples, errors=monitor_errors))
    phase_memory = {}
    for name in sorted(set(r['phase'] for r in samples)):
        part = [r for r in samples if r['phase']==name]
        phase_memory[name] = dict(peak_sampled_rss=max(r['rss'] for r in part), peak_sampled_cgroup=max(r['cgroup'] for r in part))
    resources = {name:(cg/name).read_text().strip() if (cg/name).exists() else None
                 for name in ('memory.max','memory.peak','memory.events','memory.swap.max','memory.stat','cpu.stat','io.stat')}
    events = dict(line.split() for line in resources['memory.events'].splitlines())
    assert int(events.get('oom',0)) == int(events.get('oom_kill',0)) == 0
    report = dict(run=run, mode=mode, open_seconds=open_seconds, append_count=len(x), acknowledged_seconds=acknowledged,
        drain_seconds=total-acknowledged, ingestion_including_drain_seconds=total,
        acknowledged_vectors_per_second=len(x)/acknowledged, drained_vectors_per_second=len(x)/total,
        first_batch_seconds=rows[0]['seconds'], first_batch_includes_lazy_graph_build=(mode=='graph'),
        later_batches_vectors_per_second=(len(x)-rows[0]['count'])/sum(r['seconds'] for r in rows[1:]),
        batches=rows, initial=initial, final=final, graph=graph, before=before, after=search,
        new_document_visibility=visible, resources=resources, memory=phase_memory,
        maxrss_bytes=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss*1024,
        native_library_sha256=sha(Path(_lib._name)), overall_seconds=close_end-opening,
        benchmark_sha256=RUNNER_SHA256, ingestion_timing_valid=not interference,
        interference=interference, discarded_queries=discarded_queries,
        protocol=config, limitation='10M resume + 50K tail; not a 400M build. Search is measured quiescent, not concurrently with ingestion.')
    atom(result/'report.json', report); phase[0]='complete'; progress()


def controller(config, out):
    from router import compile_engine
    source = Path(config['collection_source']).resolve(); dest = out/'collection'
    assert source != dest.resolve() and not dest.exists()
    lock = (source/'live/live.lock').open('rb'); fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    original = metadata(source); state_sha = sha(source/'live/fission.state')
    atom(out/'source-manifest.json',dict(files=original, checkpoint_sha256=state_sha))
    guard(); atom(out/'progress.json',dict(phase='compiling'))
    libs = dict(scan=compile_engine(out/'scan.so',ef=None), graph=compile_engine(out/'graph.so',**config['graph']))
    atom(out/'progress.json',dict(phase='ground_truth'))
    prepare_truth(config,out)
    runs=[]
    for run, mode in enumerate(config['order']):
        guard()
        if dest.exists():
            assert run>0 and (out/f'{run-1}-{config["order"][run-1]}'/'report.json').is_file()
            assert dest.parent == out and not dest.is_symlink()
            shutil.rmtree(dest)
        required=sum(v['size'] for v in original.values())+config['free_reserve_bytes']+config['add_rows']*10000
        assert shutil.disk_usage(out).free > required, 'Insufficient space for independent copy and reserve'
        atom(out/'progress.json',dict(phase='copying',run=run,mode=mode)); started=time.monotonic()
        subprocess.run(['cp','-R','--reflink=never','--sparse=always','--no-preserve=ownership,mode',str(source),str(dest)],check=True)
        assert metadata(source)==original, 'Source changed during copy'
        for name, item in original.items():
            copied=dest/name;s=copied.stat()
            assert s.st_size==item['size'] and (s.st_dev,s.st_ino)!=(item['device'],item['inode'])
            with copied.open('rb') as f:
                os.fsync(f.fileno());os.posix_fadvise(f.fileno(),0,0,os.POSIX_FADV_DONTNEED)
        checkpoint=rebind_checkpoint(dest)
        atom(out/f'copy-{run}.json',dict(seconds=time.monotonic()-started,checkpoint=checkpoint,files=metadata(dest)))
        unit=out.name+f'-{run}-{mode}'
        command=['systemd-run','--user','--quiet','--wait','--pipe','--unit='+unit,
            '-p','IOAccounting=yes','-p','CPUAccounting=yes',
            '-p','MemoryMax='+str(config['memory_max']),'-p','MemorySwapMax=0','-p','RuntimeMaxSec=3600',
            '-p','WorkingDirectory='+str(ROOT),'--setenv=FISSIONDB_ANCHOR_LIBRARY='+str(libs[mode]),
            '--setenv=FISSIONDB_INGEST_THREADS='+str(config['ingest_threads']),
            sys.executable,str(Path(__file__).resolve()),'--output',str(out),'--worker',str(run)]
        with (out/f'{run}-{mode}.log').open('x') as log:
            subprocess.run(command,stdout=log,stderr=subprocess.STDOUT,check=True)
        assert metadata(source)==original and sha(source/'live/fission.state')==state_sha
        runs.append(json.loads((out/f'{run}-{mode}'/'report.json').read_text()))
        print(json.dumps(dict(completed_run=run,mode=mode,vectors_per_second=runs[-1]['drained_vectors_per_second'],after=runs[-1]['after'])),flush=True)
    # Establish identical starting search, including candidate counts, every pass.
    def read_before(i):
        rows=[json.loads(x) for x in (out/f'{i}-{config["order"][i]}'/'before.jsonl').read_text().splitlines()]
        return [(r['query'],r['ids'],r['scores'],r['stats']['entries']) for r in rows]
    reference=read_before(0);same=all(read_before(i)==reference for i in range(1,len(runs)))
    summary=[]
    for mode in ('scan','graph'):
        selected=[r for r in runs if r['mode']==mode]
        summary.append(dict(mode=mode,mean_ingestion_seconds=float(np.mean([r['ingestion_including_drain_seconds'] for r in selected])),
            mean_vectors_per_second=float(np.mean([r['drained_vectors_per_second'] for r in selected])),
            max_rss_bytes=max(r['maxrss_bytes'] for r in selected),
            search=[dict(probes=p,mean_recall=float(np.mean([s['recall'] for r in selected for s in r['after'] if s['probes']==p])),
                         mean_p50_ms=float(np.mean([s['p50_ms'] for r in selected for s in r['after'] if s['probes']==p]))) for p in config['probes']]))
    atom(out/'report.json',dict(config=config,runs=runs,summary=summary,identical_starting_ids_scores_entries=same,source_unchanged=True))
    assert same,'Starting search differed: invalidate comparison'
    atom(out/'progress.json',dict(phase='complete',runs=len(runs)))


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--output',type=Path,required=True);parser.add_argument('--worker',type=int)
    args=parser.parse_args();out=args.output.resolve();config=json.loads((out/'config.json').read_text())
    try:
        if args.worker is not None:
            worker(config,out,args.worker,config['order'][args.worker])
        else:
            marker=(out/'started').open('x');marker.write(str(os.getpid()));marker.close()
            controller(config,out)
    except BaseException as e:
        atom(out/'failure.json',dict(error=repr(e),traceback=traceback.format_exc(),worker=args.worker))
        raise
