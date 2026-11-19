/* Lossless packed category predicates. The disk codec is unchanged. Common
 * widths decode a whole byte-aligned group from one word, with fixed shifts;
 * local dictionaries translate the predicate once, rather than every record.
 * All decoded values are validated, even slots masked out by another field. */
static int scc_member(uint32_t v,const uint32_t*selected,uint32_t n){
    if(n==1)return v==selected[0];if(n==2)return v==selected[0]||v==selected[1];
    return bsearch(&v,selected,n,4,scc_u32_cmp)!=NULL;
}
static uint64_t scc_expand_bits(uint8_t v){
    uint64_t z=v;z=(z|(z<<28))&UINT64_C(0x0000000f0000000f);
    z=(z|(z<<14))&UINT64_C(0x0003000300030003);
    return(z|(z<<7))&UINT64_C(0x0101010101010101);
}
static int scc_apply_mask(ScCatPlan*p,const ScCategory*c,uint32_t k,const uint8_t*data,uint8_t*mask,uint32_t field){
    const ScCatCell*d=c->cells+k;const uint32_t*selected=p->sorted+p->starts[field];
    uint32_t n=p->counts[field],limit=d->palette?d->palette-1:(uint32_t)c->h.C;
    const uint8_t*packed=data+(size_t)d->palette*4;
    for(uint32_t v=0;v<d->palette;v++){
        uint32_t value=pg_u32(data+(size_t)v*4);
        if(value>c->h.C||(v&&value<=pg_u32(data+(size_t)(v-1)*4)))return -1;
    }
    if(p->scalar){
        for(uint32_t j=0;j<d->count;j++){
            uint32_t v;if(scc_decode(c,k,data,j,&v))return -1;
            int match=n==1?v==selected[0]:bsearch(&v,selected,n,4,scc_u32_cmp)!=NULL;
            if(!match)mask[j]=0;
        }
        return 0;
    }
    /* A bounded reusable lookup is for ordinal palettes or modest global
     * alphabets with larger IN predicates. It never scales with document N. */
    int table=d->palette||(n>2&&c->h.C<=65535);
    if(table){
        size_t size=(size_t)limit+1;
        if(size>p->lookup_capacity){void*q=realloc(p->lookup,size);if(!q)return -1;p->lookup=q;p->lookup_capacity=size;}
        if(d->palette){for(uint32_t v=0;v<d->palette;v++)p->lookup[v]=scc_member(pg_u32(data+(size_t)v*4),selected,n);}
        else {memset(p->lookup,0,size);for(uint32_t v=0;v<n;v++)p->lookup[selected[v]]=1;}
    }
    uint32_t a=n?selected[0]:UINT32_MAX,b=n>1?selected[1]:UINT32_MAX;
    if(!d->bits){
        if(!(table?p->lookup[0]:scc_member(0,selected,n)))memset(mask,0,d->count);
        return 0;
    }
    /* Full one-bit alphabet: spreading each packed byte yields eight byte
     * masks, with no branch or dictionary dereference per document. */
    if(d->bits==1&&limit==1){
        unsigned zero=table?p->lookup[0]:scc_member(0,selected,n),one=table?p->lookup[1]:scc_member(1,selected,n);
        if(zero&&one)return 0;if(!zero&&!one){memset(mask,0,d->count);return 0;}
        uint64_t invert=zero?UINT64_C(0x0101010101010101):0;uint32_t j=0;
        for(;j+8<=d->count;j+=8){uint64_t old;memcpy(&old,mask+j,8);old&=scc_expand_bits(packed[j/8])^invert;memcpy(mask+j,&old,8);}
        for(;j<d->count;j++)mask[j]&=(uint8_t)(((packed[j/8]>>(j&7))&1)^zero);
        return 0;
    }
    uint32_t j=0;
    /* 2/7/14-bit fields cover small alphabets, 100 categories and 10k
     * categories. Fixed-width groups keep their shifts compile-time constants.
     * Eight zero padding bytes in the validated file permit the word loads. */
#define SCC_GROUP(BITS,GROUP,MATCH) do { \
        for(;j+(GROUP)<=d->count;j+=(GROUP)){ \
            uint64_t word;memcpy(&word,packed+(uint64_t)j*(BITS)/8,8); \
            for(unsigned lane=0;lane<(GROUP);lane++){ \
                uint32_t v=(uint32_t)(word>>((BITS)*lane))&((1u<<(BITS))-1); \
                if(v>limit)return -1;mask[j+lane]&=(uint8_t)(MATCH); \
            } \
        } \
    } while(0)
#define SCC_WIDTHS(MATCH) do { \
        switch(d->bits){case 2:SCC_GROUP(2,8,MATCH);break;case 7:SCC_GROUP(7,8,MATCH);break;case 14:SCC_GROUP(14,4,MATCH);break;default:break;} \
        for(;j<d->count;j++){uint32_t v=scc_unpack(packed,j,d->bits);if(v>limit)return -1;mask[j]&=(uint8_t)(MATCH);} \
    } while(0)
    if(table){SCC_WIDTHS(p->lookup[v]);}
    else if(n==1){SCC_WIDTHS(v==a);}
    else if(n==2){SCC_WIDTHS(v==a||v==b);}
    else {SCC_WIDTHS(scc_member(v,selected,n));}
#undef SCC_WIDTHS
#undef SCC_GROUP
    return 0;
}
