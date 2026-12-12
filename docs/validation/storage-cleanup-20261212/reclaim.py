#!/usr/bin/env python3
"""Remove only large, reproducible payloads from the enumerated roots.
Default: inventory only. --apply: save/fsync plan, skip open inodes, unlink
checked files until 50% of root filesystem is available (+5 GB margin).
Never walks symlink directories or removes source, Git, Codex state or reports.
"""
import argparse,collections,datetime,fcntl,hashlib,json,os,pathlib,stat,sys,time
P=pathlib.Path
HERE=P(__file__).resolve().parent
ROOTS=[
'/root/mangrove-adaptive-113m','/root/mangrove-adaptive-generic','/root/mangrove-campaign',
'/root/mangrove-product-release','/root/mangrove-adaptive-anchors','/root/mangrove-gb10-opti-20260921',
'/root/mangrove-adaptive-loss','/root/mangrove-datasets','/root/fissiondb-qdrant50m',
'/root/fission-qdrant10m-contiguous-20260927','/root/fission-qdrant10m-aws-20261003',
'/root/fission-live-controlled-20260926','/root/fission-live-regression-io','/root/fission-live-regression-base',
'/root/fission-native-comparison-20260927','/root/fission-test-tmp',
'/root/deep100m','/root/deep10m','/root/deep1b','/root/wiki40m','/root/wikiit','/root/wikiall',
'/root/workspace','/root/.cache',
'/home/chatelet/fission-production-scale-20261210',
'/home/chatelet/.cache','/home/chatelet/Téléchargements/Voxtral',
'/home/chatelet/.local/share/Trash/files',
]
MODEL_SUFFIXES={'.safetensors','.gguf','.pt','.pth','.onnx','.ckpt'}
DATA_SUFFIXES={'.bin','.f16bin','.fbin','.fvecs','.bvecs','.ivecs','.codes','.rows','.pages','.values','.npy','.parquet','.arrow','.cat','.range','.rng','.u32','.i64','.f64','.valid8'}
PROTECTED_PARTS={'.git','.codex','codex','chatgpt','sessions','archived_sessions','benchmark-results','results','results-clean','reports','proofs','evidence','truth','oracles','queries','queries_jsonl','gt-check'}
PROTECTED_NAMES=('query','queries','groundtruth','ground_truth','oracle','truth','report','result','manifest','audit','proof','evidence','gt-')
ROOT_DEV=os.stat('/').st_dev

def now():return datetime.datetime.now(datetime.timezone.utc).isoformat()
def space():
 s=os.statvfs('/');return {'total':s.f_blocks*s.f_frsize,'available':s.f_bavail*s.f_frsize,'free_including_reserved':s.f_bfree*s.f_frsize}
def snapshot(p):
 s=p.lstat()
 return {'dev':s.st_dev,'ino':s.st_ino,'size':s.st_size,'allocated':s.st_blocks*512,'mtime_ns':s.st_mtime_ns,'ctime_ns':s.st_ctime_ns,'nlink':s.st_nlink,'mode':s.st_mode}
def save(path,obj):
 with path.open('x') as f:json.dump(obj,f,indent=2);f.write('\n');f.flush();os.fsync(f.fileno())
 os.chmod(path,0o644)
 fd=os.open(path.parent,os.O_RDONLY|os.O_DIRECTORY);os.fsync(fd);os.close(fd)
def protected(p):
 return bool(set(x.lower() for x in p.parts)&PROTECTED_PARTS) or any(t in p.name.lower() for t in PROTECTED_NAMES) or p.name.lower().startswith('gt.')
