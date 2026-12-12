/* Bounded administrative document pages. IDs are seek-paginated, never copied
 * into an N-sized array. Metadata is reconstructed from the existing tag map. */
static uint64_t live_next_document(const AnchorLive*l,uint64_t start,uint64_t end){
    if(start>=end||!roaring_bitmap_contains(l->deleted,(uint32_t)start))return start;
    if(roaring_bitmap_range_cardinality(l->deleted,start,end)==end-start)return end;
    uint64_t lo=start,hi=end-1;
    while(lo<hi){uint64_t mid=lo+(hi-lo)/2;
        if(roaring_bitmap_range_cardinality(l->deleted,start,mid+1)==mid+1-start)lo=mid+1;
        else hi=mid;
    }
    return lo;
}
int anchor_live_documents(AnchorLive*l,uint64_t start,int limit,const char*const*keys,const int*groups,int ngroups,
        uint32_t*ids,uint32_t*offsets,char*dst,int cap,uint64_t info[5]){
    if(!l||limit<1||limit>200||ngroups<0||ngroups>256||cap<0||!ids||!offsets||!info||(cap&&!dst)||(ngroups&&!groups))return -1;
    int nkeys=0;
    for(int g=0;g<ngroups;g++){
        if(groups[g]<0||groups[g]>65536||nkeys>65536-groups[g])return -1;
        for(int j=0;j<groups[g];j++)if(!keys||!keys[nkeys+j])return -1;
        nkeys+=groups[g];
    }
    if(anchor_live_read_lock(l))return -1;
    int count=0,rc=-1,more=0;roaring_bitmap_t*allowed=NULL,*page=NULL;uint32_t sizes[200]={0},position[200];
    uint64_t end=l->base_n+l->count,total=0,next=start<end?start:end,needed=0;
    memset(info,0,5*sizeof(*info));
    if(ngroups){
        allowed=anchor_live_filter(l,keys,groups,ngroups);if(!allowed)goto done;
        anchor_live_exclude_deleted(l,allowed);total=roaring_bitmap_get_cardinality(allowed);
        roaring_uint32_iterator_t it;roaring_init_iterator(allowed,&it);
        if(start<end&&start<=UINT32_MAX)roaring_move_uint32_iterator_equalorlarger(&it,(uint32_t)start);
        else it.has_value=false;
        while(it.has_value&&it.current_value<end&&count<limit){ids[count++]=it.current_value;roaring_advance_uint32_iterator(&it);}
        more=it.has_value&&it.current_value<end;next=more?(uint64_t)ids[count-1]+1:end;
    }else{
        total=end-roaring_bitmap_get_cardinality(l->deleted);
        next=live_next_document(l,next,end);
        while(next<end&&count<limit){ids[count++]=(uint32_t)next;next=live_next_document(l,next+1,end);}
        more=next<end;
    }
    info[0]=count;info[1]=next;info[2]=more;info[3]=total;
    page=roaring_bitmap_of_ptr(count,ids);if(!page)goto done;
    for(int b=0;b<TAG_BUCKETS;b++)for(Tag*t=l->tags[b];t;t=t->next){
        if(!roaring_bitmap_intersect(t->ids,page))continue;
        size_t length=strlen(t->key)+1;
        for(int i=0;i<count;i++)if(roaring_bitmap_contains(t->ids,ids[i])){
            if(length>UINT32_MAX-sizes[i])goto done;
            sizes[i]+=(uint32_t)length;
        }
    }
    if(base_tags_page(l,ids,count,sizes,NULL,NULL))goto done;
    for(int i=0;i<count;i++){offsets[i]=position[i]=(uint32_t)needed;needed+=sizes[i];if(needed>INT_MAX)goto done;}
    offsets[count]=(uint32_t)needed;info[4]=needed;
    if(needed>(uint64_t)cap){rc=-2;goto done;}
    for(int b=0;b<TAG_BUCKETS;b++)for(Tag*t=l->tags[b];t;t=t->next){
        if(!roaring_bitmap_intersect(t->ids,page))continue;
        size_t length=strlen(t->key)+1;
        for(int i=0;i<count;i++)if(roaring_bitmap_contains(t->ids,ids[i])){memcpy(dst+position[i],t->key,length);position[i]+=(uint32_t)length;}
    }
    if(base_tags_page(l,ids,count,NULL,position,dst))goto done;
    rc=count;
done:
    if(page)roaring_bitmap_free(page);
    if(allowed)roaring_bitmap_free(allowed);
    anchor_live_read_unlock(l);return rc;
}
