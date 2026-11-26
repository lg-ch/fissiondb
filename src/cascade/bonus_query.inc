#ifndef FISSION_RESIDUAL_BONUS_QUERY_INCLUDED
#define FISSION_RESIDUAL_BONUS_QUERY_INCLUDED
#include "bonus.inc"
/* Experimental query variant copied from rc_query so the baseline stays intact.
 * Only first-stage retention changes: an independent primary heap defines IO,
 * while a larger reservoir can supply additional already-covered assignments.
 * IO and full-score/rerank routines deliberately remain the same as baseline.
 * Keep this copy synchronized if baseline query semantics change.
 */
int rc_query_bonus(void*ptr,const float*q,uint32_t probes,uint32_t pool,uint32_t reservoir,uint32_t rr,uint32_t*out,float*values,RcStats*st){
    RcIndex*x=ptr;uint64_t requested=(uint64_t)pool+reservoir;
    if(!x||!x->ring_ok||!q||!out||!values||!st||!probes||!pool||rr<10||rr>1000000||
       pool<2*rr||reservoir<pool||requested>1000000)return -1;
    uint32_t capacity=(uint32_t)requested;uint64_t bonus_scratch=0;
    memset(st,0,sizeof(*st));double begin=now_ms();if(probes>x->m.K)probes=x->m.K;
    PgCandidate*routes=malloc((size_t)probes*sizeof(*routes));RcWeights*weights=malloc((size_t)probes*sizeof(*weights));
    RcCandidate*primary=malloc((size_t)pool*sizeof(*primary));
    RcCandidate*backup=malloc((size_t)reservoir*sizeof(*backup));
    RcCandidate*hits=malloc((size_t)capacity*sizeof(*hits));RcSecondary*tails=malloc((size_t)capacity*sizeof(*tails));RcNeed*needs=malloc((size_t)capacity*2*sizeof(*needs));
    PgCandidate*full=malloc((size_t)rr*2*sizeof(*full));uint32_t*selected=malloc((size_t)rr*4);
    RcBatch batch[2]={{0}};int result=-2;uint32_t rn=0,hn=0,pn=0,bn=0,nn=0,fn=0;float qn[1024]={0},qr[1024],norm=0,mx=0;int8_t q8[1024];
    if(!routes||!weights||!primary||!backup||!hits||!tails||!needs||!full||!selected)goto done;
    for(uint32_t d=0;d<x->m.input;d++)norm+=q[d]*q[d];if(!isfinite(norm)||norm<=0)goto done;
    for(uint32_t d=0;d<1024;d++){qn[d]=d<x->m.input?q[d]/sqrtf(norm):0;mx=fmaxf(mx,fabsf(qn[d]));}
    for(uint32_t d=0;d<1024;d++)q8[d]=lrintf(qn[d]*127/fmaxf(mx,1e-30f));rot_seeded(qn,qr,x->signs,1024);
    for(uint32_t k=0;k<x->m.K;k++)if(x->cells[k].count)
        pg_offer(routes,&rn,probes,(PgCandidate){k,0,doti8(q8,x->anchors+(size_t)k*x->m.input,x->m.input)*x->scales[k]});
    qsort(routes,rn,sizeof(*routes),rc_route_cmp);st->route_ms=now_ms()-begin;
    double t=now_ms();for(uint32_t r=0;r<rn;r++)rc_weights(x,routes[r].id,qn,qr,weights+r);st->score_ms+=now_ms()-t;
    uint32_t next=0;int current=0;rc_prepare(x,routes,rn,&next,batch,0);
    t=now_ms();if(rc_submit(x,batch,x->prefix)||rc_wait(x,batch,0))goto done;st->read_ms+=now_ms()-t;
    while(batch[current].count){
        int other=1-current;rc_prepare(x,routes,rn,&next,batch+other,other);t=now_ms();
        if(batch[other].count&&rc_submit(x,batch+other,x->prefix))goto done;st->read_ms+=now_ms()-t;t=now_ms();
        RcBatch*b=batch+current;
        for(uint32_t i=0;i<b->count;i++){
            uint32_t r=b->route[i],k=routes[r].id;RcCell*c=x->cells+k;RcWeights*w=weights+r;const RcPrefix*p=(const RcPrefix*)b->data[i];
            if(XXH64(p,(size_t)c->count*sizeof(RcPrefix),k)!=c->checksum){result=-3;goto done;}
            for(uint32_t j=0;j<c->count;j++){
                /* Same 512-coordinate quantizer; prefix estimates the full dot.
                 * Scaling by 512/RC_BITS assumes exchangeable rotated coordinates only. */
                int dot=2*score_tq1(p[j].code,w->weights,64,RC_BITS)-w->prefix_sum;
                float score=x->prefix_scale*dot*w->scale*h2f(p[j].gain)+h2f(p[j].beta)*w->qa;
                if(!isfinite(score)){result=-4;goto done;}
                /* Both independent heaps must reject before skipping a record.
                 * The primary heap receives precisely the same score/order as
                 * rc_query, including equal scores at its boundary. */
                if(x->early_reject&&pn==pool&&score<=primary[0].score&&
                   bn==reservoir&&score<=backup[0].score)continue;
                RcCandidate v={.p=p[j],.position=j,.route=r,.score=score};
                rc_offer(primary,&pn,pool,v);rc_offer(backup,&bn,reservoir,v);
            }
            st->stage1_reads++;st->stage1_bytes+=b->length[i];st->stage1_scored+=c->count;
        }
        st->score_ms+=now_ms()-t;t=now_ms();if(batch[other].count&&rc_wait(x,batch+other,0))goto done;st->read_ms+=now_ms()-t;current=other;
    }
    /* Bonus assignments must be wholly covered by the primary page union.
     * This operation also restores route/record visitation order. */
    t=now_ms();bonus_scratch=rc_bonus_scratch_bytes(pn,bn);
    int expanded=rc_add_page_bonus(x,routes,rn,primary,pn,backup,bn,hits,capacity);
    if(expanded<0){result=expanded;goto done;}hn=(uint32_t)expanded;
    st->score_ms+=now_ms()-t;
    /* Each shortlisted assignment requests one or two suffix pages; pages are sorted
     * and deduplicated across candidates before any physical read is issued. */
    t=now_ms();for(uint32_t i=0;i<hn;i++){
        uint64_t at=x->cells[routes[hits[i].route].id].suffix+(uint64_t)hits[i].position*sizeof(RcSecondary);
        needs[nn++]=(RcNeed){at/4096,i,0};
        if(at%4096+sizeof(RcSecondary)>4096)needs[nn++]=(RcNeed){at/4096+1,i,1};
    }
    qsort(needs,nn,sizeof(*needs),rc_need_cmp);st->score_ms+=now_ms()-t;
    if(x->suffix_io_mode){
        result=rc_fetch_suffix_optimized(x,routes,hits,tails,needs,nn,st,x->max_run_pages,x->gap_pages,x->suffix_io_mode==2);
        if(result)goto done;
    } else {
    for(uint32_t first=0;first<nn;){
        RcBatch*b=batch;memset(b,0,sizeof(*b));uint32_t starts[RC_WIDTH],ends[RC_WIDTH];
        while(first<nn&&b->count<RC_WIDTH){uint32_t i=b->count++;starts[i]=first;uint64_t page=needs[first].page;
            do{first++;}while(first<nn&&needs[first].page==page);ends[i]=first;b->offset[i]=page*4096;b->length[i]=4096;b->data[i]=x->io[0]+i*4096;}
        t=now_ms();if(rc_submit(x,b,x->suffix)||rc_wait(x,b,0))goto done;st->read_ms+=now_ms()-t;t=now_ms();
        for(uint32_t i=0;i<b->count;i++){
            uint64_t page=b->offset[i]/4096;if(XXH64(b->data[i],4096,page)!=x->checksums[page]){result=-5;goto done;}
            for(uint32_t j=starts[i];j<ends[i];j++){
                RcNeed*n=needs+j;RcCandidate*c=hits+n->candidate;uint64_t at=x->cells[routes[c->route].id].suffix+(uint64_t)c->position*sizeof(RcSecondary);
                uint32_t offset=at%4096,len=sizeof(*tails);if(offset+len>4096)len=4096-offset;
                if(n->part)memcpy((uint8_t*)(tails+n->candidate)+len,b->data[i],sizeof(*tails)-len);
                else memcpy(tails+n->candidate,b->data[i]+offset,len);
            }
        }
        st->stage2_reads+=b->count;st->stage2_bytes+=(uint64_t)b->count*4096;st->score_ms+=now_ms()-t;
    }
    }
    /* Restore original assignment visitation order for score ties, matching the
     * production cell/record scan before its 2*rerank heap is formed. */
    t=now_ms();
    for(uint32_t i=0;i<hn;i++){
        RcCandidate*c=hits+i;RcWeights*w=weights+c->route;uint8_t code[64];memcpy(code,c->p.code,RC_PREFIX_CODE);memcpy(code+RC_PREFIX_CODE,tails[i].code,RC_SUFFIX_CODE);
        int dot=2*score_tq1(code,w->weights,64,512)-w->sum;
        float score=dot*w->scale*h2f(c->p.gain)+h2f(c->p.beta)*w->qa;
        pg_offer(full,&fn,rr*2,(PgCandidate){tails[i].id,tails[i].offset,score});
    }
    st->stage2_scored=hn;qsort(full,fn,sizeof(*full),rc_route_cmp);uint32_t used=0;
    for(uint32_t i=0;i<fn&&used<rr;i++){int dup=0;for(uint32_t j=0;j<used;j++)if(full[selected[j]].id==full[i].id){dup=1;break;}if(!dup)selected[used++]=i;}
    st->score_ms+=now_ms()-t;t=now_ms();Hit final[10];uint32_t finaln=0;
    for(uint32_t first=0;first<used;first+=RC_WIDTH){RcBatch*b=batch;memset(b,0,sizeof(*b));b->count=used-first;if(b->count>RC_WIDTH)b->count=RC_WIDTH;
        for(uint32_t j=0;j<b->count;j++){uint64_t at=full[selected[first+j]].offset+80;b->offset[j]=at&~UINT64_C(4095);b->length[j]=rc_align(at-b->offset[j]+4096);b->data[j]=x->io[0]+j*8192;}
        if(rc_submit(x,b,x->log)||rc_wait(x,b,1))goto done;
        for(uint32_t j=0;j<b->count;j++){PgCandidate*c=full+selected[first+j];uint64_t at=c->offset+80;const float*v=(const float*)(b->data[j]+at-b->offset[j]);
            /* Match production fission's exact scalar accumulation expression. */
            float score=0;for(uint32_t d=0;d<1024;d++)score+=qn[d]*v[d];Hit h={score,c->id};
            if(finaln<10)heap_push(final,&finaln,h,0);else if(better(h,final[0])){heap_pop(final,&finaln,0);heap_push(final,&finaln,h,0);}st->rerank_bytes+=b->length[j];}
        st->rerank_reads+=b->count;
    }
    qsort(final,finaln,sizeof(Hit),compare);for(uint32_t i=0;i<finaln;i++){out[i]=final[i].id;values[i]=final[i].score;}result=finaln;st->rerank_ms=now_ms()-t;
done:
    if(batch[0].pending||batch[1].pending)rc_abort(x);
    st->total_ms=now_ms()-begin;st->owned_bytes=x->owned+(uint64_t)probes*(sizeof(*routes)+sizeof(*weights))+
        (uint64_t)pool*sizeof(*primary)+(uint64_t)reservoir*sizeof(*backup)+
        (uint64_t)capacity*(sizeof(*hits)+sizeof(*tails)+2*sizeof(*needs))+
        (uint64_t)rr*(2*sizeof(*full)+4)+bonus_scratch;
    free(routes);free(weights);free(primary);free(backup);free(hits);free(tails);free(needs);free(full);free(selected);return result;
}
#endif
