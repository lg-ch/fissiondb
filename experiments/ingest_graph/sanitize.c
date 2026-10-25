#include "router.c"
int main(void){
    uint32_t n=1000,d=128;int8_t*v=malloc(n*d);float*s=malloc(n*4);
    uint64_t rng=14;
    for(uint32_t i=0;i<n;i++){
        float norm=0;for(uint32_t j=0;j<d;j++){rng=mix(rng);int a=(int)(rng%255)-127;v[i*d+j]=a;norm+=a*a;}s[i]=1/sqrtf(norm);
    }
    Router*r=fission_route_graph_create(v,s,n,d,16,64);if(!r)return 1;
    Work*w=fission_route_work_create(r);if(!w)return 2;
    if(fission_route_graph_add(r,500)||fission_route_graph_add(r,n))return 3;
    for(uint32_t i=0;i<100;i++){
        uint32_t a[2],b[2];float x[2],y[2];uint64_t dots;
        if(fission_route_graph_query(r,w,v+(size_t)i*d,n,a,x,&dots)||fission_route_graph_exact(r,v+(size_t)i*d,b,y))return 4;
        if(memcmp(a,b,sizeof(a))||memcmp(x,y,sizeof(x)))return 5;
        if(fission_route_graph_repair(r,i))return 6;
    }
    work_free(w);fission_route_graph_free(r);free(v);free(s);return 0;
}
