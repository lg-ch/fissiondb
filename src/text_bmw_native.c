/* Exact Block-Max WAND evaluator for the existing format-3/4 SQLite projection.
 * Load as an SQLite extension. The function uses its caller's connection and
 * read transaction; it never opens another database or changes persistent data.
 * Compile without fast math and with -ffp-contract=off. FMA is explicit.
 */
#include <sqlite3ext.h>
SQLITE_EXTENSION_INIT1
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <stdio.h>
#include <math.h>
#include <limits.h>
#include <time.h>

#define BMW_MAGIC UINT32_C(0x314e4d42)
#define BMW_GLOBAL_MAGIC UINT32_C(0x324e4d42)
#define BMW_OUTPUT UINT32_C(0x314f4d42)
#define BMW_FILTER_OUTPUT UINT32_C(0x324f4d42)
#define BMW_END UINT64_C(4294967296)
#define BMW_TERMS 64
#define BMW_RESULTS 10000
#define BMW_PARAMS 4096
#define BMW_BLOCK 1024
#define BMW_INPUT (2u*1024u*1024u)
#define BMW_FILTER 128
#define BMW_CACHE 1024
#define BMW_HASH 2048
/* Additional eligibility storage per active query, not the SQLite page cache.
 * Tests may lower this ceiling to exercise exact overflow fallback cheaply. */
#ifndef BMW_ELIGIBLE_BYTES
#define BMW_ELIGIBLE_BYTES (32u*1024u*1024u)
#endif
#if BMW_ELIGIBLE_BYTES < 4 || BMW_ELIGIBLE_BYTES > (32u*1024u*1024u)
#error BMW_ELIGIBLE_BYTES must be between 4 and 33554432
#endif
enum { DECODED, POSTING_BYTES, HEADERS, SCORED, PRUNED, SEEKS, TERMINATIONS, FILTER_BLOCKS,
       FILTER_PREPARE_ROWS, FILTER_PREPARE_BYTES, FILTER_MODE, FILTER_PREPARE_US, FILTER_CHECKS };
typedef struct { const unsigned char *p,*end; } Reader;
typedef struct { const unsigned char *data; uint32_t size,type; } Param;
typedef struct { double score; uint32_t doc; } Hit;
typedef struct {
    const char *term; int term_bytes;
    uint64_t doc,first,last,max_tf,min_tf,min_dl,max_dl,df,score_df;
    sqlite3_int64 block_id;
    int count,pos,loaded;
    double idf,upper,block_upper;
    unsigned char *tail; size_t tail_bytes;
    uint32_t docs[BMW_BLOCK]; uint64_t tfs[BMW_BLOCK],lengths[BMW_BLOCK];
} Cursor;
typedef struct { uint32_t doc; int allowed,prev,next; } CacheEntry;
typedef struct {
    sqlite3 *db; const char *error;
    uint64_t documents,stats[13]; double avgdl;
    int top_k,phrase_count,cursor_count,all,format,block_size,denominator_fma,accumulator_fma;
    int phrases[BMW_TERMS]; Cursor *cursors;
    Hit *heap; int heap_count;
    sqlite3_stmt *term_stmt,*header_stmt,*tail_stmt,*payload_stmt,*filter_stmt;
    Param *params; int param_count;
    CacheEntry cache[BMW_CACHE]; uint16_t hash[BMW_HASH];
    int cache_count,cache_head,cache_tail;
    sqlite3_stmt *eligible_stmts[32]; int eligible_groups;
    unsigned char *eligible; size_t eligible_bytes,eligible_count;
    uint64_t eligible_max;
} Query;

