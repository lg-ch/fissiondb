#!/usr/bin/env python3
"""One-shot exact ordered-rank sidecar from actual immutable base-tag postings.

Reads only metadata. Prefix equivalence is proved by a laminar interval tree:
each node's actual source bitmap must equal the union of its descendant leaves.
Identical intervals and payload aliases are deduplicated, never approximated.
The output mmap is the only allocation proportional to rank_bits * base_n.
A failed output remains *.partial, with failure.json in the exclusive work dir.
"""
from __future__ import annotations
import argparse
import ctypes as C
import ctypes.util
import fcntl
import hashlib
import json
import mmap
import os
from pathlib import Path
import re
import resource
import struct
import subprocess
import sys
import time
import traceback
from bisect import bisect_left, bisect_right

SOURCE_HEADER = struct.Struct('<8s9Q')
SOURCE_ENTRY = struct.Struct('<256sQQQ')
OUTPUT_HEADER = struct.Struct('<8s24Q128s16s168s')
MAX_INDEX = 64 << 20
MAX_PAYLOAD = 512 << 20
ROOT = Path(__file__).resolve().parents[2]


def identity(path_or_fd):
    s = os.fstat(path_or_fd) if isinstance(path_or_fd, int) else os.stat(path_or_fd, follow_symlinks=False)
    return dict(device=s.st_dev, inode=s.st_ino, size=s.st_size, mtime_ns=s.st_mtime_ns, ctime_ns=s.st_ctime_ns)


def new_json(path, value):
    with Path(path).open('x') as out:
        json.dump(value, out, sort_keys=True, indent=2)
        out.write('\n'); out.flush(); os.fsync(out.fileno())


def memory():
    out = {'maxrss_bytes': resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024}
    try:
        cg = next(line[3:] for line in Path('/proc/self/cgroup').read_text().splitlines() if line.startswith('0::'))
        for key in ('memory.max', 'memory.peak', 'memory.current', 'memory.events', 'memory.swap.max', 'memory.swap.current'):
            out[key] = (Path('/sys/fs/cgroup') / cg.lstrip('/') / key).read_text().strip()
    except (OSError, StopIteration):
        pass
    return out


class Native:
    def __init__(self, helper=None):
        self.r = C.CDLL(ctypes.util.find_library('roaring') or 'libroaring.so')
        self.x = C.CDLL(ctypes.util.find_library('xxhash') or 'libxxhash.so')
        specs = {
            'roaring_bitmap_portable_deserialize_size': ([C.c_void_p, C.c_size_t], C.c_size_t),
            'roaring_bitmap_portable_deserialize_safe': ([C.c_void_p, C.c_size_t], C.c_void_p),
            'roaring_bitmap_free': ([C.c_void_p], None),
            'roaring_bitmap_or_inplace': ([C.c_void_p, C.c_void_p], None),
            'roaring_bitmap_equals': ([C.c_void_p, C.c_void_p], C.c_bool),
            'roaring_bitmap_get_cardinality': ([C.c_void_p], C.c_uint64),
            'roaring_bitmap_maximum': ([C.c_void_p], C.c_uint32),
        }
        for name, (args, ret) in specs.items():
            fn = getattr(self.r, name); fn.argtypes, fn.restype = args, ret
        self.x.XXH64.argtypes = [C.c_void_p, C.c_size_t, C.c_uint64]; self.x.XXH64.restype = C.c_uint64
        if helper:
            self.h = C.CDLL(str(Path(helper).resolve()))
            self.h.ordered_rank_builder_add.argtypes = [C.c_void_p, C.c_uint64, C.c_uint, C.c_uint64, C.c_void_p]
            self.h.ordered_rank_builder_add.restype = C.c_int
            self.h.ordered_rank_builder_check.argtypes = [C.c_void_p, C.c_uint64, C.c_uint, C.c_uint64, C.c_void_p, C.POINTER(C.c_uint64)]
            self.h.ordered_rank_builder_check.restype = C.c_int
            self.h.ordered_rank_builder_header_size.restype = C.c_size_t
            if self.h.ordered_rank_builder_header_size() != OUTPUT_HEADER.size:
                raise ValueError('Shared format header layout mismatch')

    def xxh(self, data):
        return self.x.XXH64(data, len(data), 0)


def pread_all(fd, count, offset):
    pieces = []
    while count:
        raw = os.pread(fd, count, offset)
        if not raw: raise ValueError('Truncated source')
        pieces.append(raw); count -= len(raw); offset += len(raw)
    return b''.join(pieces)


