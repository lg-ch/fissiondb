#define _GNU_SOURCE
#include <assert.h>
#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <sys/mman.h>
#include <unistd.h>
#include "../src/anchor_x86.inc"
#include "../src/anchor_x86_float.inc"

#if defined(__x86_64__) && defined(__GNUC__)
static uint32_t seed=17381;
static float sample(void){seed=seed*1664525u+1013904223u;return ((int)(seed>>16)-32768)/32768.f;}
static void reference_fwht(float*x,int d){
    for(int h=1;h<d;h*=2)for(int i=0;i<d;i+=2*h)for(int j=i;j<i+h;j++){
        float a=x[j],b=x[j+h];x[j]=a+b;x[j+h]=a-b;
    }
    float s=1/sqrtf((float)d);for(int i=0;i<d;i++)x[i]*=s;
}
static void dimension(int d,int wide){
    size_t page=sysconf(_SC_PAGESIZE);uint8_t*maps[4];
    for(int k=0;k<4;k++){
        maps[k]=mmap(NULL,page*2,PROT_READ|PROT_WRITE,MAP_PRIVATE|MAP_ANONYMOUS,-1,0);
        assert(maps[k]!=MAP_FAILED&&mprotect(maps[k]+page,page,PROT_NONE)==0);
    }
    float*a=(float*)(maps[0]+page-d*4),*b=(float*)(maps[1]+page-d*4),*dst=(float*)(maps[2]+page-d*4);
    uint16_t*h=(uint16_t*)(maps[3]+page-d*2);float expected[1024];
    double dot=0,abs_sum=0;
    for(int i=0;i<d;i++){a[i]=sample();b[i]=sample();double p=(double)a[i]*b[i];dot+=p;abs_sum+=fabs(p);}
    assert(fabs(anchor_dotf_avx2(a,b,d)-dot)<=2e-6*abs_sum+1e-7);
    if(wide)assert(fabs(anchor_dotf_avx512(a,b,d)-dot)<=2e-6*abs_sum+1e-7);
    float n2=0;
    for(int i=0;i<d;i++){seed=seed*1664525u+1013904223u;h[i]=seed>>16;expected[i]=anchor_h2f_f16c(h[i]);n2+=expected[i]*expected[i];}
    float inv=1/(sqrtf(n2)+1e-9f);for(int i=0;i<d;i++)expected[i]*=inv;
    anchor_row_f16_avx2(h,dst,d);assert(!memcmp(dst,expected,d*4));
    if(!(d&(d-1))){
        memcpy(expected,a,d*4);reference_fwht(expected,d);
        memcpy(dst,a,d*4);anchor_fwht_avx2(dst,d);assert(!memcmp(dst,expected,d*4));
        if(wide){memcpy(dst,a,d*4);anchor_fwht_avx512(dst,d);assert(!memcmp(dst,expected,d*4));}
    }
    for(int k=0;k<4;k++)assert(munmap(maps[k],2*page)==0);
}
#endif
int main(void){
#if defined(__x86_64__) && defined(__GNUC__)
    if(!__builtin_cpu_supports("avx2")||!__builtin_cpu_supports("fma")||!__builtin_cpu_supports("f16c"))return 77;
    int wide=!!(__builtin_cpu_supports("avx512f")&&__builtin_cpu_supports("avx512bw"));
    for(int d=1;d<=1024;d++)dimension(d,wide);
    for(unsigned h=0;h<65536;h++){
        uint16_t b=h,g=(h*173+911)&65535;
        float expected=-173.f*.0023f*anchor_h2f_f16c(g)+anchor_h2f_f16c(b)*.31f;
        uint16_t code[2]={b,g};
        float got=anchor_residual_affine_f16c(-173,.0023f,.31f,(const uint8_t*)code);
        assert(!memcmp(&got,&expected,4));
    }
    printf("float kernels passed; mode=%d wide=%d; all dimensions 1..1024 and guard pages\n",anchor_x86_float_mode,wide);
    return 0;
#else
    return 77;
#endif
}
