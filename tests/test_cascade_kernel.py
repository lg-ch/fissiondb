"""Compiled scoring contract: exact dots, weights and full candidate admission.

The optional CPU-only benchmark compares identical hot candidate buffers against
historical inline TQ1. It is opt-in because CI schedulers are not performance labs.
The deterministic code-generation guard remains enabled on every run.
"""
import ctypes as C
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import statistics
import subprocess
import sysconfig

import pytest

ROOT = Path(__file__).resolve().parents[1]
HARNESS = r'''
#include "static_cascade.c"
static uint64_t test_rng=1234567;
static uint32_t next_random(void){test_rng^=test_rng<<13;test_rng^=test_rng>>7;test_rng^=test_rng<<17;return test_rng;}

/* Frozen pre-generalization weight formula: the oracle is deliberately independent
 * of the fastpath and catches changes to floating expression order/quantization. */
static void historical_weights(RcIndex*x,uint32_t cell,const float*qn,const float*qr,RcWeights*w){
    float a[1024],ar[1024],weights[512],mx=0,norm=0;
    const int8_t*center=x->anchors+(size_t)cell*1024;
    for(int d=0;d<1024;d++){a[d]=center[d];norm+=a[d]*a[d];}
    float inv=1/sqrtf(norm);for(int d=0;d<1024;d++)a[d]*=inv;
    rot_seeded(a,ar,x->signs,1024);w->qa=dotf(qn,a,1024);
    for(int d=0;d<512;d++){weights[d]=qr[d]-w->qa*ar[d];mx=fmaxf(mx,fabsf(weights[d]));}
    w->scale=mx/127;w->sum=w->prefix_sum=0;
    for(int d=0;d<512;d++){int8_t v=(int8_t)lrintf(weights[d]/(mx+1e-9f)*127);w->sum+=v;if(d<RC_BITS)w->prefix_sum+=v;w->weights[(d%8)*64+d/8]=v;}
}
int check_weights(void){
    int8_t anchors[3*1024],signs[1024];float qn[1024],qr[1024];
    RcIndex x={0};x.m.input=x.m.D=1024;x.anchors=anchors;x.signs=signs;
    make_signs(signs,1024,52^0x51CA);
    for(int trial=0;trial<32;trial++){
        for(size_t j=0;j<sizeof anchors;j++)anchors[j]=(int8_t)((int)(next_random()%255)-127);
        float norm=0;for(int j=0;j<1024;j++){qn[j]=((int)(next_random()%2001)-1000)/1000.f;norm+=qn[j]*qn[j];}
        for(int j=0;j<1024;j++)qn[j]/=sqrtf(norm);rot_seeded(qn,qr,signs,1024);
        for(int cell=0;cell<3;cell++){
            RcWeights actual={0},expected={0};sc_weights(&x,cell,qn,qr,&actual);historical_weights(&x,cell,qn,qr,&expected);
            if(memcmp(&actual,&expected,sizeof actual))return 1;
        }
    }return 0;
}

/* Preserve runtime index geometry across the call boundary. This exercises
 * anchor normalization, the full rotation, quantization and weight layout for
 * an entire routed set, rather than only the final integer dot product. */
static __attribute__((noinline,noipa)) void current_weights_loop(
        RcIndex*x,const uint32_t*routes,uint32_t count,const float*qn,const float*qr,RcWeights*out){
    for(uint32_t r=0;r<count;r++)sc_weights(x,routes[r],qn,qr,out+r);
}
static __attribute__((noinline,noipa)) void historical_weights_loop(
        RcIndex*x,const uint32_t*routes,uint32_t count,const float*qn,const float*qr,RcWeights*out){
    for(uint32_t r=0;r<count;r++)historical_weights(x,routes[r],qn,qr,out+r);
}
double weights_benchmark(int current,uint64_t*checksum){
    enum { count=1536, cells=32768 };
    static int8_t*anchors;static int8_t signs[1024];static float qn[1024],qr[1024];
    static uint32_t routes[count];static RcWeights output[count];
    if(!anchors){
        anchors=malloc((size_t)cells*1024);if(!anchors)return -1;test_rng=993377;
        /* Only routed cells are read, but their spacing resembles the large
         * anchor table instead of a contiguous 1.5MiB microbenchmark array. */
        for(uint32_t r=0;r<count;r++){
            routes[r]=(r*997)%cells;
            for(uint32_t d=0;d<1024;d++)anchors[(size_t)routes[r]*1024+d]=(int8_t)((int)(next_random()%255)-127);
        }
        make_signs(signs,1024,52^0x51CA);float norm=0;
        for(uint32_t d=0;d<1024;d++){qn[d]=((int)(next_random()%2001)-1000)/1000.f;norm+=qn[d]*qn[d];}
        for(uint32_t d=0;d<1024;d++)qn[d]/=sqrtf(norm);rot_seeded(qn,qr,signs,1024);
    }
    RcIndex x={0};x.m.input=x.m.D=1024;x.anchors=anchors;x.signs=signs;
    double start=now_ms();
    if(current)current_weights_loop(&x,routes,count,qn,qr,output);
    else historical_weights_loop(&x,routes,count,qn,qr,output);
    double elapsed=now_ms()-start;*checksum=XXH64(output,sizeof(output),0);return elapsed;
}
int check_dots(uint32_t input){
    RcIndex x={0};x.m.input=input;x.m.D=8;while(x.m.D<input)x.m.D*=2;
    uint32_t bits=residual_bits_for(x.m.D),cd=residual_dim_for(x.m.D),streams=8/bits,stride=cd/streams;
    if(bits*cd!=512)return -1;
    for(int trial=0;trial<257;trial++){
        RcWeights w={0};uint8_t code[64];
        for(int j=0;j<64;j++)code[j]=(uint8_t)next_random();
        for(uint32_t d=0;d<cd;d++){
            int8_t weight=(int8_t)((int)(next_random()%255)-127);w.weights[(d%streams)*stride+d/streams]=weight;
            w.sum+=weight;if(d<RC_BITS/bits)w.prefix_sum+=weight;
        }
        for(int full=0;full<2;full++){
            uint32_t width=full?512:RC_BITS;int expected=0;
            for(uint32_t d=0;d<width/bits;d++){
                int u=(code[d*bits/8]>>((d*bits)%8))&((1<<bits)-1);
                int value=bits==4?2*(u>=8?u-16:u)+1:2*u-((1<<bits)-1);
                expected+=value*w.weights[(d%streams)*stride+d/streams];
            }
            if(sc_code_dot(bits,&w,code,width)!=expected)return 1;
        }
    }return 0;
}
static __attribute__((noinline,noipa)) uint64_t current_loop(const RcIndex*x,const RcWeights*w,const uint8_t*codes,uint32_t n,uint32_t repeats){
    uint64_t sum=0;uint32_t quantization=residual_bits_for(x->m.D);
    for(uint32_t r=0;r<repeats;r++)for(uint32_t i=0;i<n;i++)sum+=(int64_t)sc_code_dot(quantization,w+(i&63),codes+(size_t)i*32,256);
    return sum;
}
static __attribute__((noinline,noipa)) uint64_t historical_loop(const RcWeights*w,const uint8_t*codes,uint32_t n,uint32_t repeats){
    uint64_t sum=0;
    for(uint32_t r=0;r<repeats;r++)for(uint32_t i=0;i<n;i++)sum+=(int64_t)(2*score_tq1(codes+(size_t)i*32,w[i&63].weights,64,256)-w[i&63].prefix_sum);
    return sum;
}
double candidate_benchmark(int current,uint64_t*checksum){
    const uint32_t n=65536,repeats=16;uint8_t*codes=malloc((size_t)n*32);RcWeights weights[64]={0};RcIndex x={0};
    if(!codes)return -1;x.m.D=x.m.input=1024;test_rng=1234567;
    for(uint32_t j=0;j<n*32;j++)codes[j]=(uint8_t)next_random();
    for(int k=0;k<64;k++)for(int j=0;j<512;j++)weights[k].weights[j]=(int8_t)((int)(next_random()%255)-127);
    double start=now_ms();*checksum=current?current_loop(&x,weights,codes,n,repeats):historical_loop(weights,codes,n,repeats);
    double elapsed=now_ms()-start;free(codes);return elapsed;
}

/* Include score reconstruction, masks, early rejection and heap maintenance:
 * a dot-only loop let GCC hoist the dispatch even when production could not.
 * Buffers are shared across alternating runs; initialization/hash time is not
 * part of the measurement. The historical cell loop stays independent. */
enum { TEST_CELLS=256, TEST_CELL_SIZE=4096, TEST_POOL=4000 };
static RcPrefix*scan_records;
static uint8_t*scan_masks;
static RcWeights scan_weights[TEST_CELLS];
static int scan_initialize(void){
    if(scan_records)return 0;
    size_t n=(size_t)TEST_CELLS*TEST_CELL_SIZE;
    scan_records=malloc(n*sizeof(*scan_records));scan_masks=malloc(n);
    if(!scan_records||!scan_masks){free(scan_records);free(scan_masks);scan_records=NULL;return -1;}
    test_rng=1234567;
    for(size_t i=0;i<n;i++){
        RcPrefix*p=scan_records+i;
        p->gain=(uint16_t)(0x3000+(next_random()%4096));
        p->beta=(uint16_t)(0x3000+(next_random()%4096)|((next_random()&1)<<15));
        for(size_t j=0;j<sizeof(p->code);j+=4){uint32_t v=next_random();memcpy(p->code+j,&v,4);}
        scan_masks[i]=next_random()%4!=0;
    }
    return 0;
}
static void scan_set_weights(uint32_t bits){
    test_rng=7654321;memset(scan_weights,0,sizeof(scan_weights));
    uint32_t cd=512/bits,streams=8/bits;
    for(uint32_t c=0;c<TEST_CELLS;c++){
        RcWeights*w=scan_weights+c;
        w->qa=((int)(next_random()%1025)-512)/1024.f;w->scale=1.f/8192;
        for(uint32_t d=0;d<cd;d++){
            int8_t v=(int8_t)((int)(next_random()%255)-127);
            w->weights[(d%streams)*64+d/streams]=v;w->sum+=v;if(d<256/bits)w->prefix_sum+=v;
        }
    }
}
static __attribute__((noinline,noipa)) int historical_scan(
        const RcWeights*w,const RcPrefix*p,uint32_t count,const uint8_t*mask,
        uint32_t route,RcCandidate*hits,uint32_t*hn,uint32_t pool,RcStats*st,uint32_t early){
    for(uint32_t j=0;j<count;j++){
        if(mask&&!mask[j])continue;if(mask)st->stage1_scored++;
        int dot=2*score_tq1(p[j].code,w->weights,64,RC_BITS)-w->prefix_sum;
        float score=2.f*dot*w->scale*h2f(p[j].gain)+h2f(p[j].beta)*w->qa;
        if(!isfinite(score))return -4;
        if(early&&*hn==pool&&score<=hits[0].score)continue;
        RcCandidate v={.p=p[j],.position=j,.route=route,.score=score};rc_offer(hits,hn,pool,v);
    }return 0;
}
static int scalar_scan(uint32_t bits,const RcWeights*w,const RcPrefix*p,uint32_t count,
        const uint8_t*mask,uint32_t route,RcCandidate*hits,uint32_t*hn,uint32_t pool,RcStats*st,uint32_t early){
    uint32_t streams=8/bits;
    for(uint32_t j=0;j<count;j++){
        if(mask&&!mask[j])continue;if(mask)st->stage1_scored++;
        int dot=0;
        for(uint32_t d=0;d<256/bits;d++){
            int u=(p[j].code[d*bits/8]>>((d*bits)%8))&((1<<bits)-1);
            int value=bits==4?2*(u>=8?u-16:u)+1:2*u-((1<<bits)-1);
            dot+=value*w->weights[(d%streams)*64+d/streams];
        }
        float score=2.f*dot*w->scale*h2f(p[j].gain)+h2f(p[j].beta)*w->qa;
        if(!isfinite(score))return -4;
        if(early&&*hn==pool&&score<=hits[0].score)continue;
        RcCandidate v={.p=p[j],.position=j,.route=route,.score=score};rc_offer(hits,hn,pool,v);
    }return 0;
}
int check_scanner(uint32_t bits,int masked,int early){
    if(scan_initialize())return -1;scan_set_weights(bits);
    RcCandidate actual[137]={0},expected[137]={0};RcStats a={0},e={0};uint32_t an=0,en=0;
    for(uint32_t r=0;r<8;r++){
        size_t at=(size_t)r*TEST_CELL_SIZE;const uint8_t*mask=masked?scan_masks+at:NULL;
        if(sc_scan_prefix(bits,2.f,early,scan_weights+r,scan_records+at,513,mask,r,actual,&an,137,&a))return 1;
        if(scalar_scan(bits,scan_weights+r,scan_records+at,513,mask,r,expected,&en,137,&e,early))return 2;
    }
    return an!=en||memcmp(actual,expected,an*sizeof(*actual))||a.stage1_scored!=e.stage1_scored;
}
static __attribute__((noinline,noipa)) int scanner_loop(
        int current,const RcIndex*x,RcCandidate*hits,uint32_t*hn,RcStats*st){
    const uint32_t bits=residual_bits_for(x->m.D);
    for(uint32_t r=0;r<TEST_CELLS;r++){
        const RcPrefix*p=scan_records+(size_t)r*TEST_CELL_SIZE;
        int error=current?sc_scan_prefix(bits,2.f,1,scan_weights+r,p,TEST_CELL_SIZE,NULL,r,hits,hn,TEST_POOL,st):
            historical_scan(scan_weights+r,p,TEST_CELL_SIZE,NULL,r,hits,hn,TEST_POOL,st,1);
        if(error)return error;
    }return 0;
}
double scanner_benchmark(int current,uint64_t*checksum){
    if(scan_initialize())return -1;scan_set_weights(1);
    RcCandidate*hits=calloc(TEST_POOL,sizeof(*hits));if(!hits)return -1;
    RcIndex x={0};x.m.D=x.m.input=1024;RcStats st={0};uint32_t hn=0;
    double start=now_ms();int error=scanner_loop(current,&x,hits,&hn,&st);double elapsed=now_ms()-start;
    *checksum=XXH64(hits,hn*sizeof(*hits),st.stage1_scored);free(hits);
    return error?-1:elapsed;
}
'''