def parse_source(fd, native, field, kind, expected_dictionary_count=None):
    if sys.byteorder != 'little': raise ValueError('Little-endian host required')
    if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_-]*', field) or len(field.encode()) >= 128:
        raise ValueError('Invalid field name')
    if kind not in ('timestamp', 'int64', 'float64'): raise ValueError('Unsupported ordered kind')
    initial = identity(fd)
    hraw = pread_all(fd, SOURCE_HEADER.size, 0)
    magic, version, n, fingerprint, count, index_bytes, index_hash, payload_bytes, file_bytes, header_hash = SOURCE_HEADER.unpack(hraw)
    if magic != b'FISBTG01' or version != 1 or not 0 < n <= 2**32:
        raise ValueError('Invalid base tags header')
    if index_bytes != count * SOURCE_ENTRY.size or not 0 < index_bytes <= MAX_INDEX:
        raise ValueError('Invalid source index size')
    if file_bytes != initial['size'] or file_bytes != 80 + index_bytes + payload_bytes or native.xxh(hraw[:72]) != header_hash:
        raise ValueError('Invalid source length/header checksum')
    raw = pread_all(fd, index_bytes, 80)
    if native.xxh(raw) != index_hash: raise ValueError('Invalid source index checksum')
    entries, previous, payload_refs = [], b'', {}
    prefix = f'#ord:{field}:{kind}:'
    selected = []
    for i in range(count):
        keyraw, offset, size, checksum = SOURCE_ENTRY.unpack_from(raw, i * SOURCE_ENTRY.size)
        key = keyraw.split(b'\0', 1)[0]
        if not key or len(key) == 256 or key <= previous or keyraw[len(key):] != bytes(256-len(key)):
            raise ValueError('Noncanonical, duplicate or unsorted source keys')
        previous = key
        name = key.decode('utf-8', 'strict')
        if any(ord(c)<32 or ord(c)==127 for c in name): raise ValueError('Control character in source key')
        if not 0 < size <= MAX_PAYLOAD or offset < 80+index_bytes or offset+size > file_bytes:
            raise ValueError('Invalid source payload bounds')
        ref = (offset, size, checksum)
        if offset in payload_refs and payload_refs[offset] != ref: raise ValueError('Inconsistent payload alias')
        payload_refs[offset] = ref
        entry = dict(key=name, offset=offset, size=size, checksum=checksum)
        entries.append(entry)
        if name.startswith(prefix):
            suffix = name[len(prefix):]
            match = re.fullmatch(r'(0|[1-9][0-9]*):([0-9a-f]*)', suffix)
            if not match: raise ValueError('Malformed selected ordered prefix')
            bits, digits = int(match[1]), match[2]
            if bits > 64 or bits % 4 or len(digits) != bits//4:
                raise ValueError('Noncanonical selected ordered prefix')
            value = int(digits, 16) if digits else 0
            entry.update(bits=bits, prefix=value)
            selected.append(entry)
    ranges = sorted((x[0],x[0]+x[1]) for x in payload_refs.values())
    if any(a[1] > b[0] for a,b in zip(ranges,ranges[1:])): raise ValueError('Overlapping source payloads')
    leaves = [e for e in selected if e['bits'] == 64]
    dictionary = sorted(e['prefix'] for e in leaves)
    if not dictionary or len(dictionary) != len(set(dictionary)):
        raise ValueError('Missing or duplicate exact leaves')
    if expected_dictionary_count is not None and len(dictionary) != expected_dictionary_count:
        raise ValueError('Unexpected dictionary count')
    expected = {f'{prefix}{bits}:{(value>>(64-bits)):0{bits//4}x}' if bits else prefix+'0:'
                for value in dictionary for bits in range(0,65,4)}
    if {e['key'] for e in selected} != expected:
        raise ValueError('Incomplete prefix family or prefix without a descendant leaf')
    nodes = {}
    for e in selected:
        bits = e['bits']; low = e['prefix'] << (64-bits) if bits else 0
        high = low + (1 << (64-bits)) - 1
        lo, hi = bisect_left(dictionary, low), bisect_right(dictionary, high)
        if lo == hi: raise ValueError('Empty prefix rank interval')
        e['interval'] = [lo+1, hi]
        node = nodes.setdefault((lo+1,hi), dict(lo=lo+1, hi=hi, entries=[], children=[]))
        node['entries'].append(e)
    stack, ordered = [], sorted(nodes.values(), key=lambda x:(x['lo'],-x['hi']))
    for node in ordered:
        while stack and node['lo'] > stack[-1]['hi']: stack.pop()
        if stack:
            parent=stack[-1]
            if node['hi'] > parent['hi']: raise ValueError('Non-laminar prefix family')
            parent['children'].append(node)
        elif node['lo'] != 1 or node['hi'] != len(dictionary):
            raise ValueError('Missing root prefix')
        stack.append(node)
        node['depth'] = len(stack)
    for node in ordered:
        if node['lo'] == node['hi']:
            node['leaf'] = next((e for e in node['entries'] if e['bits']==64), None)
            if not node['leaf']: raise ValueError('Rank singleton without exact leaf')
        else:
            cursor=node['lo']
            for child in node['children']:
                if child['lo'] != cursor: raise ValueError('Gap in prefix tree')
                cursor=child['hi']+1
            if cursor != node['hi']+1: raise ValueError('Incomplete prefix tree')
    d=len(dictionary); bits=d.bit_length(); blocks=(n+65535)//65536
    if bits > 32: raise ValueError('Dictionary exceeds rank format')
    checksums_offset=512+8*d
    data_offset=(checksums_offset+blocks*8+4095)&~4095
    file_size=data_offset+blocks*(bits+1)*8192
    return dict(source_identity=initial, base_n=n, fingerprint=fingerprint, source_header_hash=header_hash,
                source_index_hash=index_hash, source_file_bytes=file_bytes, field=field, kind=kind,
                dictionary=dictionary, dictionary_count=d, rank_bits=bits, block_count=blocks,
                checksums_offset=checksums_offset, data_offset=data_offset, file_bytes=file_size,
                selected_keys=len(selected), unique_intervals=len(nodes), tree_depth=max(x['depth'] for x in ordered),
                selected_payloads=len({(e['offset'],e['size'],e['checksum']) for e in selected}),
                root=ordered[0], header_raw=hraw, index_raw=raw)


