/* Preparation-only reproduction of native row_f16_to_unit / residual query
 * normalization. Inputs are exact float32 casts of stored float16 or queries.
 * Compiled with the same strict -O3 ARM flags as the frozen native library. */
#include <math.h>
#include <stdint.h>
int normalize_rows(float *x, int rows, int d, int query) {
    for (int r=0;r<rows;r++) {
        float *v=x+(uint64_t)r*d, n2=0;
        for (int j=0;j<d;j++) { if(!isfinite(v[j]))return -1; n2+=v[j]*v[j]; }
        if(!isfinite(n2)||n2<=0)return -1;
        if(query) {
            for(int j=0;j<d;j++)v[j]=v[j]/sqrtf(n2);
        } else {
            float inv=1.0f/(sqrtf(n2)+1e-9f);
            for(int j=0;j<d;j++)v[j]*=inv;
        }
    }
    return 0;
}