@pytest.fixture(scope='module')
def kernel(tmp_path_factory):
    root=tmp_path_factory.mktemp('cascade-kernel');source=root/'kernel.c';source.write_text(HARNESS)
    output=root/'kernel.so'
    arch=['-march=armv8.2-a+dotprod+fp16'] if platform.machine()=='aarch64' else ['-march=x86-64']
    inherited=shlex.split(sysconfig.get_config_var('CFLAGS') or '') if os.environ.get('FISSIONDB_KERNEL_PYTHON_FLAGS')=='1' else []
    overrides=shlex.split(os.environ.get('FISSIONDB_KERNEL_EXTRA_CFLAGS',''))
    if os.environ.get('FISSIONDB_RUN_KERNEL_BENCH')=='1':
        print('kernel compiler flags:',inherited+['-O3']+overrides+arch)
    subprocess.run(['cc',*inherited,'-O3',*overrides,*arch,'-DRC_BITS=256','-DRC_TOTAL_BITS=512','-std=c11',
        '-fopenmp','-shared','-fPIC','-I'+str(ROOT/'src/cascade'),str(source),
        str(ROOT/'src/cascade/readonly_live.c'),'-o',str(output),'-lm','-fopenmp','-luring',
        '-lroaring','-lxxhash','-lpthread','-lcurl'],check=True,capture_output=True)
    lib=C.CDLL(str(output));lib.check_weights.restype=C.c_int
    lib.check_dots.argtypes=[C.c_uint32];lib.check_dots.restype=C.c_int
    lib.candidate_benchmark.argtypes=[C.c_int,C.POINTER(C.c_uint64)];lib.candidate_benchmark.restype=C.c_double
    lib.check_scanner.argtypes=[C.c_uint32,C.c_int,C.c_int];lib.check_scanner.restype=C.c_int
    lib.scanner_benchmark.argtypes=[C.c_int,C.POINTER(C.c_uint64)];lib.scanner_benchmark.restype=C.c_double
    lib.weights_benchmark.argtypes=[C.c_int,C.POINTER(C.c_uint64)];lib.weights_benchmark.restype=C.c_double
    return lib,output