static int take(Reader*r,size_t n,const unsigned char**p){
    if(n>(size_t)(r->end-r->p))return -1;*p=r->p;r->p+=n;return 0;
}
static uint32_t get32(const unsigned char*p){return (uint32_t)p[0]|(uint32_t)p[1]<<8|(uint32_t)p[2]<<16|(uint32_t)p[3]<<24;}
static uint64_t get64(const unsigned char*p){return (uint64_t)get32(p)|(uint64_t)get32(p+4)<<32;}
static void put32(unsigned char*p,uint32_t v){for(int i=0;i<4;i++)p[i]=(unsigned char)(v>>(i*8));}
static void put64(unsigned char*p,uint64_t v){for(int i=0;i<8;i++)p[i]=(unsigned char)(v>>(i*8));}
static double getdouble(const unsigned char*p){uint64_t v=get64(p);double d;memcpy(&d,&v,8);return d;}
static int fail(Query*q,const char*message){if(!q->error)q->error=message;return -1;}
static int is_interrupted(sqlite3*db){
    /* Headers before 3.41 do not expose this extension-API entry. A runtime
     * version check alone would still emit an unresolved direct symbol. */
#if SQLITE_VERSION_NUMBER >= 3041000
    return sqlite3_libversion_number()>=3041000&&sqlite3_is_interrupted(db);
#else
    (void)db;return 0;
#endif
}
static int sqlfail(Query*q){return fail(q,sqlite3_errmsg(q->db));}
static int prepare(Query*q,sqlite3_stmt**s,const char*sql){
    const char *tail=NULL;
    if(sqlite3_prepare_v2(q->db,sql,-1,s,&tail)!=SQLITE_OK)return sqlfail(q);
    while(tail&&(*tail==' '||*tail=='\n'||*tail=='\t'||*tail=='\r'))tail++;
    if(!*s||(tail&&*tail)||!sqlite3_stmt_readonly(*s))return fail(q,"Invalid read-only BMW statement");
    return 0;
}
static int reset(Query*q,sqlite3_stmt*s){
    if(sqlite3_reset(s)!=SQLITE_OK)return sqlfail(q);
    sqlite3_clear_bindings(s);return 0;
}
static int bind_text(Query*q,sqlite3_stmt*s,int i,const char*t,int n){
    return sqlite3_bind_text(s,i,t,n,SQLITE_STATIC)==SQLITE_OK?0:sqlfail(q);
}
static int bind_int(Query*q,sqlite3_stmt*s,int i,sqlite3_int64 v){return sqlite3_bind_int64(s,i,v)==SQLITE_OK?0:sqlfail(q);}
static int integer_column(Query*q,sqlite3_stmt*s,int i,uint64_t*out){
    if(sqlite3_column_type(s,i)!=SQLITE_INTEGER)return fail(q,"Invalid BMW integer column");
    sqlite3_int64 v=sqlite3_column_int64(s,i);if(v<0)return fail(q,"Negative BMW integer column");*out=(uint64_t)v;return 0;
}
static double impact(Query*q,uint64_t tf,uint64_t dl){
    double norm=0.25+(0.75*(double)dl)/q->avgdl;
    double denominator=q->denominator_fma?fma(1.2,norm,(double)tf):(double)tf+1.2*norm;
    return ((double)tf*2.2)/denominator;
}
static double accumulate(Query*q,double idf,double value,double score){return q->accumulator_fma?fma(idf,value,score):score+idf*value;}
static double upper(Query*q,uint64_t max_tf,uint64_t min_tf,uint64_t min_dl,uint64_t max_dl){
    double v=impact(q,max_tf,min_dl);
    if(max_tf!=min_tf||min_dl!=max_dl)for(int i=0;i<16;i++)v=nextafter(v,INFINITY);
    return v;
}
static int extrema(Query*q,uint64_t max_tf,uint64_t min_tf,uint64_t min_dl,uint64_t max_dl){
    return min_tf&&min_dl&&min_tf<=max_tf&&min_dl<=max_dl&&max_tf<=max_dl&&min_tf<=min_dl?0:fail(q,"Invalid BMW extrema");
}
static int varint(Query*q,Reader*r,uint64_t*v){
    uint64_t value=0;int shift=0;
    while(r->p<r->end){unsigned byte=*r->p++;
        if(shift==63&&(byte&127)>1)return fail(q,"BMW varint overflow");
        value|=(uint64_t)(byte&127)<<shift;
        if(!(byte&128)){*v=value;return 0;}
        shift+=7;if(shift>63)return fail(q,"Corrupt BMW varint");
    }
    return fail(q,"Truncated BMW varint");
}
static int unpack(Query*q,Cursor*c,const unsigned char*data,size_t size){
    Reader r={data,data+size};uint64_t doc=0,max_tf=0,min_tf=UINT64_MAX,min_dl=UINT64_MAX,max_dl=0;
    for(int i=0;i<c->count;i++){
        uint64_t delta,tf,dl;if(varint(q,&r,&delta)||varint(q,&r,&tf)||varint(q,&r,&dl))return -1;
        if(delta>=BMW_END||doc>BMW_END-2-delta)return fail(q,"BMW document ID overflow");
        doc+=delta;
        if(doc>=BMW_END-1||(i&&doc<=c->docs[i-1])||!tf||tf>dl||dl>INT64_MAX)return fail(q,"Invalid BMW posting");
        c->docs[i]=(uint32_t)doc;c->tfs[i]=tf;c->lengths[i]=dl;
        if(tf>max_tf)max_tf=tf;if(tf<min_tf)min_tf=tf;if(dl<min_dl)min_dl=dl;if(dl>max_dl)max_dl=dl;
    }
    if(r.p!=r.end||c->docs[0]!=c->first||c->docs[c->count-1]!=c->last||
       max_tf!=c->max_tf||min_tf!=c->min_tf||min_dl!=c->min_dl||max_dl!=c->max_dl)
        return fail(q,"BMW payload/header mismatch");
    c->loaded=1;q->stats[DECODED]++;q->stats[POSTING_BYTES]+=size;return 0;
}
static int load(Query*q,Cursor*c){
    if(c->loaded)return 0;
    if(c->tail)return unpack(q,c,c->tail,c->tail_bytes);
    sqlite3_stmt*s=q->payload_stmt;
    if(reset(q,s)||bind_int(q,s,1,c->block_id)||bind_int(q,s,2,(sqlite3_int64)c->count*30))return -1;
    int rc=sqlite3_step(s);if(rc!=SQLITE_ROW)return rc==SQLITE_DONE?fail(q,"Missing or oversized BMW payload"):sqlfail(q);
    if(sqlite3_column_type(s,0)!=SQLITE_BLOB)return fail(q,"Invalid BMW payload type");
    int size=sqlite3_column_bytes(s,0);const unsigned char*data=sqlite3_column_blob(s,0);
    if(!data||size<c->count*3)return fail(q,"Truncated BMW payload");
    return unpack(q,c,data,(size_t)size);
}
static int seek_in_block(Query*q,Cursor*c,uint64_t target){
    if(load(q,c))return -1;
    int low=c->pos,high=c->count;
    while(low<high){int mid=low+(high-low)/2;if(c->docs[mid]<target)low=mid+1;else high=mid;}
    if(low==c->count)return fail(q,"BMW header does not contain its last document");
    c->pos=low;c->doc=c->docs[low];return 0;
}
static int header(Query*q,Cursor*c,uint64_t target){
    q->stats[HEADERS]++;free(c->tail);c->tail=NULL;c->tail_bytes=0;c->loaded=0;c->pos=0;
    sqlite3_stmt*s=q->header_stmt;
    if(reset(q,s)||bind_text(q,s,1,c->term,c->term_bytes)||bind_int(q,s,2,(sqlite3_int64)target))return -1;
    int rc=sqlite3_step(s),tail=0;
    if(rc==SQLITE_DONE&&q->format>=4){
        s=q->tail_stmt;tail=1;
        if(reset(q,s)||bind_text(q,s,1,c->term,c->term_bytes)||bind_int(q,s,2,(sqlite3_int64)target))return -1;
        rc=sqlite3_step(s);
    }
    if(rc==SQLITE_DONE){c->doc=BMW_END;c->block_upper=0.0;return 0;}
    if(rc!=SQLITE_ROW)return sqlfail(q);
    uint64_t v[8];
    for(int i=0;i<8;i++){if(i==6&&tail){v[i]=0;continue;}if(integer_column(q,s,i,v+i))return -1;}
    c->last=v[0];c->first=v[1];c->max_tf=v[2];c->min_tf=v[3];c->min_dl=v[4];c->max_dl=v[5];c->block_id=(sqlite3_int64)v[6];
    if(c->last>=BMW_END-1||c->first>c->last||c->last<target||!v[7]||v[7]>(uint64_t)q->block_size||(!tail&&!c->block_id)||extrema(q,v[2],v[3],v[4],v[5]))return fail(q,"Invalid BMW block header");
    c->count=(int)v[7];c->doc=c->first;c->block_upper=upper(q,v[2],v[3],v[4],v[5]);
    if(tail){
        if(sqlite3_column_type(s,8)!=SQLITE_BLOB)return fail(q,"Invalid BMW tail payload");
        int n=sqlite3_column_bytes(s,8);const void*p=sqlite3_column_blob(s,8);
        if(!p||n<c->count*3||n>c->count*30)return fail(q,"Invalid BMW tail length");
        c->tail=malloc((size_t)n);if(!c->tail)return fail(q,"BMW allocation failed");
        memcpy(c->tail,p,(size_t)n);c->tail_bytes=(size_t)n;
    }
    return target>c->doc?seek_in_block(q,c,target):0;
}
static int seek(Query*q,Cursor*c,uint64_t target){
    if(c->doc>=target)return 0;
    return target>c->last?header(q,c,target):seek_in_block(q,c,target);
}
static int advance(Query*q,Cursor*c){
    if(load(q,c))return -1;
    if(++c->pos==c->count)return header(q,c,c->last+1);
    c->doc=c->docs[c->pos];return 0;
}
static int better(Hit a,Hit b){return a.score>b.score||(a.score==b.score&&a.doc<b.doc);}
static int worse(Hit a,Hit b){return better(b,a);}
static int competitive(Query*q,double score,uint64_t first){
    return q->heap_count<q->top_k||score>q->heap[0].score||(score==q->heap[0].score&&first<q->heap[0].doc);
}
static void admit(Query*q,Hit hit){
    if(q->heap_count<q->top_k){
        int i=q->heap_count++;q->heap[i]=hit;
        while(i){int parent=(i-1)/2;if(!worse(q->heap[i],q->heap[parent]))break;Hit t=q->heap[i];q->heap[i]=q->heap[parent];q->heap[parent]=t;i=parent;}
    }else if(better(hit,q->heap[0])){
        q->heap[0]=hit;int i=0;
        for(;;){int child=i*2+1;if(child>=q->heap_count)break;if(child+1<q->heap_count&&worse(q->heap[child+1],q->heap[child]))child++;
            if(!worse(q->heap[child],q->heap[i]))break;Hit t=q->heap[i];q->heap[i]=q->heap[child];q->heap[child]=t;i=child;}
    }
}
static double bound(Query*q,uint64_t active,int block){
    double value=0.0;
    for(int i=0;i<q->phrase_count;i++){int k=q->phrases[i];if(k>=0&&(active&(UINT64_C(1)<<k))){Cursor*c=q->cursors+k;value=accumulate(q,c->idf,block?c->block_upper:c->upper,value);}}
    return value;
}
static unsigned cache_hash(uint32_t doc){return (doc*UINT32_C(2654435761))&(BMW_HASH-1);}
static int cache_find(Query*q,uint32_t doc){
    unsigned at=cache_hash(doc);
    while(q->hash[at]){int i=q->hash[at]-1;if(q->cache[i].doc==doc)return i;at=(at+1)&(BMW_HASH-1);}return -1;
}
static void cache_hash_insert(Query*q,int i){unsigned at=cache_hash(q->cache[i].doc);while(q->hash[at])at=(at+1)&(BMW_HASH-1);q->hash[at]=(uint16_t)(i+1);}
static void cache_hash_remove(Query*q,int i){
    unsigned at=cache_hash(q->cache[i].doc);while(q->hash[at]!=(unsigned)i+1)at=(at+1)&(BMW_HASH-1);q->hash[at]=0;
    for(at=(at+1)&(BMW_HASH-1);q->hash[at];at=(at+1)&(BMW_HASH-1)){int move=q->hash[at]-1;q->hash[at]=0;cache_hash_insert(q,move);}
}
static void cache_unlink(Query*q,int i){CacheEntry*e=q->cache+i;if(e->prev>=0)q->cache[e->prev].next=e->next;else q->cache_head=e->next;if(e->next>=0)q->cache[e->next].prev=e->prev;else q->cache_tail=e->prev;}
static void cache_recent(Query*q,int i){CacheEntry*e=q->cache+i;e->prev=-1;e->next=q->cache_head;if(q->cache_head>=0)q->cache[q->cache_head].prev=i;else q->cache_tail=i;q->cache_head=i;}
static void cache_put(Query*q,uint32_t doc,int allowed){
    int i=cache_find(q,doc);
    if(i>=0){q->cache[i].allowed=allowed;cache_unlink(q,i);cache_recent(q,i);return;}
    else if(q->cache_count<BMW_CACHE)i=q->cache_count++;
    else{i=q->cache_tail;cache_unlink(q,i);cache_hash_remove(q,i);}
    q->cache[i].doc=doc;q->cache[i].allowed=allowed;cache_recent(q,i);cache_hash_insert(q,i);
}
static int bind_params_at(Query*q,sqlite3_stmt*s,int offset){
    int count=sqlite3_bind_parameter_count(s)-offset;
    if(count<0||count>q->param_count)return fail(q,"BMW parameter count differs");
    for(int i=0;i<count;i++){
        Param*p=q->params+i;int slot=offset+1+i,rc;
        if(p->type==0)rc=sqlite3_bind_null(s,slot);
        else if(p->type==1){uint64_t bits=get64(p->data);sqlite3_int64 v;memcpy(&v,&bits,8);rc=sqlite3_bind_int64(s,slot,v);}
        else if(p->type==2)rc=sqlite3_bind_double(s,slot,getdouble(p->data));
        else if(p->type==3)rc=sqlite3_bind_text(s,slot,(const char*)p->data,(int)p->size,SQLITE_STATIC);
        else rc=sqlite3_bind_blob(s,slot,p->data,(int)p->size,SQLITE_STATIC);
        if(rc!=SQLITE_OK)return sqlfail(q);
    }return 0;
}
static int bind_params(Query*q,sqlite3_stmt*s){return bind_params_at(q,s,BMW_FILTER);}
static uint64_t timestamp_us(void){
    struct timespec t;
    if(timespec_get(&t,TIME_UTC)!=TIME_UTC)return 0;
    return (uint64_t)t.tv_sec*UINT64_C(1000000)+(uint64_t)t.tv_nsec/1000;
}
static void eligible_sift(uint32_t*a,size_t n,size_t root){
    for(;;){size_t child=root*2+1;if(child>=n)return;
        if(child+1<n&&a[child]<a[child+1])child++;
        if(a[root]>=a[child])return;
        uint32_t t=a[root];a[root]=a[child];a[child]=t;root=child;
    }
}
static int eligibility_interrupted(Query*q){
    return is_interrupted(q->db)?fail(q,"interrupted"):0;
}
static int eligible_sort(Query*q,uint32_t*a,size_t n){
    /* In-place heapsort: libc qsort may use another array-sized allocation. */
    for(size_t i=n/2;i>0;i--){if(!(i&4095)&&eligibility_interrupted(q))return -1;eligible_sift(a,n,i-1);}
    for(size_t i=n;i>1;i--){if(!(i&4095)&&eligibility_interrupted(q))return -1;
        uint32_t t=a[0];a[0]=a[i-1];a[i-1]=t;eligible_sift(a,i-1,0);}
    return 0;
}
static int prepare_eligibility(Query*q){
    uint64_t started=timestamp_us();sqlite3_stmt*maximum=NULL;
    if(prepare(q,&maximum,"SELECT max(id) FROM documents")){sqlite3_finalize(maximum);return -1;}
    int rc=sqlite3_step(maximum),empty=0;
    if(rc!=SQLITE_ROW){sqlfail(q);sqlite3_finalize(maximum);return -1;}
    if(sqlite3_column_type(maximum,0)==SQLITE_NULL)empty=1;
    else if(integer_column(q,maximum,0,&q->eligible_max)||q->eligible_max>=BMW_END-1){
        fail(q,"Invalid BMW maximum document ID");sqlite3_finalize(maximum);return -1;
    }
    sqlite3_finalize(maximum);
    size_t bitmap_bytes=empty?0:(size_t)(q->eligible_max/8+1);
    unsigned maps=q->eligible_groups>1?2:1;
    int bitmap=bitmap_bytes<=BMW_ELIGIBLE_BYTES/maps;
    /* Sparse multi-clause plans retain the original exact SQL path rather
     * than allocating unbounded intermediate intersections. */
    if(!bitmap&&maps==2){q->stats[FILTER_MODE]=3;goto finished;}
    size_t capacity=q->documents<BMW_ELIGIBLE_BYTES/sizeof(uint32_t)?(size_t)q->documents:BMW_ELIGIBLE_BYTES/sizeof(uint32_t);
    q->eligible_bytes=bitmap?bitmap_bytes:capacity*sizeof(uint32_t);
    if(q->eligible_bytes){
        q->eligible=bitmap?calloc(q->eligible_bytes,1):malloc(q->eligible_bytes);
        if(!q->eligible)return fail(q,"BMW eligibility allocation failed");
    }
    q->stats[FILTER_PREPARE_BYTES]=q->eligible_bytes;
    q->stats[FILTER_MODE]=bitmap?1:2;
    unsigned char*scratch=NULL;
    if(bitmap_bytes&&maps==2){
        scratch=calloc(bitmap_bytes,1);
        if(!scratch)return fail(q,"BMW eligibility allocation failed");
        q->stats[FILTER_PREPARE_BYTES]+=bitmap_bytes;
    }
    for(int group=0;group<q->eligible_groups;group++){
        sqlite3_stmt*s=q->eligible_stmts[group];
        unsigned char*bits=group?scratch:q->eligible;
        if(group&&bitmap_bytes)memset(scratch,0,bitmap_bytes);
        if(bind_params_at(q,s,0)){free(scratch);return -1;}
        while((rc=sqlite3_step(s))==SQLITE_ROW){
            uint64_t id;
            if(integer_column(q,s,0,&id)||id>=BMW_END-1||empty||id>q->eligible_max){
                free(scratch);return fail(q,"Invalid BMW eligibility document ID");
            }
            q->stats[FILTER_PREPARE_ROWS]++;
            if(bitmap){
                unsigned char mask=(unsigned char)(1u<<(id&7));
                if(!(bits[id/8]&mask)){bits[id/8]|=mask;if(!group)q->eligible_count++;}
            }else if(q->eligible_count<capacity)((uint32_t*)q->eligible)[q->eligible_count++]=(uint32_t)id;
            else{
                /* Never expose a partial allowed set. Keep the original SQL path. */
                free(q->eligible);q->eligible=NULL;q->eligible_bytes=q->eligible_count=0;
                q->stats[FILTER_MODE]=3;
                rc=sqlite3_reset(s);
                if(rc!=SQLITE_OK){free(scratch);return sqlfail(q);}
                break;
            }
        }
        if(q->stats[FILTER_MODE]==3)break;
        if(rc!=SQLITE_DONE){free(scratch);return sqlfail(q);}
        if(group){
            q->eligible_count=0;
            for(size_t i=0;i<bitmap_bytes;i++){
                if(!(i&65535)&&eligibility_interrupted(q)){free(scratch);return -1;}
                unsigned char value=(q->eligible[i]&=scratch[i]);
                while(value){q->eligible_count++;value&=(unsigned char)(value-1);}
            }
        }
        if(!q->eligible_count)break;
    }
    free(scratch);
    if(q->stats[FILTER_MODE]==2&&q->eligible_count){
        uint32_t*a=(uint32_t*)q->eligible;if(eligible_sort(q,a,q->eligible_count))return -1;
        size_t n=1;for(size_t i=1;i<q->eligible_count;i++)if(a[i]!=a[n-1])a[n++]=a[i];
        q->eligible_count=n;
    }
finished:;
    uint64_t ended=timestamp_us();q->stats[FILTER_PREPARE_US]=ended>=started?ended-started:0;
    return 0;
}
static int prefer_filter_batches(Query*q){
    /* A rare lexical posting can be cheaper to filter directly than a broad
     * metadata column is to enumerate. These are conservative unique-term
     * DF bounds, independent of the observed result quality or query timing. */
    if(q->documents<4096)return 0;
    uint64_t candidates=q->all?UINT64_MAX:0;
    for(int i=0;i<q->cursor_count;i++){
        uint64_t df=q->cursors[i].df;
        if(q->all){if(df<candidates)candidates=df;}
        else candidates+=df;
    }
    return candidates<=1024;
}
static int allowed(Query*q,Cursor*hint,uint32_t doc,int*out){
    if(!q->filter_stmt){*out=1;return 0;}
    q->stats[FILTER_CHECKS]++;
    if(q->stats[FILTER_MODE]==1){
        *out=doc<=q->eligible_max&&q->eligible_bytes&&((q->eligible[doc/8]>>(doc&7))&1);
        return 0;
    }
    if(q->stats[FILTER_MODE]==2){
        uint32_t*a=(uint32_t*)q->eligible;size_t low=0,high=q->eligible_count;
        while(low<high){size_t mid=low+(high-low)/2;if(a[mid]<doc)low=mid+1;else high=mid;}
        *out=low<q->eligible_count&&a[low]==doc;return 0;
    }
    int found=cache_find(q,doc);
    if(found<0){
        if(load(q,hint))return -1;
        uint32_t ids[BMW_FILTER];unsigned char yes[BMW_FILTER]={0};int n=0;
        for(int i=hint->pos;i<hint->count&&i<hint->pos+BMW_FILTER;i++)if(cache_find(q,hint->docs[i])<0)ids[n++]=hint->docs[i];
        if(!n)return fail(q,"Empty BMW filter batch");q->stats[FILTER_BLOCKS]++;
        sqlite3_stmt*s=q->filter_stmt;if(reset(q,s))return -1;
        for(int i=0;i<BMW_FILTER;i++)if(bind_int(q,s,i+1,ids[i<n?i:n-1]))return -1;
        if(bind_params(q,s))return -1;
        int rc;while((rc=sqlite3_step(s))==SQLITE_ROW){
            uint64_t id;if(integer_column(q,s,0,&id)||id>=BMW_END-1)return fail(q,"Invalid BMW filter result");
            for(int i=0;i<n;i++)if(ids[i]==id)yes[i]=1;
        }
        if(rc!=SQLITE_DONE)return sqlfail(q);
        for(int i=0;i<n;i++)cache_put(q,ids[i],yes[i]);
        found=cache_find(q,doc);if(found<0)return fail(q,"BMW filter lost its candidate");
    }
    *out=q->cache[found].allowed;cache_unlink(q,found);cache_recent(q,found);return 0;
}
static int evaluate(Query*q){
    uint64_t iterations=0;
    for(;;){
        if((++iterations&4095)==0&&is_interrupted(q->db))return fail(q,"interrupted");
        uint64_t active=0;int order[BMW_TERMS],n=0;
        for(int i=0;i<q->cursor_count;i++)if(q->cursors[i].doc<BMW_END){active|=UINT64_C(1)<<i;int at=n++;while(at&&q->cursors[order[at-1]].doc>q->cursors[i].doc){order[at]=order[at-1];at--;}order[at]=i;}
        if(!n||(q->all&&n!=q->cursor_count))break;
        uint64_t first=q->cursors[order[0]].doc;
        if(!competitive(q,bound(q,active,0),first)){q->stats[TERMINATIONS]++;break;}
        uint64_t end=BMW_END;for(int i=0;i<n;i++)if(q->cursors[order[i]].last<end)end=q->cursors[order[i]].last;
        if(!competitive(q,bound(q,active,1),first)){
            for(int i=0;i<n;i++){Cursor*c=q->cursors+order[i];if(c->doc<=end){q->stats[PRUNED]++;if(seek(q,c,end+1))return -1;}}continue;
        }
        uint64_t pivot=BMW_END;
        if(q->all)pivot=q->cursors[order[n-1]].doc;
        else{uint64_t prefix=0;for(int i=0;i<n;i++){int k=order[i];prefix|=UINT64_C(1)<<k;if(competitive(q,bound(q,prefix,0),q->cursors[k].doc)){pivot=q->cursors[k].doc;break;}}}
        if(pivot==BMW_END){q->stats[TERMINATIONS]++;break;}
        if(first!=pivot){for(int i=0;i<n;i++){Cursor*c=q->cursors+order[i];if(c->doc<pivot){q->stats[SEEKS]++;if(seek(q,c,pivot))return -1;}}continue;}
        uint64_t matched=0;int hint=-1;
        for(int i=0;i<q->cursor_count;i++)if(q->cursors[i].doc==pivot){matched|=UINT64_C(1)<<i;if(hint<0)hint=i;}
        int accept;if(allowed(q,q->cursors+hint,(uint32_t)pivot,&accept))return -1;
        if(accept){
            q->stats[SCORED]++;double values[BMW_TERMS]={0},score=0;
            for(int i=0;i<q->cursor_count;i++)if(matched&(UINT64_C(1)<<i)){Cursor*c=q->cursors+i;if(load(q,c))return -1;values[i]=impact(q,c->tfs[c->pos],c->lengths[c->pos]);}
            for(int i=0;i<q->phrase_count;i++){int k=q->phrases[i];if(k>=0&&(matched&(UINT64_C(1)<<k)))score=accumulate(q,q->cursors[k].idf,values[k],score);}
            if(!isfinite(score))return fail(q,"Non-finite BMW score");admit(q,(Hit){score,(uint32_t)pivot});
        }
        for(int i=0;i<q->cursor_count;i++)if(matched&(UINT64_C(1)<<i))if(advance(q,q->cursors+i))return -1;
    }return 0;
}
static char*filter_sql(Query*q,const char*s,size_t n){
    const char*needle="postings.rowid";size_t needle_len=strlen(needle),base=1024,cap=base+n+1;
    char*out=malloc(cap);if(!out){fail(q,"BMW allocation failed");return NULL;}
    size_t at=(size_t)sprintf(out,"WITH d(id) AS (VALUES ");
    for(int i=0;i<BMW_FILTER;i++)at+=(size_t)sprintf(out+at,i?",(?)":"(?)");
    at+=(size_t)sprintf(out+at,") SELECT d.id FROM d WHERE 1");
    for(size_t i=0;i<n;){if(i+needle_len<=n&&!memcmp(s+i,needle,needle_len)){memcpy(out+at,"d.id",4);at+=4;i+=needle_len;}else out[at++]=s[i++];}
    out[at]=0;return out;
}
static int parse_params(Query*q,const unsigned char*data,size_t size){
    Reader r={data,data+size};const unsigned char*p;
    if(take(&r,4,&p))return fail(q,"Truncated BMW parameters");uint32_t n=get32(p);
    if(n>BMW_PARAMS)return fail(q,"Too many BMW parameters");q->param_count=(int)n;
    q->params=calloc(n?n:1,sizeof(*q->params));if(!q->params)return fail(q,"BMW allocation failed");
    for(uint32_t i=0;i<n;i++){
        if(take(&r,8,&p))return fail(q,"Truncated BMW parameter header");uint32_t kind=get32(p),length=get32(p+4);
        if(kind>4||(kind==0&&length)||((kind==1||kind==2)&&length!=8)||take(&r,length,&p))return fail(q,"Invalid BMW parameter");
        if(kind==2&&!isfinite(getdouble(p)))return fail(q,"Non-finite BMW parameter");
        q->params[i]=(Param){p,length,kind};
    }
    return r.p==r.end?0:fail(q,"Trailing BMW parameters");
}
static int setup(Query*q,int argc,sqlite3_value**argv){
    if(sqlite3_value_type(argv[0])!=SQLITE_BLOB||sqlite3_value_type(argv[1])!=SQLITE_TEXT||sqlite3_value_type(argv[2])!=SQLITE_BLOB)return fail(q,"BMW expects request BLOB, filter TEXT, parameters BLOB");
    int size=sqlite3_value_bytes(argv[0]),psize=sqlite3_value_bytes(argv[2]),suffix_size=sqlite3_value_bytes(argv[1]);
    if(size<48||size>(int)BMW_INPUT||psize<4||psize>(int)BMW_INPUT||suffix_size>128*1024)return fail(q,"Invalid BMW input size");
    const unsigned char*data=sqlite3_value_blob(argv[0]);Reader r={data,data+size};const unsigned char*p;
    if(take(&r,48,&p))return fail(q,"Invalid BMW header");
    int global=get32(p)==BMW_GLOBAL_MAGIC;
    if(get32(p)!=BMW_MAGIC&&!global)return fail(q,"Unsupported BMW protocol");
    q->all=(int)get32(p+4);q->top_k=(int)get32(p+8);q->phrase_count=(int)get32(p+12);q->format=(int)get32(p+16);
    q->denominator_fma=(int)get32(p+20);q->accumulator_fma=(int)get32(p+24);q->block_size=(int)get32(p+28);
    q->avgdl=getdouble(p+32);q->documents=get64(p+40);
    if(q->all<0||q->all>1||q->top_k<1||q->top_k>BMW_RESULTS||q->phrase_count<0||q->phrase_count>BMW_TERMS||
       q->format<3||q->format>4||q->denominator_fma<0||q->denominator_fma>1||q->accumulator_fma<0||q->accumulator_fma>1||
       q->block_size<16||q->block_size>BMW_BLOCK||q->documents>=BMW_END||!isfinite(q->avgdl)||q->avgdl<0)return fail(q,"Invalid BMW request configuration");
    /* Preserve local N/DF for eligibility planning; global statistics only
     * change scoring. Set avgdl before constructing ANY pruning bounds. */
    uint64_t score_documents=q->documents,score_tokens=0;
    if(global){
        if(take(&r,16,&p))return fail(q,"Truncated global BMW statistics");
        score_documents=get64(p);score_tokens=get64(p+8);
        if(score_documents<q->documents||score_documents>INT64_MAX||score_tokens>INT64_MAX||
           (!score_documents&&score_tokens))return fail(q,"Invalid global BMW statistics");
        q->avgdl=score_documents?(double)score_tokens/(double)score_documents:0;
    }
    q->cursors=calloc(BMW_TERMS,sizeof(*q->cursors));q->heap=calloc((size_t)q->top_k,sizeof(*q->heap));
    if(!q->cursors||!q->heap)return fail(q,"BMW allocation failed");
    q->cache_head=q->cache_tail=-1;
    if(prepare(q,&q->term_stmt,"SELECT df,max_tf,min_tf,min_dl,max_dl FROM bmw_terms WHERE term=?")||
       prepare(q,&q->header_stmt,"SELECT last_id,first_id,max_tf,min_tf,min_dl,max_dl,block_id,count FROM bmw_headers WHERE term=? AND last_id>=? ORDER BY last_id LIMIT 1")||
       prepare(q,&q->payload_stmt,"SELECT payload FROM bmw_data WHERE id=? AND length(payload)<=?")||
       (q->format>=4&&prepare(q,&q->tail_stmt,"SELECT last_id,first_id,max_tf,min_tf,min_dl,max_dl,NULL,count,CASE WHEN length(payload)<=30720 THEN payload END FROM bmw_tails WHERE term=? AND last_id>=?")))return -1;
    int missing_all=0;
    for(int i=0;i<q->phrase_count;i++){
        if(take(&r,4,&p))return fail(q,"Truncated BMW term length");uint32_t length=get32(p);
        uint64_t score_df=0;
        if(global){
            if(take(&r,8,&p))return fail(q,"Truncated global BMW DF");score_df=get64(p);
            if(score_df>score_documents||(!score_tokens&&score_df))return fail(q,"Invalid global BMW DF");
        }
        if(!length||length>16384||take(&r,length,&p)||memchr(p,0,length))return fail(q,"Invalid BMW term");
        int k;for(k=0;k<q->cursor_count;k++)if(q->cursors[k].term_bytes==(int)length&&!memcmp(q->cursors[k].term,p,length))break;
        if(global&&k<q->cursor_count&&q->cursors[k].score_df!=score_df)return fail(q,"Inconsistent global BMW DF");
        if(k==q->cursor_count){
            sqlite3_stmt*s=q->term_stmt;if(reset(q,s)||bind_text(q,s,1,(const char*)p,(int)length))return -1;
            int rc=sqlite3_step(s);
            if(rc==SQLITE_DONE){q->phrases[i]=-1;if(q->all)missing_all=1;continue;}
            if(rc!=SQLITE_ROW)return sqlfail(q);
            uint64_t v[5];for(int j=0;j<5;j++)if(integer_column(q,s,j,v+j))return -1;
            if(!v[0]||v[0]>q->documents||q->avgdl<=0||extrema(q,v[1],v[2],v[3],v[4]))return fail(q,"Invalid BMW term statistics");
            if(global&&score_df<v[0])return fail(q,"Global BMW DF is smaller than local DF");
            if(!global)score_df=v[0];
            Cursor*c=q->cursors+k;c->term=(const char*)p;c->term_bytes=(int)length;c->df=v[0];
            c->score_df=score_df;
            c->idf=log(((double)(score_documents-score_df)+.5)/((double)score_df+.5));if(c->idf<=0)c->idf=1e-6;
            c->upper=upper(q,v[1],v[2],v[3],v[4]);q->cursor_count++;
            if(header(q,c,0))return -1;
        }
        q->phrases[i]=k;
    }
    if(r.p!=r.end)return fail(q,"Trailing BMW request");
    if(parse_params(q,sqlite3_value_blob(argv[2]),(size_t)psize))return -1;
    const char*suffix=(const char*)sqlite3_value_text(argv[1]);
    if(!suffix||memchr(suffix,0,(size_t)suffix_size))return fail(q,"Invalid BMW filter text");
    if(suffix_size){
        if(suffix_size<5||memcmp(suffix," AND ",5))return fail(q,"Invalid BMW filter prefix");
        char*sql=filter_sql(q,suffix,(size_t)suffix_size);if(!sql)return -1;
        int rc=prepare(q,&q->filter_stmt,sql);free(sql);if(rc)return -1;
        if(sqlite3_bind_parameter_count(q->filter_stmt)!=BMW_FILTER+q->param_count)return fail(q,"BMW filter parameter count differs");
    }else if(q->param_count)return fail(q,"BMW parameters without filter");
    if(argc==4){
        int kind=sqlite3_value_type(argv[3]),n=sqlite3_value_bytes(argv[3]);
        if((kind!=SQLITE_TEXT&&kind!=SQLITE_BLOB)||n>128*1024)return fail(q,"Invalid BMW eligibility plan");
        const unsigned char*raw=kind==SQLITE_TEXT?sqlite3_value_text(argv[3]):sqlite3_value_blob(argv[3]);
        if(n&&!raw)return fail(q,"Invalid BMW eligibility plan");
        Reader plan={raw,raw?raw+n:raw};uint32_t groups=0;
        if(kind==SQLITE_BLOB){
            if(n<4)return fail(q,"Truncated BMW eligibility plan");
            if(take(&plan,4,&p))return fail(q,"Truncated BMW eligibility plan");
            groups=get32(p);if(!groups||groups>32)return fail(q,"Invalid BMW eligibility group count");
        }else if(n)groups=1;
        if(groups&&!q->filter_stmt)return fail(q,"BMW eligibility requires a filter");
        for(uint32_t i=0;i<groups;i++){
            uint32_t length=(uint32_t)n;
            if(kind==SQLITE_BLOB){
                if(take(&plan,4,&p))return fail(q,"Truncated BMW eligibility SQL length");
                length=get32(p);if(take(&plan,length,&p))return fail(q,"Truncated BMW eligibility SQL");
            }else p=raw;
            if(!length||memchr(p,0,length))return fail(q,"Invalid BMW eligibility SQL");
            char*sql=malloc((size_t)length+1);if(!sql)return fail(q,"BMW allocation failed");
            memcpy(sql,p,length);sql[length]=0;
            sqlite3_stmt**s=q->eligible_stmts+i;q->eligible_groups=(int)i+1;
            int status=prepare(q,s,sql);free(sql);if(status)return -1;
            if(sqlite3_column_count(*s)!=1||sqlite3_bind_parameter_count(*s)>q->param_count)
                return fail(q,"BMW eligibility shape or parameter count differs");
        }
        if(kind==SQLITE_BLOB&&plan.p!=plan.end)return fail(q,"Trailing BMW eligibility plan");
    }
    return missing_all?1:0;
}
static int hit_order(const void*a,const void*b){Hit x=*(const Hit*)a,y=*(const Hit*)b;return better(x,y)?-1:better(y,x)?1:0;}
static void query(sqlite3_context*context,int argc,sqlite3_value**argv){
    if(argc!=3&&argc!=4){sqlite3_result_error(context,"Invalid BMW argument count",-1);return;}
    Query*q=calloc(1,sizeof(*q));if(!q){sqlite3_result_error_nomem(context);return;}q->db=sqlite3_context_db_handle(context);
    int rc=setup(q,argc,argv);
    if(rc==0&&q->documents&&q->cursor_count&&q->eligible_groups){
        if(prefer_filter_batches(q))q->stats[FILTER_MODE]=3;
        else rc=prepare_eligibility(q);
    }
    if(rc==0&&q->documents&&!((q->stats[FILTER_MODE]==1||q->stats[FILTER_MODE]==2)&&!q->eligible_count))rc=evaluate(q);
    /* Copy an error before finalizing statements can replace sqlite3_errmsg(). */
    char*error=q->error?sqlite3_mprintf("%s",q->error):NULL;
    if(rc<0)sqlite3_result_error(context,error?error:"BMW search failed",-1);
    else{
        qsort(q->heap,(size_t)q->heap_count,sizeof(*q->heap),hit_order);
        int counters=argc==4?13:8;size_t header_bytes=8+(size_t)counters*8;
        size_t bytes=header_bytes+(size_t)q->heap_count*12;unsigned char*out=sqlite3_malloc64(bytes);
        if(!out)sqlite3_result_error_nomem(context);
        else{
            put32(out,argc==4?BMW_FILTER_OUTPUT:BMW_OUTPUT);put32(out+4,(uint32_t)q->heap_count);for(int i=0;i<counters;i++)put64(out+8+i*8,q->stats[i]);
            for(int i=0;i<q->heap_count;i++){uint64_t raw;memcpy(&raw,&q->heap[i].score,8);put32(out+header_bytes+i*12,q->heap[i].doc);put64(out+header_bytes+4+i*12,raw);}
            sqlite3_result_blob64(context,out,bytes,sqlite3_free);
        }
    }
    sqlite3_free(error);
    sqlite3_finalize(q->term_stmt);sqlite3_finalize(q->header_stmt);sqlite3_finalize(q->tail_stmt);sqlite3_finalize(q->payload_stmt);sqlite3_finalize(q->filter_stmt);
    for(int i=0;i<q->eligible_groups;i++)sqlite3_finalize(q->eligible_stmts[i]);
    if(q->cursors)for(int i=0;i<q->cursor_count;i++)free(q->cursors[i].tail);
    free(q->eligible);free(q->cursors);free(q->heap);free(q->params);free(q);
}
static void version(sqlite3_context*c,int argc,sqlite3_value**argv){(void)argc;(void)argv;sqlite3_result_int(c,1);}
#ifdef _WIN32
__declspec(dllexport)
#endif
int sqlite3_fissionbmw_init(sqlite3*db,char**error,const sqlite3_api_routines*api){
    (void)error;SQLITE_EXTENSION_INIT2(api);
    int rc=sqlite3_create_function_v2(db,"fission_bmw_search",3,SQLITE_UTF8|SQLITE_DIRECTONLY,NULL,query,NULL,NULL,NULL);
    if(rc==SQLITE_OK)rc=sqlite3_create_function_v2(db,"fission_bmw_search",4,SQLITE_UTF8|SQLITE_DIRECTONLY,NULL,query,NULL,NULL,NULL);
    if(rc==SQLITE_OK)rc=sqlite3_create_function_v2(db,"fission_bmw_version",0,SQLITE_UTF8|SQLITE_DIRECTONLY,NULL,version,NULL,NULL,NULL);
    if(rc==SQLITE_OK)rc=sqlite3_create_function_v2(db,"fission_bmw_filter_version",0,SQLITE_UTF8|SQLITE_DIRECTONLY,NULL,version,NULL,NULL,NULL);
    if(rc==SQLITE_OK)rc=sqlite3_create_function_v2(db,"fission_bmw_global_version",0,SQLITE_UTF8|SQLITE_DIRECTONLY,NULL,version,NULL,NULL,NULL);
    return rc;
}
#ifdef _WIN32
__declspec(dllexport)
#endif
int sqlite3_extension_init(sqlite3*db,char**error,const sqlite3_api_routines*api){return sqlite3_fissionbmw_init(db,error,api);}