def kind(p,root):
 if protected(p):return None
 if p.suffix.lower() in {'.json','.jsonl','.csv','.npz','.md','.txt','.py','.sh','.c','.cc','.cpp','.h','.hpp','.rs','.js','.ts','.sql','.ipynb','.yaml','.yml','.toml'}:return None
 if p.suffix.lower()=='.log' and p.name!='live.log':return None
 if '.cache' in root.parts:
  if p.suffix.lower() in {'.json','.jsonl','.csv','.npz','.log','.md','.txt','.py','.sh'}:return None
  return 'rebuildable_cache' if p.stat().st_size>=100_000_000 else None
 if root==P('/home/chatelet/.local/share/Trash/files'):
  return 'discarded_model_weights' if p.suffix.lower() in MODEL_SUFFIXES else None
 if root in [P('/root/workspace'),P('/home/chatelet/Téléchargements/Voxtral')]:
  if p.suffix.lower() in MODEL_SUFFIXES or p.name.startswith(('pytorch_model','model-')) and p.suffix=='.bin':return 'model_weights_or_training_checkpoint'
  return None
 if p.suffix.lower() in MODEL_SUFFIXES:return 'model_weights_or_training_checkpoint'
 if p.suffix.lower() in DATA_SUFFIXES:return 'benchmark_dataset_or_index'
 if p.name=='live.log' and 'live' in p.parent.name:return 'native_vector_journal'
 if p.name.endswith(('.db','.db-wal','.db-shm')) and p.name.startswith('text.db'):return 'abandoned_bm25_database'
 return None

def collect():
 rows=[]; errors=[]
 for name in ROOTS:
  root=P(name)
  if root.is_symlink() or not root.exists():continue
  for base,dirs,files in os.walk(root,followlinks=False,onerror=lambda e:errors.append(str(e))):
   dirs[:]=[d for d in dirs if not protected(P(base,d)) and not P(base,d).is_symlink()]
   for name in files:
    p=P(base,name)
    try:
     s=snapshot(p)
     if not stat.S_ISREG(s['mode']) or s['dev']!=ROOT_DEV or s['size']<10_000_000 or p.resolve()!=p:continue
     reason=kind(p,root)
     if not reason:continue
     priority=1
     if str(p).startswith('/home/chatelet/fission-production-scale-20261210/'):priority=4
     if str(p).startswith('/root/mangrove-datasets/msmarco-e78737fe/') and (p.name=='base.f16bin' and p.parent.name=='msmarco-e78737fe' or any(a in p.parts for a in ('index-200k','residual-200k'))):priority=3
     rows.append({'path':str(p),'root':str(root),'reason':reason,'priority':priority,**s})
    except (OSError,ValueError) as e:errors.append(str(e))
 # A symlink alias never counts as a physical copy. Only remove hardlinked groups
 # when every link has been independently inventoried as an eligible payload.
 by_inode=collections.defaultdict(list)
 for r in rows:by_inode[(r['dev'],r['ino'])].append(r)
 groups=[]; held=[]
 for key,rs in by_inode.items():
  rs=list({r['path']:r for r in rs}.values())
  if len(rs)!=rs[0]['nlink']:held.extend(rs);continue
  groups.append({'paths':rs,'allocated':rs[0]['allocated'],'priority':max(r['priority'] for r in rs)})
 groups.sort(key=lambda g:(g['priority'],-g['allocated']))
 return groups,held,errors

def open_inodes(keys):
 found=collections.defaultdict(list); inaccessible=[]
 for proc in P('/proc').glob('[0-9]*'):
  comm='unknown'
  try:
   comm=(proc/'comm').read_text().strip()
   for fd in (proc/'fd').iterdir():
    try:
     s=fd.stat();key=(s.st_dev,s.st_ino)
     if key in keys:found[key].append({'pid':int(proc.name),'comm':comm,'kind':'fd'})
    except FileNotFoundError:pass
   for line in (proc/'maps').read_text().splitlines():
    a=line.split(None,5)
    if len(a)<5 or a[4]=='0':continue
    major,minor=(int(x,16) for x in a[3].split(':'));key=(os.makedev(major,minor),int(a[4]))
    if key in keys:found[key].append({'pid':int(proc.name),'comm':comm,'kind':'mapping'})
  except FileNotFoundError:pass
  except PermissionError:inaccessible.append({'pid':int(proc.name),'comm':comm})
 return found,inaccessible