def test_historical_1024_weight_bytes(kernel):
    assert kernel[0].check_weights()==0


@pytest.mark.parametrize('dimension',[128,256,384,512,513,768,1024])
def test_prefix_full_dots_match_independent_scalar_quantizers(kernel,dimension):
    assert kernel[0].check_dots(dimension)==0


@pytest.mark.parametrize('bits',[1,2,4])
@pytest.mark.parametrize('masked',[False,True])
@pytest.mark.parametrize('early',[False,True])
def test_full_scanner_heap_scores_positions_and_masks(kernel,bits,masked,early):
    assert kernel[0].check_scanner(bits,masked,early)==0


def test_no_out_of_line_format_dispatch_inside_candidate_loops(kernel):
    objdump=shutil.which('objdump')
    if objdump is None: pytest.skip('objdump is required for the code-generation guard')
    assembly=subprocess.check_output([objdump,'-d','--disassemble=sc_query_impl',str(kernel[1])],text=True)
    assert '<sc_query_impl>:' in assembly
    assert not re.search(r'\b(?:bl|callq?)\b[^\n]*<sc_code_dot(?:[.+>])',assembly), (
        'Per-candidate format dispatch was outlined; historical TQ1 must inline into its loop')
    assert re.search(r'\b(?:bl|callq?)\b[^\n]*<sc_scan_prefix_tq1(?:[.+>])',assembly), (
        'The IO loop must dispatch to a specialized cell scanner, not dispatch once per candidate')


