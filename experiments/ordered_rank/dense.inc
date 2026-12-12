/* Exact in-place intersection for the opt-in BSI serving path. Keep low-card
 * BITSET results to avoid ARRAY conversion followed by frozen-mask expansion.
 * Shared left containers are cloned before writes; right inputs stay const. */
static void ordered_rank_dense_compact(roaring_array_t *array) {
    int32_t count=0;
    for(int32_t i=0;i<array->size;i++)if(array->containers[i]){
        array->keys[count]=array->keys[i];array->containers[count]=array->containers[i];
        array->typecodes[count]=array->typecodes[i];count++;
    }
    array->size=count;
}
static roaring_bitmap_t *ordered_rank_dense_and(roaring_bitmap_t *left,const roaring_bitmap_t *right) {
    roaring_array_t *a=&left->high_low_container;const roaring_array_t *b=&right->high_low_container;
    int32_t j=0;
    for(int32_t i=0;i<a->size;i++){
        while(j<b->size&&b->keys[j]<a->keys[i])j++;
        if(j==b->size||b->keys[j]!=a->keys[i]){
            container_free(a->containers[i],a->typecodes[i]);a->containers[i]=NULL;continue;
        }
        uint8_t ta=a->typecodes[i],tb=b->typecodes[j],type=0;
        const void *ca=container_unwrap_shared(a->containers[i],&ta),*cb=container_unwrap_shared(b->containers[j],&tb);
        void *output=NULL;int32_t card=0;
        if(ta==BITSET_CONTAINER_TYPE_CODE&&tb==BITSET_CONTAINER_TYPE_CODE){
            if(a->typecodes[i]==SHARED_CONTAINER_TYPE_CODE){
                output=container_clone(ca,ta);if(!output)goto fail;
                container_free(a->containers[i],a->typecodes[i]);
                a->containers[i]=output;a->typecodes[i]=ta;
            }
            bitset_container_t *out=a->containers[i];
            card=bitset_container_and(out,(const bitset_container_t*)cb,out);
            out->cardinality=card;
        }else{
            output=container_and(ca,ta,cb,tb,&type);if(!output)goto fail;
            card=container_get_cardinality(output,type);
            container_free(a->containers[i],a->typecodes[i]);
            a->containers[i]=output;a->typecodes[i]=type;
        }
        if(!card){container_free(a->containers[i],a->typecodes[i]);a->containers[i]=NULL;}
    }
    ordered_rank_dense_compact(a);return left;
fail:
    /* NULL slots are compacted even on failure, so the caller can destroy the
     * partially changed bitmap without leaked pointers or duplicate frees. */
    ordered_rank_dense_compact(a);return NULL;
}