def main():
 ap=argparse.ArgumentParser(description=__doc__);ap.add_argument('--apply',action='store_true');args=ap.parse_args()
 lock=(HERE/'reclaim.lock').open('a');fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
 groups,held,errors=collect();before=space();target=before['total']//2+5_000_000_000
 stamp=datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%S')
 run=HERE/('admin-'+stamp if os.getuid()==0 else 'user-'+stamp);run.mkdir(mode=0o755)
 plan={'utc':now(),'uid':os.getuid(),'script_sha256':hashlib.sha256(P(__file__).read_bytes()).hexdigest(),'before':before,'target_available_bytes':target,'roots':ROOTS,'groups':groups,'held_external_hardlinks':held,'errors':errors,'eligible_unique_bytes':sum(g['allocated'] for g in groups),'protected':'Codex state/sessions, Git/source, JSON/JSONL/NPZ/CSV results, reports, ordinary logs, external disks. Large payloads only; symlinks never followed.'}
 save(run/'plan.json',plan)
 print(json.dumps({'run':str(run),'apply':args.apply,'before':before,'eligible_bytes':plan['eligible_unique_bytes'],'inodes':len(groups),'scan_errors':len(errors)}),flush=True)
 if not args.apply:return
 if os.getuid()!=0:raise SystemExit('--apply requires root to check all process handles; use the local exact plan for unprivileged cleanup')
 keys={(g['paths'][0]['dev'],g['paths'][0]['ino']) for g in groups}
 busy,denied=open_inodes(keys)
 save(run/'preflight.json',{'utc':now(),'busy':[{'inode':list(k),'processes':v} for k,v in busy.items()],'inaccessible':denied})
 if denied:raise SystemExit('Cannot inspect some process handles; no deletions performed. See preflight.json.')
 deleted=0;deleted_bytes=0;skips=[];dirs=set()
 with (run/'deletions.jsonl').open('x') as ledger:
  os.chmod(run/'deletions.jsonl',0o644)
  for group in groups:
   if space()['available']>=target:break
   rs=group['paths'];key=(rs[0]['dev'],rs[0]['ino'])
   current_busy,current_denied=open_inodes({key})
   if current_denied:raise RuntimeError('Process visibility changed; stopping before next unlink')
   if key in busy or key in current_busy:skips.append({'paths':[r['path'] for r in rs],'reason':'open_or_mapped'});continue
   # Recheck original identity before deleting the entire hardlink group.
   valid=True
   for r in rs:
    p=P(r['path'])
    try:
     current=snapshot(p)
     if current!={k:r[k] for k in current} or p.resolve()!=p or protected(p):valid=False
    except OSError:valid=False
   if not valid:skips.append({'paths':[r['path'] for r in rs],'reason':'identity_changed'});continue
   ledger.write(json.dumps({'event':'intent','utc':now(),'paths':[r['path'] for r in rs],'allocated':group['allocated']})+'\n');ledger.flush();os.fsync(ledger.fileno())
   for r in rs:
    p=P(r['path']);s=p.lstat()
    if not stat.S_ISREG(s.st_mode) or (s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns)!=(r['dev'],r['ino'],r['size'],r['mtime_ns']):raise RuntimeError('Identity changed during unlink: '+str(p))
    p.unlink();dirs.add(p.parent);deleted+=1
   deleted_bytes+=group['allocated']
   ledger.write(json.dumps({'event':'deleted','utc':now(),'paths':[r['path'] for r in rs],'allocated':group['allocated']})+'\n');ledger.flush();os.fsync(ledger.fileno())
  for d in dirs:
   fd=os.open(d,os.O_RDONLY|os.O_DIRECTORY);os.fsync(fd);os.close(fd)
 result={'utc':now(),'status':'complete' if space()['available']>=target else 'eligible_payloads_exhausted','before':before,'after':space(),'target_available_bytes':target,'files_deleted':deleted,'allocated_bytes_unlinked':deleted_bytes,'skipped':skips,'scan_errors':errors,'run':str(run)}
 save(run/'result.json',result)
 print(json.dumps(result,indent=2),flush=True)
if __name__=='__main__':main()