@pytest.mark.skipif(os.environ.get('FISSIONDB_RUN_KERNEL_BENCH')!='1',reason='opt-in CPU throughput check')
def test_candidate_kernel_throughput_against_historical_inline(kernel):
    lib,_=kernel;checksum=C.c_uint64();times={0:[],1:[]};digests=set()
    lib.candidate_benchmark(0,C.byref(checksum));lib.candidate_benchmark(1,C.byref(checksum))
    for run in range(10):
        for current in ((0,1) if run%2==0 else (1,0)):
            elapsed=lib.candidate_benchmark(current,C.byref(checksum));assert elapsed>0
            times[current].append(elapsed);digests.add(checksum.value)
    assert len(digests)==1
    reference=statistics.median(times[0]);actual=statistics.median(times[1])
    print(f'candidate kernel: historical={reference:.3f}ms current={actual:.3f}ms ratio={actual/reference:.3f}; 1048576 prefix dots/pass; checksum={next(iter(digests)):016x}')
    assert actual/reference<1.25, 'Candidate-only throughput regressed >25% versus inline historical TQ1'


@pytest.mark.skipif(os.environ.get('FISSIONDB_RUN_KERNEL_BENCH')!='1',reason='opt-in CPU throughput check')
def test_full_scanner_throughput_against_historical_heap_loop(kernel):
    lib,_=kernel;checksum=C.c_uint64();times={0:[],1:[]};digests=set()
    lib.scanner_benchmark(0,C.byref(checksum));lib.scanner_benchmark(1,C.byref(checksum))
    for run in range(12):
        for current in ((0,1) if run%2==0 else (1,0)):
            elapsed=lib.scanner_benchmark(current,C.byref(checksum));assert elapsed>0
            times[current].append(elapsed);digests.add(checksum.value)
    assert len(digests)==1, 'Scoring/admission changed the exact candidate heap'
    reference=statistics.median(times[0]);actual=statistics.median(times[1])
    print(f'full scanner + heap: historical={reference:.3f}ms current={actual:.3f}ms ratio={actual/reference:.3f}; 1048576 candidates, pool=4000; checksum={next(iter(digests)):016x}')
    assert actual/reference<1.10, 'Full candidate scoring regressed >10% versus historical TQ1 with heap'


@pytest.mark.skipif(os.environ.get('FISSIONDB_RUN_KERNEL_BENCH')!='1',reason='opt-in CPU throughput check')
def test_routed_weights_throughput_against_historical_1024(kernel):
    lib,_=kernel;checksum=C.c_uint64();times={0:[],1:[]};digests=set()
    lib.weights_benchmark(0,C.byref(checksum));lib.weights_benchmark(1,C.byref(checksum))
    for run in range(12):
        for current in ((0,1) if run%2==0 else (1,0)):
            elapsed=lib.weights_benchmark(current,C.byref(checksum));assert elapsed>0
            times[current].append(elapsed);digests.add(checksum.value)
    assert len(digests)==1, 'Normalization/rotation/quantization changed the weight bytes'
    reference=statistics.median(times[0]);actual=statistics.median(times[1])
    print(f'routed weights: historical={reference:.3f}ms current={actual:.3f}ms ratio={actual/reference:.3f}; 1536 anchors x 1024 dimensions; checksum={next(iter(digests)):016x}')
    assert actual/reference<1.10, 'Weight preparation regressed >10% versus the historical 1024 formula'
