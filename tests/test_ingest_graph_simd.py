"""The optimized ingestion router must preserve the complete derived graph."""
from pathlib import Path
import platform
import subprocess

ROOT=Path(__file__).resolve().parents[1]

def test_exact_graph_simd_and_scalar_topology(tmp_path):
    flags=['-march=armv8.2-a+dotprod+fp16'] if platform.machine()=='aarch64' else ['-march=x86-64']
    binary=tmp_path/'check-graph'
    subprocess.run(['cc','-O2',*flags,'-std=c11','-Wall','-Wextra','-Werror','-Wno-misleading-indentation',str(ROOT/'tests/check_ingest_graph_simd.c'),'-lm','-o',str(binary)],check=True)
    result=subprocess.run([str(binary)],capture_output=True,text=True,timeout=60)
    assert result.returncode==0,result.stdout+result.stderr
    assert 'graph topology, repair, route IDs/scores/dot counts and guard pages passed' in result.stdout
