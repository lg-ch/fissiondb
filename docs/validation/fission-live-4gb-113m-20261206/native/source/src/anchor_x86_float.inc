/* Floating-point specializations selected at load time. Integer routing and
 * persisted layouts are independent. Reductions may differ by roundoff. */
#if defined(__x86_64__) && defined(__GNUC__)
#include <math.h>
static int anchor_x86_float_mode;
static int anchor_x86_dotf_mode,anchor_x86_fwht_mode;
static int anchor_x86_row_f16_enabled,anchor_x86_affine_enabled;
__attribute__((constructor)) static void anchor_x86_float_init(void){
    __builtin_cpu_init();
    const char* off=getenv("FISSIONDB_DISABLE_X86_FLOAT");
    const char* narrow=getenv("FISSIONDB_DISABLE_AVX512");
    const char* wide=getenv("FISSIONDB_ENABLE_AVX512_FLOAT");
    if(off&&*off&&strcmp(off,"0"))return;
    if(!__builtin_cpu_supports("avx2")||!__builtin_cpu_supports("fma")||
       !__builtin_cpu_supports("f16c"))return;
    anchor_x86_float_mode=1;
    /* Integer and floating-point width need not have the same optimum. Keep
     * AVX2/FMA as the float default; the wider implementation is opt-in. */
    if(wide&&*wide&&strcmp(wide,"0")&&(!narrow||!*narrow||!strcmp(narrow,"0"))&&
       __builtin_cpu_supports("avx512f")&&__builtin_cpu_supports("avx512bw"))
        anchor_x86_float_mode=2;
    unsigned mask=15;
#ifdef FISSIONDB_FLOAT_DIAGNOSTICS
    /* Isolated benchmark builds can separate the four optimizations. */
    const char* parts=getenv("FISSIONDB_X86_FLOAT_MASK");
    const char* width=getenv("FISSIONDB_X86_FLOAT_WIDTH");
    if(parts)mask=(unsigned)strtoul(parts,NULL,0)&15;
    if(width&&!strcmp(width,"256"))anchor_x86_float_mode=1;
    if(width&&!strcmp(width,"512")&&__builtin_cpu_supports("avx512f")&&
       __builtin_cpu_supports("avx512bw"))anchor_x86_float_mode=2;
#endif
    anchor_x86_dotf_mode=(mask&1)?anchor_x86_float_mode:0;
    anchor_x86_fwht_mode=(mask&2)?anchor_x86_float_mode:0;
    anchor_x86_row_f16_enabled=!!(mask&4);
    anchor_x86_affine_enabled=!!(mask&8);
}

__attribute__((target("avx2,fma")))
static float anchor_dotf_avx2(const float*a,const float*b,int d){
    __m256 s0=_mm256_setzero_ps(),s1=s0;int i=0;
    for(;i+16<=d;i+=16){
        s0=_mm256_fmadd_ps(_mm256_loadu_ps(a+i),_mm256_loadu_ps(b+i),s0);
        s1=_mm256_fmadd_ps(_mm256_loadu_ps(a+i+8),_mm256_loadu_ps(b+i+8),s1);
    }
    float lane[8];_mm256_storeu_ps(lane,_mm256_add_ps(s0,s1));
    float s=0;for(int j=0;j<8;j++)s+=lane[j];
    for(;i<d;i++)s+=a[i]*b[i];
    return s;
}
__attribute__((target("avx512f,fma")))
static float anchor_dotf_avx512(const float*a,const float*b,int d){
    __m512 s0=_mm512_setzero_ps(),s1=s0;int i=0;
    for(;i+32<=d;i+=32){
        s0=_mm512_fmadd_ps(_mm512_loadu_ps(a+i),_mm512_loadu_ps(b+i),s0);
        s1=_mm512_fmadd_ps(_mm512_loadu_ps(a+i+16),_mm512_loadu_ps(b+i+16),s1);
    }
    float s=_mm512_reduce_add_ps(_mm512_add_ps(s0,s1));
    for(;i<d;i++)s+=a[i]*b[i];
    return s;
}

/* Convert eight half values, retaining the existing x86 saturation policy
 * for both infinities and NaNs (including the sign bit). */
__attribute__((target("avx2,f16c")))
static inline __m256 anchor_half8_avx2(const uint16_t*src){
    __m128i h=_mm_loadu_si128((const __m128i*)src);
    __m128i sign=_mm_and_si128(h,_mm_set1_epi16((short)0x8000));
    __m128i mag=_mm_min_epu16(_mm_and_si128(h,_mm_set1_epi16(0x7fff)),_mm_set1_epi16(0x7bff));
    return _mm256_cvtph_ps(_mm_or_si128(sign,mag));
}
__attribute__((target("avx2,f16c")))
static void anchor_row_f16_avx2(const uint16_t*src,float*dst,int d){
    int i=0;for(;i+8<=d;i+=8)_mm256_storeu_ps(dst+i,anchor_half8_avx2(src+i));
    for(;i<d;i++)dst[i]=anchor_h2f_f16c(src[i]);
    /* Retain scalar accumulation order; changing the normalization can also
     * change ingestion assignments. This target deliberately excludes FMA. */
    float n2=0;for(i=0;i<d;i++)n2+=dst[i]*dst[i];
    float inv=1.0f/(sqrtf(n2)+1e-9f);__m256 scale=_mm256_set1_ps(inv);
    for(i=0;i+8<=d;i+=8)_mm256_storeu_ps(dst+i,_mm256_mul_ps(_mm256_loadu_ps(dst+i),scale));
    for(;i<d;i++)dst[i]*=inv;
}

