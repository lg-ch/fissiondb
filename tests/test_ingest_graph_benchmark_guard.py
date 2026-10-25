"""The isolated benchmark must see Python flags and coordinated freezes."""
import importlib.util
from pathlib import Path

PATH = Path(__file__).resolve().parents[1] / 'experiments/ingest_graph/resume_benchmark.py'
SPEC = importlib.util.spec_from_file_location('resume_benchmark_guard', PATH)
BENCH = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(BENCH)


def test_python_flags_do_not_hide_benchmark():
    for flags in ([], [b'-u'], [b'-W', b'ignore', b'-u'], [b'-X', b'dev']):
        assert BENCH.benchmark_script([b'/usr/bin/python3', *flags,
               b'/work/tests/bench_text_real.py', b'--target', b'1000000']) == '/work/tests/bench_text_real.py'


def test_non_benchmark_or_module_is_not_inferred_from_arguments():
    for args in ([b'python3', b'other.py', b'bench_data.npy'],
                 [b'python3', b'-c', b'benchmark()'],
                 [b'python3', b'-m', b'benchmark_package'],
                 [b'cat', b'bench_text_real.py']):
        assert BENCH.benchmark_script(args) is None


def test_sigstop_releases_slot(tmp_path):
    (tmp_path/'status').write_text('Name:\tpython3\nState:\tT (stopped)\n')
    assert BENCH.paused_process(tmp_path)


def test_cgroup_freeze_releases_slot_even_with_sleeping_process(tmp_path):
    proc = tmp_path/'proc'
    proc.mkdir()
    (proc/'status').write_text('Name:\tpython3\nState:\tS (sleeping)\n')
    (proc/'cgroup').write_text('0::/user.slice/test.service\n')
    cg = tmp_path/'cgroups'
    events = cg/'user.slice/test.service/cgroup.events'
    events.parent.mkdir(parents=True)
    events.write_text('populated 1\nfrozen 1\n')
    assert BENCH.paused_process(proc, cg)
    events.write_text('populated 1\nfrozen 0\n')
    assert not BENCH.paused_process(proc, cg)
