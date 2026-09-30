"""Tail bounds, numeric contracts and runtime selection for x86 floats."""
import os
from pathlib import Path
import platform
import subprocess
import pytest

ROOT=Path(__file__).resolve().parents[1]

@pytest.fixture(scope='module')
def float_checker(tmp_path_factory):
    if platform.machine()!='x86_64':pytest.skip('x86 instruction tests')
    binary=tmp_path_factory.mktemp('float_kernels')/'check'
    subprocess.run(['gcc','-O3','-march=x86-64','-std=c11',str(ROOT/'tests/check_x86_float.c'),'-lm','-o',str(binary)],check=True)
    return binary

@pytest.mark.parametrize('disabled,narrow,wide', [('0','0','0'),('0','0','1'),('0','1','1'),('1','0','1')])
def test_float_kernels_and_dispatch(float_checker,disabled,narrow,wide):
    env={**os.environ,'FISSIONDB_DISABLE_X86_FLOAT':disabled,'FISSIONDB_DISABLE_AVX512':narrow,'FISSIONDB_ENABLE_AVX512_FLOAT':wide}
    run=subprocess.run([str(float_checker)],env=env,capture_output=True,text=True,timeout=30)
    if run.returncode==77:pytest.skip('AVX2/FMA/F16C unavailable')
    assert run.returncode==0,run.stdout+run.stderr
    mode=0 if disabled=='1' else (2 if wide=='1' and narrow=='0' and 'wide=1' in run.stdout else 1)
    assert f'mode={mode} ' in run.stdout
    assert 'all dimensions 1..1024 and guard pages' in run.stdout