/* One conversion handles beta and gain together. Keep the original operation
 * order and rounding: no FMA in the candidate affine reconstruction. */
__attribute__((target("f16c")))
static float anchor_residual_affine_f16c(int dot,float qs,float qa,const uint8_t*code){
    uint32_t packed;memcpy(&packed,code,4);
    if(__builtin_expect((packed&0x7c00)==0x7c00||(packed&0x7c000000)==0x7c000000,0)){
        uint16_t beta=packed,gain=packed>>16;
        if((beta&0x7c00)==0x7c00)beta=(beta&0x8000)|0x7bff;
        if((gain&0x7c00)==0x7c00)gain=(gain&0x8000)|0x7bff;
        packed=(uint32_t)beta|((uint32_t)gain<<16);
    }
    __m128 bg=_mm_cvtph_ps(_mm_cvtsi32_si128((int)packed));
    float b=_mm_cvtss_f32(bg),g=_mm_cvtss_f32(_mm_shuffle_ps(bg,bg,_MM_SHUFFLE(1,1,1,1)));
    return dot*qs*g+b*qa;
}

/* The butterflies retain the scalar operation order per element. Unaligned
 * loads and bounded tails support every padded dimension, including < 8. */
__attribute__((target("avx2")))
static void anchor_fwht_avx2(float*x,int d){
    int first=1;
    if(d>=8){
        for(int i=0;i<d;i+=8){
            __m256 v=_mm256_loadu_ps(x+i),p;
            p=_mm256_permute_ps(v,_MM_SHUFFLE(2,3,0,1));
            v=_mm256_blend_ps(_mm256_add_ps(v,p),_mm256_sub_ps(p,v),0xaa);
            p=_mm256_permute_ps(v,_MM_SHUFFLE(1,0,3,2));
            v=_mm256_blend_ps(_mm256_add_ps(v,p),_mm256_sub_ps(p,v),0xcc);
            p=_mm256_permute2f128_ps(v,v,1);
            v=_mm256_blend_ps(_mm256_add_ps(v,p),_mm256_sub_ps(p,v),0xf0);
            _mm256_storeu_ps(x+i,v);
        }
        first=8;
    }
    for(int h=first;h<d;h<<=1)for(int i=0;i<d;i+=h<<1){
        int j=i;for(;j+8<=i+h;j+=8){
            __m256 a=_mm256_loadu_ps(x+j),b=_mm256_loadu_ps(x+j+h);
            _mm256_storeu_ps(x+j,_mm256_add_ps(a,b));
            _mm256_storeu_ps(x+j+h,_mm256_sub_ps(a,b));
        }
        for(;j<i+h;j++){float a=x[j],b=x[j+h];x[j]=a+b;x[j+h]=a-b;}
    }
    float s=1.0f/sqrtf((float)d);__m256 scale=_mm256_set1_ps(s);int i=0;
    for(;i+8<=d;i+=8)_mm256_storeu_ps(x+i,_mm256_mul_ps(_mm256_loadu_ps(x+i),scale));
    for(;i<d;i++)x[i]*=s;
}
__attribute__((target("avx512f")))
static void anchor_fwht_avx512(float*x,int d){
    int first=1;
    if(d>=16){
        for(int i=0;i<d;i+=16){
            __m512 v=_mm512_loadu_ps(x+i),p;
            p=_mm512_shuffle_ps(v,v,_MM_SHUFFLE(2,3,0,1));
            v=_mm512_mask_blend_ps(0xaaaa,_mm512_add_ps(v,p),_mm512_sub_ps(p,v));
            p=_mm512_shuffle_ps(v,v,_MM_SHUFFLE(1,0,3,2));
            v=_mm512_mask_blend_ps(0xcccc,_mm512_add_ps(v,p),_mm512_sub_ps(p,v));
            p=_mm512_shuffle_f32x4(v,v,_MM_SHUFFLE(2,3,0,1));
            v=_mm512_mask_blend_ps(0xf0f0,_mm512_add_ps(v,p),_mm512_sub_ps(p,v));
            p=_mm512_shuffle_f32x4(v,v,_MM_SHUFFLE(1,0,3,2));
            v=_mm512_mask_blend_ps(0xff00,_mm512_add_ps(v,p),_mm512_sub_ps(p,v));
            _mm512_storeu_ps(x+i,v);
        }
        first=16;
    }
    for(int h=first;h<d;h<<=1)for(int i=0;i<d;i+=h<<1){
        int j=i;for(;j+16<=i+h;j+=16){
            __m512 a=_mm512_loadu_ps(x+j),b=_mm512_loadu_ps(x+j+h);
            _mm512_storeu_ps(x+j,_mm512_add_ps(a,b));
            _mm512_storeu_ps(x+j+h,_mm512_sub_ps(a,b));
        }
        for(;j<i+h;j++){float a=x[j],b=x[j+h];x[j]=a+b;x[j+h]=a-b;}
    }
    float s=1.0f/sqrtf((float)d);__m512 scale=_mm512_set1_ps(s);int i=0;
    for(;i+16<=d;i+=16)_mm512_storeu_ps(x+i,_mm512_mul_ps(_mm512_loadu_ps(x+i),scale));
    for(;i<d;i++)x[i]*=s;
}
#endif