def public_plan(plan):
    return {k:v for k,v in plan.items() if k not in ('root','header_raw','index_raw','dictionary')}


def compile_helper(path):
    source=Path(__file__).with_name('builder_core.c')
    cmd=['cc','-O3','-std=c11','-Wall','-Wextra','-Werror','-shared','-fPIC',str(source),'-o',str(path),'-lroaring']
    subprocess.run(cmd, check=True, capture_output=True, text=True)
    return cmd


def build(options):
    source=Path(options.source).resolve(strict=True)
    output=Path(options.output).absolute()
    work=Path(options.work_dir).absolute()
    partial=Path(str(output)+'.partial')
    work.mkdir(parents=False, exist_ok=False)
    started=time.monotonic()
    fd=-1; output_fd=-1; mapped=None
    report={'status':'running','source':str(source),'output':str(output),'work_dir':str(work),'started_ns':time.time_ns()}
    try:
        fd=os.open(source,os.O_RDONLY|os.O_NOFOLLOW)
        fcntl.flock(fd,fcntl.LOCK_SH|fcntl.LOCK_NB)
        native=Native()
        plan=parse_source(fd,native,options.field,options.kind,options.expected_dictionary_count)
        report['plan']=public_plan(plan)
        # Bounds include the mapped output, two serialized/decoded payloads,
        # one bitset upper bound per distinct non-singleton ancestor, and overhead.
        bitset_upper=plan['block_count']*(8192+128)
        tree_memory=max(1,plan['tree_depth']-1)*bitset_upper
        largest=max(e['size'] for node in walk(plan['root']) for e in node['entries'])
        memory_bound=plan['file_bytes']+tree_memory+2*largest+bitset_upper+(128<<20)
        report['working_memory_admission_bytes']=memory_bound
        if memory_bound > options.max_memory_bytes:
            raise ValueError(f'Conservative memory bound {memory_bound} exceeds {options.max_memory_bytes}')
        if plan['file_bytes'] > options.max_output_bytes: raise ValueError('Output budget exceeded; use posting fallback')
        fs=os.statvfs(output.parent); free=fs.f_bavail*fs.f_frsize
        report['disk_admission']={'free_bytes':free,'output_bytes':plan['file_bytes'],
                                  'reserve_bytes':options.reserve_bytes,'scratch_allowance_bytes':16<<20}
        if free < plan['file_bytes']+options.reserve_bytes+(16<<20): raise ValueError('Insufficient disk reserve')
        if output.exists() or partial.exists(): raise FileExistsError('Refusing existing output or partial')
        new_json(work/'plan.json',report)
        if options.plan_only:
            report.update(status='planned',elapsed_s=time.monotonic()-started,memory=memory())
            new_json(work/'report.json',report); return report
        helper=Path(options.helper).resolve(strict=True) if options.helper else work/'builder_core.so'
        if not options.helper: report['compile_command']=compile_helper(helper)
        native=Native(helper)
        report['provenance']={str(p):hashlib.sha256(p.read_bytes()).hexdigest()
            for p in (Path(__file__).resolve(),Path(__file__).with_name('builder_core.c').resolve(),
                      Path(__file__).with_name('format.h').resolve(),helper)}
        output_fd=os.open(partial,os.O_RDWR|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
        os.ftruncate(output_fd,plan['file_bytes'])
        mapped=mmap.mmap(output_fd,plan['file_bytes'],access=mmap.ACCESS_WRITE)
        data_address=C.addressof(C.c_char.from_buffer(mapped,plan['data_offset']))
        stats={'payload_reads':0,'payload_bytes':0,'source_checksums_verified':0,'prefix_keys_verified':0,
               'unique_intervals_verified':0,'leaf_count':0,'leaf_cardinality_sum':0}
        verified=set()
        def load(entry):
            raw=pread_all(fd,entry['size'],entry['offset'])
            os.posix_fadvise(fd,entry['offset'],entry['size'],os.POSIX_FADV_DONTNEED)
            if native.xxh(raw)!=entry['checksum']: raise ValueError('Payload checksum mismatch: '+entry['key'])
            if native.r.roaring_bitmap_portable_deserialize_size(raw,len(raw))!=len(raw):
                raise ValueError('Invalid portable payload size: '+entry['key'])
            ptr=native.r.roaring_bitmap_portable_deserialize_safe(raw,len(raw))
            if not ptr: raise ValueError('Invalid portable payload: '+entry['key'])
            card=native.r.roaring_bitmap_get_cardinality(ptr)
            if card and native.r.roaring_bitmap_maximum(ptr)>=plan['base_n']:
                native.r.roaring_bitmap_free(ptr); raise ValueError('Source ID outside base')
            stats['payload_reads']+=1; stats['payload_bytes']+=len(raw); stats['source_checksums_verified']+=1
            return ptr
        def visit(node):
            acc=None
            try:
                loaded_ref=None
                if node['lo']==node['hi']:
                    entry=node['leaf']; acc=load(entry)
                    loaded_ref=(entry['offset'],entry['size'],entry['checksum'])
                    card=native.r.roaring_bitmap_get_cardinality(acc)
                    if not card: raise ValueError('Empty exact leaf must not occupy dictionary rank')
                    rc=native.h.ordered_rank_builder_add(data_address,plan['base_n'],plan['rank_bits'],node['lo'],acc)
                    if rc: raise ValueError(f'Leaf overlap or invalid container (code {rc}): {entry["key"]}')
                    stats['leaf_count']+=1; stats['leaf_cardinality_sum']+=card
                else:
                    for child in node['children']:
                        nxt=visit(child)
                        if acc is None: acc=nxt
                        else:
                            try: native.r.roaring_bitmap_or_inplace(acc,nxt)
                            finally: native.r.roaring_bitmap_free(nxt)
                refs={}
                for entry in node['entries']: refs[(entry['offset'],entry['size'],entry['checksum'])]=entry
                for ref,entry in refs.items():
                    proof=(ref,node['lo'],node['hi'])
                    if ref==loaded_ref:
                        verified.add(proof); continue
                    if proof in verified: continue
                    actual=load(entry)
                    try:
                        if not native.r.roaring_bitmap_equals(acc,actual):
                            raise ValueError('Prefix differs from exact descendant leaf union: '+entry['key'])
                    finally: native.r.roaring_bitmap_free(actual)
                    verified.add(proof)
                stats['prefix_keys_verified']+=len(node['entries']); stats['unique_intervals_verified']+=1
                if stats['leaf_count'] and stats['leaf_count']%16==0:
                    print(json.dumps({'phase':'validate-prefixes-build-ranks',**stats}),flush=True)
                result=acc; acc=None; return result
            finally:
                if acc: native.r.roaring_bitmap_free(acc)
        presence=visit(plan['root'])
        try:
            present=C.c_uint64()
            rc=native.h.ordered_rank_builder_check(data_address,plan['base_n'],plan['rank_bits'],plan['dictionary_count'],presence,C.byref(present))
            if rc: raise ValueError(f'Output rank/presence/tail structural check failed: {rc}')
            if present.value != stats['leaf_cardinality_sum']: raise ValueError('Present count mismatch')
        finally: native.r.roaring_bitmap_free(presence)
        if stats['leaf_count']!=plan['dictionary_count'] or stats['prefix_keys_verified']!=plan['selected_keys']:
            raise ValueError('Incomplete verification coverage')
        dictionary=struct.pack('<'+'Q'*plan['dictionary_count'],*plan['dictionary'])
        mapped[512:512+len(dictionary)]=dictionary
        block_bytes=(plan['rank_bits']+1)*8192
        for bi in range(plan['block_count']):
            offset=plan['data_offset']+bi*block_bytes
            checksum=native.x.XXH64(data_address+bi*block_bytes,block_bytes,0)
            struct.pack_into('<Q',mapped,plan['checksums_offset']+8*bi,checksum)
        checksums=bytes(mapped[plan['checksums_offset']:plan['data_offset']])[:plan['block_count']*8]
        values=[1,512,plan['base_n'],plan['fingerprint'],plan['source_header_hash'],plan['source_index_hash'],plan['source_file_bytes'],
                plan['dictionary_count'],plan['rank_bits'],16,plan['block_count'],block_bytes,512,len(dictionary),
                plan['checksums_offset'],plan['block_count']*8,plan['data_offset'],plan['file_bytes']-plan['data_offset'],plan['file_bytes'],
                native.xxh(dictionary),native.xxh(checksums),0,present.value,0]
        header=OUTPUT_HEADER.pack(b'FISORD01',*values,options.field.encode(),options.kind.encode(),bytes(168))
        values[21]=native.xxh(header)
        header=OUTPUT_HEADER.pack(b'FISORD01',*values,options.field.encode(),options.kind.encode(),bytes(168))
        mapped[:512]=header
        mapped.flush(); os.fsync(output_fd)
        # Seal and hash the new artifact only, in small chunks.
        digest=hashlib.sha256()
        for off in range(0,len(mapped),8<<20): digest.update(mapped[off:off+(8<<20)])
        if identity(fd)!=plan['source_identity'] or identity(source)!=plan['source_identity']:
            raise ValueError('Source identity changed during build')
        if pread_all(fd,80,0)!=plan['header_raw'] or pread_all(fd,len(plan['index_raw']),80)!=plan['index_raw']:
            raise ValueError('Source header/index changed during build')
        report.update(status='verified',verification=stats,present_count=present.value,header_hash=values[21],
                      output_sha256=digest.hexdigest(),source_identity_after=identity(fd),elapsed_s=time.monotonic()-started,memory=memory())
        new_json(work/'verified.json',report)
        mapped.close(); mapped=None
        os.close(output_fd); output_fd=-1
        # link() is an atomic no-replace publication on the same filesystem.
        os.link(partial,output,follow_symlinks=False)
        parent_fd=os.open(output.parent,os.O_DIRECTORY|os.O_RDONLY)
        try: os.fsync(parent_fd); os.unlink(partial); os.fsync(parent_fd)
        finally: os.close(parent_fd)
        report.update(status='pass',output_identity=identity(output),elapsed_s=time.monotonic()-started,memory=memory())
        new_json(work/'report.json',report)
        print(json.dumps(report,sort_keys=True),flush=True)
        return report
    except BaseException as exc:
        report.update(status='failed',error=repr(exc),traceback=traceback.format_exc(),elapsed_s=time.monotonic()-started,memory=memory())
        new_json(work/'failure.json',report)
        raise
    finally:
        if mapped is not None: mapped.close()
        if output_fd>=0: os.close(output_fd)
        if fd>=0: os.close(fd)


def walk(node):
    yield node
    for child in node['children']: yield from walk(child)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--source',required=True); p.add_argument('--output',required=True); p.add_argument('--work-dir',required=True)
    p.add_argument('--field',default='published_at'); p.add_argument('--kind',default='timestamp')
    p.add_argument('--expected-dictionary-count',type=int)
    p.add_argument('--reserve-bytes',type=int,default=48_000_000_000)
    p.add_argument('--max-memory-bytes',type=int,default=4_000_000_000)
    p.add_argument('--max-output-bytes',type=int,default=1_500_000_000)
    p.add_argument('--helper'); p.add_argument('--plan-only',action='store_true')
    build(p.parse_args())

if __name__=='__main__': main()
