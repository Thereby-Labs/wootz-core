#define _POSIX_C_SOURCE 200809L
#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <time.h>
#include "abi.h"

typedef uint64_t kernel(const uint8_t *, size_t);
extern kernel cpp_digits, rust_digits, hand_digits;
static uint64_t wootz(const uint8_t *p, size_t n) {
    return wz_count_digits((wz_slice){p, n});
}
static uint64_t c_digits(const uint8_t *p, size_t n) {
    uint64_t s = 0;
    for (size_t i = 0; i < n; ++i) s += (unsigned)p[i] - 48u < 10u;
    return s;
}
static kernel *const paths[] = {wootz, c_digits, cpp_digits, rust_digits, hand_digits};
#ifdef NATIVE_SAMPLES
static uint64_t stamp(void) {
    struct timespec t;
    if (clock_gettime(CLOCK_MONOTONIC, &t)) abort();
    return (uint64_t)t.tv_sec * 1000000000 + t.tv_nsec;
}
#endif
int main(void) {
    static uint8_t input[65539];
    size_t n;
    uint64_t reference;
    while (scanf("%zu %" SCNu64 "\n", &n, &reference) == 2) {
        if (n > 65537) return 1;
        uint8_t *p = input + 1;
        for (size_t i=0; i<n; ++i) p[i] = (uint8_t)(i*73u + (i>>3) + n);
        for (unsigned k=0; k<5; ++k) {
            uint64_t v=paths[k](p,n);
            if (v!=reference) return 2;
            printf("%" PRIu64 " ",v);
        }
#ifdef NATIVE_SAMPLES
        if (n>=4096) {
            unsigned repeat = 1048576 / n;
            for (unsigned r=0; r<11; ++r) {
                for (unsigned slot=0; slot<5; ++slot) {
                    unsigned k = ((r&1 ? slot : 4-slot) + (r ? r-1 : 0)/2)%5;
                    kernel *volatile fn=paths[k];
                    uint64_t start=stamp();
                    for (unsigned j=0; j<repeat; ++j)
                        if (fn(p,n)!=reference) return 3;
                    uint64_t elapsed=stamp()-start;
                    if (r) printf("%" PRIu64 " ",elapsed);
                }
            }
        }
#endif
        puts("");
    }
    return ferror(stdin) ? 4 : 0;
}
