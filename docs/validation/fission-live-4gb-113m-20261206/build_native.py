"""Compile an immutable source snapshot for both experimental routing modes."""
import hashlib,json,pathlib,shlex,subprocess
W=pathlib.Path(__file__).resolve().parent
R=W.parents[1]
OUT=W/'native'
SNAP=OUT/'source'
FLAGS=['-O3','-march=armv8.2-a+dotprod+fp16','-fPIC','-Wall','-Wextra','-Wno-unused-parameter','-std=c11','-fopenmp','-DFISSIONDB_EXPERIMENTAL_FROZEN_ROUTING','-DFISSIONDB_EXPERIMENTAL_FROZEN_FILTER_MASK']
SOURCES=['src/anchor.c','src/anchor_live.c','experiments/frozen_ingest_graph/router.c']
LINK=['-lm','-fopenmp','-luring','-lroaring','-lxxhash','-lpthread','-lcurl']
def sha(p):return hashlib.sha256(p.read_bytes()).hexdigest()
raw=subprocess.check_output(['gcc',*FLAGS,'-MM',*SOURCES],cwd=R,text=True)
deps=set()
for row in raw.replace('\\\n',' ').splitlines():
    deps.update(shlex.split(row.split(':',1)[1]))
deps=sorted({str(pathlib.Path(p)) for p in deps})
SNAP.mkdir(exist_ok=False)
files=[]
for rel in deps:
    source=R/rel;dest=SNAP/rel;dest.parent.mkdir(exist_ok=True,parents=True);dest.write_bytes(source.read_bytes())
    files.append({'path':rel,'bytes':dest.stat().st_size,'sha256':sha(dest)})
cmd=['gcc',*FLAGS,'-shared','-Wl,--no-undefined','-o',str(OUT/'libfission-frozen-instrumented.so'),*SOURCES,*LINK]
r=subprocess.run(cmd,cwd=SNAP,text=True,capture_output=True)
(OUT/'build.log').write_text(r.stdout+r.stderr);r.check_returncode()
report={'command':cmd,'working_directory':str(SNAP),'compiler':subprocess.check_output(['gcc','--version'],text=True).splitlines()[0],'files':files,'library_sha256':sha(OUT/'libfission-frozen-instrumented.so'),'modes':'Frozen routing graph EF chosen from previous preflight plus exact frozen eligibility mask. Adaptive live graph disabled. Separate from 2GB baseline binary.'}
with (OUT/'source-verification.json').open('x') as f:json.dump(report,f,indent=2);f.write('\n')
print(json.dumps({'files':len(files),'library_sha256':report['library_sha256']}))
