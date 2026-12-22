#include <cstdint>
#include <cstddef>
extern "C" uint64_t cpp_digits(const uint8_t *p, size_t n) {
    uint64_t count = 0;
    for (size_t i = 0; i < n; ++i)
        count += unsigned(p[i]) - 48u < 10u;
    return count;
}
